"""Application service for browsing and idempotently applying curated Radar presets."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any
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
from app.services.saas_quotas import (
    acquire_quota_lock,
    enforce_radar_quota,
    enforce_source_quota,
)
from app.services.url_normalization import normalize_source_url

PRESET_OPPORTUNITY_PROFILE = "policy-tender-grant-v1"
_EXPLICIT_PROFILE_CONFIG_KEYS: tuple[str, ...] = (
    "opportunity_profile",
    "profile_version",
    "policy_profile_enabled",
)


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


def _preset_source_config() -> dict[str, Any]:
    return {
        "opportunity_profile": PRESET_OPPORTUNITY_PROFILE,
        "policy_profile_enabled": True,
    }


def _merge_reused_source_config(source: Source) -> None:
    current = dict(source.config or {})
    if any(key in current for key in _EXPLICIT_PROFILE_CONFIG_KEYS):
        return
    current["opportunity_profile"] = PRESET_OPPORTUNITY_PROFILE
    current["policy_profile_enabled"] = True
    source.config = current


def _is_policy_profile_opted_out(config: dict[str, Any] | None) -> bool:
    current = config or {}
    if current.get("policy_profile_enabled") is False:
        return True
    for key in ("opportunity_profile", "profile_version"):
        raw = current.get(key)
        if isinstance(raw, str) and raw.strip().casefold() == "freelance-v1":
            return True
    return False


def _maybe_upgrade_legacy_url_discovery(
    source: Source,
    *,
    preset: SourcePreset,
    display_lang: DisplayLanguage,
) -> None:
    if source.source_type != SourceType.URL:
        return
    if source.discovery_mode != DiscoveryMode.SINGLE_PAGE:
        return
    if source.acquisition_profile:
        return
    if _is_policy_profile_opted_out(source.config):
        return
    discovery_mode, acquisition_profile = _extract_payload_discovery_and_profile(
        preset, display_lang
    )
    if discovery_mode == DiscoveryMode.SINGLE_PAGE:
        return
    source.discovery_mode = discovery_mode
    source.acquisition_profile = acquisition_profile


def _extract_payload_discovery_and_profile(
    preset: SourcePreset,
    display_lang: DisplayLanguage,
) -> tuple[DiscoveryMode, dict[str, Any]]:
    payload = preset.to_source_payload(display_lang)
    raw_mode = payload.get("discovery_mode", preset.discovery_mode)
    discovery_mode = DiscoveryMode(str(raw_mode))
    raw_profile = payload.get("acquisition_profile")
    profile: dict[str, Any] = {}
    if isinstance(raw_profile, dict) and raw_profile:
        cloned = json.loads(json.dumps(raw_profile))
        if isinstance(cloned, dict):
            profile = cloned
    return discovery_mode, profile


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
    discovery_mode, acquisition_profile = _extract_payload_discovery_and_profile(
        preset, display_lang
    )
    return Source(
        id=uuid4(),
        user_id=user_id,
        name=preset.localized_name(display_lang),
        source_type=SourceType(preset.source_type),
        url=original_url,
        normalized_url=normalized_url,
        poll_interval_minutes=preset.poll_interval_minutes,
        status=ResourceStatus.ACTIVE,
        config=_preset_source_config(),
        source_family=SourceFamily(preset.source_family),
        acquisition_mode=AcquisitionMode.AUTO,
        discovery_mode=discovery_mode,
        profile_version="acq-source-v1",
        acquisition_profile=acquisition_profile,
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


def _prepare_sources(
    session: AsyncSession,
    *,
    user_id: UUID,
    display_lang: DisplayLanguage,
    source_specs: tuple[tuple[SourcePreset, str, str], ...],
    existing_sources: dict[str, Source],
) -> tuple[list[UUID], list[Source], int]:
    resolved_ids: list[UUID] = []
    created_sources: list[Source] = []
    reused = 0
    for item, original_url, normalized_url in source_specs:
        existing_source = existing_sources.get(normalized_url)
        if existing_source is not None:
            _merge_reused_source_config(existing_source)
            _maybe_upgrade_legacy_url_discovery(
                existing_source, preset=item, display_lang=display_lang
            )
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
        existing_sources[normalized_url] = source
        resolved_ids.append(source.id)
        created_sources.append(source)
    return resolved_ids, created_sources, reused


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

    await acquire_quota_lock(session, scope="radars", user_id=user_id)
    await acquire_quota_lock(session, scope="sources", user_id=user_id)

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
        await session.flush()

    resolved_ids, created_sources, sources_reused = _prepare_sources(
        session,
        user_id=user_id,
        display_lang=display_lang,
        source_specs=source_specs,
        existing_sources=existing_sources,
    )
    if created_sources:
        await session.flush()
        for source in created_sources:
            session.add(SourceAcquisitionState(source_id=source.id))

    sources_bound = await _bind_missing_sources(
        session,
        radar_id=radar.id,
        source_ids=resolved_ids,
        check_existing=existing_radar is not None,
    )
    await session.flush()
    await session.commit()
    return AppliedPresetResult(
        preset_id=preset.preset_id,
        radar_id=radar.id,
        radar_name=radar.name,
        sources_created=len(created_sources),
        sources_reused=sources_reused,
        sources_bound=sources_bound,
    )
