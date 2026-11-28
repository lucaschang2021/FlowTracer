"""Curated bilingual Policy/Tender/Grant preset catalog and one-click apply routes."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import User, get_current_user, get_session
from app.domains.preset_catalog import PresetLanguage, PresetRegion
from app.schemas.errors import documented_error
from app.schemas.saas import (
    PresetApplyRequest,
    PresetApplyResponse,
    PresetCatalogResponse,
    PresetRadarItem,
)
from app.services import saas_presets

router = APIRouter(
    responses={
        401: documented_error("Invalid access token"),
        404: documented_error("Preset not found"),
        422: documented_error("Invalid request"),
        429: documented_error("Free beta quota exceeded"),
    }
)


@router.get("", response_model=PresetCatalogResponse)
async def list_presets(
    region: PresetRegion | None = Query(None),
    language: PresetLanguage | None = Query(None),
    _user: User = Depends(get_current_user),
) -> PresetCatalogResponse:
    entries = saas_presets.list_catalog_presets(region=region, language=language)
    items = [PresetRadarItem.from_preset(radar, sources) for radar, sources in entries]
    return PresetCatalogResponse(items=items, total=len(items))


@router.post(
    "/{preset_id}/apply",
    response_model=PresetApplyResponse,
    status_code=status.HTTP_201_CREATED,
)
async def apply_preset(
    preset_id: str,
    request: Request,
    payload: PresetApplyRequest | None = None,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> PresetApplyResponse:
    resolved_language: PresetLanguage = payload.language if payload is not None else "bilingual"
    result = await saas_presets.apply_radar_preset(
        session,
        user_id=user.id,
        preset_id=preset_id,
        language=resolved_language,
        settings=getattr(request.app.state, "settings", None),
    )
    return PresetApplyResponse(
        preset_id=result.preset_id,
        radar_id=result.radar_id,
        radar_name=result.radar_name,
        sources_created=result.sources_created,
        sources_reused=result.sources_reused,
        sources_bound=result.sources_bound,
    )
