"""SaaS Web MVP REST schemas for curated presets and masked webhook configuration."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, field_validator

from app.domains.preset_catalog import (
    PresetLanguage,
    PresetRadarType,
    PresetRegion,
    PresetSourceFamily,
    PresetSourceType,
    RadarPreset,
    SourcePreset,
)

WebhookProviderLiteral = Literal[
    "feishu", "dingtalk", "wecom", "serverchan", "pushplus", "slack", "discord", "generic"
]
WebhookLanguageLiteral = Literal["zh", "en", "bilingual"]


class StrictSaaSSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PresetSourceItem(StrictSaaSSchema):
    id: str
    name_zh: str
    name_en: str
    url: str
    source_type: PresetSourceType
    source_family: PresetSourceFamily
    region: PresetRegion
    language: PresetLanguage
    poll_interval_minutes: int

    @classmethod
    def from_preset(cls, preset: SourcePreset) -> PresetSourceItem:
        return cls(
            id=preset.preset_id,
            name_zh=preset.name_zh,
            name_en=preset.name_en,
            url=preset.url,
            source_type=preset.source_type,
            source_family=preset.source_family,
            region=preset.region,
            language=preset.language,
            poll_interval_minutes=preset.poll_interval_minutes,
        )


class PresetRadarItem(StrictSaaSSchema):
    id: str
    name_zh: str
    name_en: str
    description_zh: str
    description_en: str
    region: PresetRegion
    language: PresetLanguage
    radar_type: PresetRadarType
    categories: list[str]
    keywords: list[str]
    sources: list[PresetSourceItem]

    @classmethod
    def from_preset(
        cls,
        preset: RadarPreset,
        sources: tuple[SourcePreset, ...],
    ) -> PresetRadarItem:
        return cls(
            id=preset.preset_id,
            name_zh=preset.name_zh,
            name_en=preset.name_en,
            description_zh=preset.description_zh,
            description_en=preset.description_en,
            region=preset.region,
            language=preset.language,
            radar_type=preset.radar_type,
            categories=list(preset.categories),
            keywords=list(preset.localized_keywords("bilingual")),
            sources=[PresetSourceItem.from_preset(item) for item in sources],
        )


class PresetCatalogResponse(StrictSaaSSchema):
    items: list[PresetRadarItem]
    total: int


class PresetApplyRequest(StrictSaaSSchema):
    language: PresetLanguage = "bilingual"


class PresetApplyResponse(StrictSaaSSchema):
    preset_id: str
    radar_id: UUID
    radar_name: str
    sources_created: int
    sources_reused: int
    sources_bound: int


class WebhookConfigUpsertRequest(StrictSaaSSchema):
    provider: WebhookProviderLiteral
    webhook_url: str | None = Field(default=None, max_length=2048)
    language: WebhookLanguageLiteral = "bilingual"
    enabled: StrictBool = True
    min_score: StrictInt = Field(75, ge=0, le=100)
    daily_digest_enabled: StrictBool = True

    @field_validator("webhook_url", mode="before")
    @classmethod
    def normalize_webhook_url(cls, value: Any) -> Any:
        if value is None or not isinstance(value, str):
            return value
        normalized = value.strip()
        return normalized or None


class WebhookConfigResponse(StrictSaaSSchema):
    configured: bool
    provider: WebhookProviderLiteral | None
    masked_target: str | None
    language: WebhookLanguageLiteral
    enabled: bool
    min_score: int
    daily_digest_enabled: bool
    last_sent_at: datetime | None
    last_error_code: str | None


class WebhookTestResponse(StrictSaaSSchema):
    delivered: bool
    provider: WebhookProviderLiteral
    status_code: int | None
    error_code: str | None
