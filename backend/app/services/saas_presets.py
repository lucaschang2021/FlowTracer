"""Application service for browsing and idempotently applying curated Radar presets."""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.errors import AppError
from app.domains.preset_catalog import (
    DisplayLanguage,
    PresetLanguage,
    RadarPreset,
    SourcePreset,
    get_radar_preset,
    list_radar_presets,
    sources_for_radar_preset,
)
from app.models.entities import (
    AcquisitionMode,
    DiscoveryMode,
    Radar,
    RadarSource,
    RadarType,
    ResourceStatus,
    Source,
    SourceAcquisitionState,
    SourceFamily,
    SourceType,
)
from app.services.saas_quotas import enforce_radar_quota, enforce_source_quota
from app.services.url_normalization import normalize_source_url


@dataclass(frozen=True, slots=True)
class AppliedPresetResult:
    preset_id: str
    radar_id: UUID
    radar_name: str
    sources_created: int
    sources_reused: int
    sources_bound: int


def list_catalog_presets(
    *,
    region: str | None = None,
    language: str | None = None,
) -> tuple[tuple[RadarPreset, tuple[SourcePreset, ...]], ...]:
    radars = list_radar_presets(region=region, language=language)
    return tuple((radar, sources_for_radar_preset(radar.preset_id)) for radar in radars)


def _display_language(language: PresetLanguage) -> DisplayLanguage:
    return "en" if language == "en" else "zh"


def _build_radar(
    *,
    user_id: UUID,
    preset: RadarPreset,
    display_lang: DisplayLanguage,
    language: PresetLanguage,
) -> Radar:
    return Radar(
        id=uuid4(),
        user_id=user_id,
        name=preset.localized_name(display_lang),
        description=preset.localized_description(display_lang),
        goal=preset.localized_goal(display_lang),
        radar_type=RadarType(preset.radar_type),
        categories=list(preset.categories),
        keywords=list(preset.localized_keywords(language)),
        status=ResourceStatus.ACTIVE,
        notification_threshold=preset.notification_threshold,
    )


def _build_source(
    *,
    user_id: UUID,
    preset: SourcePreset,
    display_lang: DisplayLanguage,
    original_url: str,
    normalized_url: str,
) -> Source:
    return Source(
        id=uuid4(),
        user_id=user_id,
        name=preset.localized_name(display_lang),
        source_type=SourceType(preset.source_type),
        url=original_url,
        normalized_url=normalized_url,
        poll_interval_minutes=preset.poll_interval_minutes,
        status=ResourceStatus.ACTIVE,
        config={},
        source_family=SourceFamily(preset.source_family),
        acquisition_mode=AcquisitionMode.AUTO,
        discovery_mode=DiscoveryMode(preset.discovery_mode),
        profile_version="acq-source-v1",
        acquisition_profile={},
    )


async def _existing_sources_by_url(
    session: AsyncSession,
    *,
    user_id: UUID,
    normalized_urls: tuple[str, ...],
) -> dict[str, Source]:
    if not normalized_urls:
        return {}
    rows = (
        await session.scalars(
            select(Source).where(
                Source.user_id == user_id,
                Source.normalized_url.in_(normalized_urls),
                Source.deleted_at.is_(None),
            )
        )
    ).all()
    return {item.normalized_url: item for item in rows}


async def _existing_bound_source_ids(
    session: AsyncSession,
    *,
    radar_id: UUID,
    source_ids: list[UUID],
) -> set[UUID]:
    if not source_ids:
        return set()
    rows = (
        await session.scalars(
            select(RadarSource.source_id).where(
                RadarSource.radar_id == radar_id,
                RadarSource.source_id.in_(source_ids),
            )
        )
    ).all()
    return set(rows)


def _resolve_sources(
    session: AsyncSession,
    *,
    user_id: UUID,
    display_lang: DisplayLanguage,
    source_specs: tuple[tuple[SourcePreset, str, str], ...],
    existing_sources: dict[str, Source],
) -> tuple[list[UUID], int, int]:
    resolved_ids: list[UUID] = []
    created = 0
    reused = 0
    for item, original_url, normalized_url in source_specs:
        existing_source = existing_sources.get(normalized_url)
        if existing_source is not None:
            resolved_ids.append(existing_source.id)
            reused += 1
            continue
        source = _build_source(
            user_id=user_id,
            preset=item,
            display_lang=display_lang,
            original_url=original_url,
            normalized_url=normalized_url,
        )
        session.add(source)
        session.add(SourceAcquisitionState(source_id=source.id))
        existing_sources[normalized_url] = source
        resolved_ids.append(source.id)
        created += 1
    return resolved_ids, created, reused


async def _bind_missing_sources(
    session: AsyncSession,
    *,
    radar_id: UUID,
    source_ids: list[UUID],
    check_existing: bool,
) -> int:
    already_bound = (
        await _existing_bound_source_ids(session, radar_id=radar_id, source_ids=source_ids)
        if check_existing
        else set()
    )
    bound_count = 0
    for source_id in source_ids:
        if source_id not in already_bound:
            session.add(RadarSource(radar_id=radar_id, source_id=source_id))
            already_bound.add(source_id)
            bound_count += 1
    return bound_count


async def apply_radar_preset(
    session: AsyncSession,
    *,
    user_id: UUID,
    preset_id: str,
    language: PresetLanguage = "bilingual",
    settings: Settings | None = None,
) -> AppliedPresetResult:
    preset = get_radar_preset(preset_id)
    if preset is None:
        raise AppError(status_code=404, code="preset_not_found", message="Preset not found")

    display_lang = _display_language(language)
    radar_name = preset.localized_name(display_lang)
    existing_radar = await session.scalar(
        select(Radar).where(
            Radar.user_id == user_id,
            Radar.name == radar_name,
            Radar.deleted_at.is_(None),
        )
    )
    source_specs = tuple(
        (item, *normalize_source_url(item.url))
        for item in sources_for_radar_preset(preset.preset_id)
    )
    existing_sources = await _existing_sources_by_url(
        session,
        user_id=user_id,
        normalized_urls=tuple(normalized for _item, _orig, normalized in source_specs),
    )
    missing_source_count = sum(
        1 for _item, _orig, normalized in source_specs if normalized not in existing_sources
    )
    if existing_radar is None:
        await enforce_radar_quota(session, user_id=user_id, settings=settings, additional=1)
    if missing_source_count > 0:
        await enforce_source_quota(
            session, user_id=user_id, settings=settings, additional=missing_source_count
        )

    radar = existing_radar
    if radar is None:
        radar = _build_radar(
            user_id=user_id, preset=preset, display_lang=display_lang, language=language
        )
        session.add(radar)

    resolved_ids, sources_created, sources_reused = _resolve_sources(
        session,
        user_id=user_id,
        display_lang=display_lang,
        source_specs=source_specs,
        existing_sources=existing_sources,
    )
    sources_bound = await _bind_missing_sources(
        session,
        radar_id=radar.id,
        source_ids=resolved_ids,
        check_existing=existing_radar is not None,
    )
    await session.commit()
    return AppliedPresetResult(
        preset_id=preset.preset_id,
        radar_id=radar.id,
        radar_name=radar.name,
        sources_created=sources_created,
        sources_reused=sources_reused,
        sources_bound=sources_bound,
    )
