from __future__ import annotations

import importlib.util
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy.sql.dml import Delete
from sqlalchemy.sql.selectable import Select

from app.api.dependencies import get_current_user, get_session
from app.core.config import ConfigurationError, Settings, load_settings
from app.core.errors import AppError
from app.db.base import Base
from app.main import create_app
from app.models import UserWebhookConfig, WebhookAlertDelivery
from app.models.entities import (
    AcquisitionMode,
    Analysis,
    AnalysisStatus,
    DiscoveryMode,
    Radar,
    RadarSource,
    RadarType,
    ResourceStatus,
    Source,
    SourceAcquisitionState,
    SourceFamily,
    SourceType,
    User,
)
from app.services.saas_quotas import enforce_daily_analysis_quota
from app.services.saas_webhooks import mask_webhook_url
from app.services.webhook_push import (
    AlertItem,
    WebhookDeliveryResult,
    WebhookError,
    WebhookProvider,
    WebhookTarget,
)

BACKEND_ROOT = Path(__file__).resolve().parents[1]


class _ScalarResult:
    def __init__(self, items: list[Any]) -> None:
        self._items = items

    def all(self) -> list[Any]:
        return list(self._items)


class FakeAsyncSession:
    """In-memory AsyncSession double that evaluates SaaS preset/quota/webhook SQLAlchemy queries."""

    def __init__(self) -> None:
        self.radars: list[Radar] = []
        self.sources: list[Source] = []
        self.acquisition_states: list[SourceAcquisitionState] = []
        self.radar_sources: list[RadarSource] = []
        self.analyses: list[Analysis] = []
        self.webhook_configs: dict[UUID, UserWebhookConfig] = {}
        self.pending: list[Any] = []
        self.commit_count = 0

    def add(self, obj: Any) -> None:
        self.pending.append(obj)

    async def flush(self) -> None:
        for obj in self.pending:
            if isinstance(obj, Radar):
                if obj not in self.radars:
                    self.radars.append(obj)
            elif isinstance(obj, Source):
                if obj not in self.sources:
                    self.sources.append(obj)
            elif isinstance(obj, SourceAcquisitionState):
                self.acquisition_states.append(obj)
            elif isinstance(obj, RadarSource):
                self.radar_sources.append(obj)
            elif isinstance(obj, UserWebhookConfig):
                self.webhook_configs[obj.user_id] = obj
            elif isinstance(obj, Analysis):
                self.analyses.append(obj)
        self.pending.clear()

    async def commit(self) -> None:
        self.commit_count += 1
        await self.flush()

    async def rollback(self) -> None:
        self.pending.clear()

    async def scalar(self, statement: Select[Any]) -> Any:
        compiled = statement.compile()
        sql = str(compiled)
        params = compiled.params
        if "count(" in sql.lower():
            return self._eval_count(sql, params)
        if "FROM radars" in sql:
            user_id = params["user_id_1"]
            name = params["name_1"]
            for radar in self.radars:
                if radar.user_id == user_id and radar.name == name and radar.deleted_at is None:
                    return radar
            return None
        if "FROM user_webhook_configs" in sql:
            return self.webhook_configs.get(params["user_id_1"])
        raise AssertionError(f"Unsupported scalar query in FakeAsyncSession: {sql}")

    async def scalars(self, statement: Select[Any]) -> _ScalarResult:
        compiled = statement.compile()
        sql = str(compiled)
        params = compiled.params
        if "FROM sources" in sql:
            user_id = params["user_id_1"]
            urls = set(params["normalized_url_1"])
            matches = [
                src
                for src in self.sources
                if src.user_id == user_id and src.normalized_url in urls and src.deleted_at is None
            ]
            return _ScalarResult(matches)
        if "FROM radar_sources" in sql:
            radar_id = params["radar_id_1"]
            source_ids = set(params["source_id_1"])
            matches = [
                link.source_id
                for link in self.radar_sources
                if link.radar_id == radar_id and link.source_id in source_ids
            ]
            return _ScalarResult(matches)
        raise AssertionError(f"Unsupported scalars query in FakeAsyncSession: {sql}")

    async def execute(self, statement: Delete) -> None:
        compiled = statement.compile()
        sql = str(compiled)
        if "DELETE FROM user_webhook_configs" in sql:
            self.webhook_configs.pop(compiled.params["user_id_1"], None)
            return
        raise AssertionError(f"Unsupported execute statement in FakeAsyncSession: {sql}")

    def _eval_count(self, sql: str, params: dict[str, Any]) -> int:
        user_id = params["user_id_1"]
        if "FROM analyses" in sql:
            day_start = next(val for val in params.values() if isinstance(val, datetime))
            user_radar_ids = {item.id for item in self.radars if item.user_id == user_id}
            active_statuses = {AnalysisStatus.RUNNING, AnalysisStatus.COMPLETED}
            return sum(
                1
                for item in self.analyses
                if item.radar_id in user_radar_ids
                and item.status in active_statuses
                and (item.updated_at or item.created_at) >= day_start
            )
        if "FROM radars" in sql:
            return sum(
                1 for item in self.radars if item.user_id == user_id and item.deleted_at is None
            )
        if "FROM sources" in sql:
            return sum(
                1 for item in self.sources if item.user_id == user_id and item.deleted_at is None
            )
        raise AssertionError(f"Unsupported count query in FakeAsyncSession: {sql}")


def _make_user() -> User:
    return User(
        id=uuid4(),
        email="beta@example.com",
        password_hash="not-a-real-hash",  # noqa: S106
        display_name="Beta User",
        is_active=True,
    )


def _build_client(
    *,
    session: FakeAsyncSession,
    user: User | None,
    settings: Settings | None = None,
    webhook_sender: Any = None,
) -> httpx.AsyncClient:
    app = create_app(settings or Settings())
    if webhook_sender is not None:
        app.state.webhook_alert_sender = webhook_sender

    async def _override_session() -> AsyncIterator[FakeAsyncSession]:
        yield session

    app.dependency_overrides[get_session] = _override_session
    if user is not None:
        app.dependency_overrides[get_current_user] = lambda: user

    transport = httpx.ASGITransport(app=app)
    return httpx.AsyncClient(transport=transport, base_url="http://testserver")


@pytest.mark.asyncio
async def test_saas_routes_require_bearer_authentication(test_environment: None) -> None:
    session = FakeAsyncSession()
    async with _build_client(session=session, user=None) as client:
        responses = [
            await client.get("/api/v1/presets"),
            await client.post("/api/v1/presets/cn-central-provincial-policy/apply"),
            await client.get("/api/v1/webhooks/config"),
            await client.put(
                "/api/v1/webhooks/config",
                json={"provider": "feishu", "webhook_url": "https://open.feishu.cn/hook/abc"},
            ),
            await client.delete("/api/v1/webhooks/config"),
            await client.post("/api/v1/webhooks/test"),
        ]
    for response in responses:
        assert response.status_code == 401
        assert response.json()["error"]["code"] == "invalid_access_token"


@pytest.mark.asyncio
async def test_presets_list_and_filters_match_frozen_contract(test_environment: None) -> None:
    session = FakeAsyncSession()
    user = _make_user()
    async with _build_client(session=session, user=user) as client:
        all_resp = await client.get("/api/v1/presets")
        cn_resp = await client.get("/api/v1/presets", params={"region": "cn"})
        global_bilingual = await client.get(
            "/api/v1/presets", params={"region": "global", "language": "bilingual"}
        )
        invalid_region = await client.get("/api/v1/presets", params={"region": "mars"})

    assert all_resp.status_code == 200
    body = all_resp.json()
    assert body["total"] == len(body["items"]) == 5
    first = body["items"][0]
    assert set(first) == {
        "id",
        "name_zh",
        "name_en",
        "description_zh",
        "description_en",
        "region",
        "language",
        "radar_type",
        "categories",
        "keywords",
        "sources",
    }
    assert first["sources"]
    assert set(first["sources"][0]) == {
        "id",
        "name_zh",
        "name_en",
        "url",
        "source_type",
        "source_family",
        "region",
        "language",
        "poll_interval_minutes",
    }

    assert cn_resp.status_code == 200
    assert cn_resp.json()["total"] == 2
    assert all(item["region"] == "cn" for item in cn_resp.json()["items"])

    assert global_bilingual.status_code == 200
    assert global_bilingual.json()["total"] == 2
    assert all(
        item["region"] == "global" and item["language"] == "bilingual"
        for item in global_bilingual.json()["items"]
    )
    assert invalid_region.status_code == 422


@pytest.mark.asyncio
async def test_apply_preset_is_idempotent_and_reuses_existing_sources(
    test_environment: None,
) -> None:
    session = FakeAsyncSession()
    user = _make_user()
    preexisting_source = Source(
        id=uuid4(),
        user_id=user.id,
        name="Existing Gov CN",
        source_type=SourceType.URL,
        url="https://www.gov.cn/zhengce/zuixin/",
        normalized_url="https://www.gov.cn/zhengce/zuixin/",
        poll_interval_minutes=60,
        status=ResourceStatus.ACTIVE,
        config={},
        source_family=SourceFamily.POLICY,
        acquisition_mode=AcquisitionMode.AUTO,
        discovery_mode=DiscoveryMode.SINGLE_PAGE,
        profile_version="acq-source-v1",
        acquisition_profile={},
    )
    session.sources.append(preexisting_source)

    async with _build_client(session=session, user=user) as client:
        missing = await client.post("/api/v1/presets/does-not-exist/apply")
        extra_field = await client.post(
            "/api/v1/presets/cn-central-provincial-policy/apply",
            json={"language": "zh", "unexpected": True},
        )
        first = await client.post(
            "/api/v1/presets/cn-central-provincial-policy/apply",
            json={"language": "bilingual"},
        )
        second = await client.post("/api/v1/presets/cn-central-provincial-policy/apply")
        english = await client.post(
            "/api/v1/presets/cn-central-provincial-policy/apply",
            json={"language": "en"},
        )

    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "preset_not_found"
    assert extra_field.status_code == 422

    assert first.status_code == 201
    first_data = first.json()
    assert first_data["preset_id"] == "cn-central-provincial-policy"
    assert first_data["radar_name"] == "中国中央与省级产业政策雷达"
    assert first_data["sources_created"] == 2
    assert first_data["sources_reused"] == 1
    assert first_data["sources_bound"] == 3
    assert len(session.acquisition_states) == 2

    assert second.status_code == 201
    second_data = second.json()
    assert second_data["radar_id"] == first_data["radar_id"]
    assert second_data["sources_created"] == 0
    assert second_data["sources_reused"] == 3
    assert second_data["sources_bound"] == 0

    assert english.status_code == 201
    english_data = english.json()
    assert english_data["radar_name"] == "China Central & Provincial Policy Radar"
    assert english_data["radar_id"] != first_data["radar_id"]
    assert english_data["sources_created"] == 0
    assert english_data["sources_reused"] == 3
    assert english_data["sources_bound"] == 3


@pytest.mark.asyncio
async def test_free_beta_quotas_enforce_radar_source_and_daily_analysis_limits(
    monkeypatch: pytest.MonkeyPatch,
    test_environment: None,
) -> None:
    monkeypatch.setenv("FREE_BETA_MAX_RADARS", "1")
    monkeypatch.setenv("FREE_BETA_MAX_SOURCES", "3")
    monkeypatch.setenv("FREE_BETA_DAILY_ANALYSES", "2")
    settings = load_settings()
    assert settings.free_beta_max_radars == 1
    assert settings.free_beta_max_sources == 3
    assert settings.free_beta_daily_analyses == 2

    session = FakeAsyncSession()
    user = _make_user()
    async with _build_client(session=session, user=user, settings=settings) as client:
        ok_first = await client.post("/api/v1/presets/cn-central-provincial-policy/apply")
        ok_idempotent = await client.post("/api/v1/presets/cn-central-provincial-policy/apply")
        radar_blocked = await client.post("/api/v1/presets/cn-public-procurement-tender/apply")

    assert ok_first.status_code == 201
    assert ok_idempotent.status_code == 201
    assert radar_blocked.status_code == 429
    assert radar_blocked.json()["error"]["code"] == "quota_exceeded"
    assert radar_blocked.json()["error"]["details"]["resource"] == "radars"

    monkeypatch.setenv("FREE_BETA_MAX_RADARS", "5")
    monkeypatch.setenv("FREE_BETA_MAX_SOURCES", "2")
    source_cap_settings = load_settings()
    fresh_session = FakeAsyncSession()
    async with _build_client(
        session=fresh_session, user=user, settings=source_cap_settings
    ) as client:
        source_blocked = await client.post("/api/v1/presets/cn-central-provincial-policy/apply")
    assert source_blocked.status_code == 429
    assert source_blocked.json()["error"]["details"]["resource"] == "sources"
    assert fresh_session.radars == []
    assert fresh_session.sources == []

    now = datetime(2026, 11, 23, 12, 0, tzinfo=UTC)
    yesterday = now - timedelta(days=1)
    radar_id = session.radars[0].id
    session.analyses.extend(
        [
            Analysis(
                id=uuid4(),
                radar_id=radar_id,
                status=AnalysisStatus.COMPLETED,
                created_at=yesterday,
                updated_at=yesterday,
            ),
            Analysis(
                id=uuid4(),
                radar_id=radar_id,
                status=AnalysisStatus.COMPLETED,
                created_at=now - timedelta(hours=2),
                updated_at=now - timedelta(hours=2),
            ),
            Analysis(
                id=uuid4(),
                radar_id=radar_id,
                status=AnalysisStatus.RUNNING,
                created_at=now - timedelta(hours=1),
                updated_at=now - timedelta(hours=1),
            ),
        ]
    )
    with pytest.raises(AppError) as quota_err:
        await enforce_daily_analysis_quota(
            session, user_id=user.id, settings=settings, additional=1, now=now
        )
    assert quota_err.value.status_code == 429
    assert quota_err.value.details["resource"] == "daily_analyses"
    assert quota_err.value.details["current"] == 2

    monkeypatch.setenv("FREE_BETA_MAX_RADARS", "-1")
    with pytest.raises(ConfigurationError) as cfg_err:
        load_settings()
    assert "FREE_BETA_MAX_RADARS" in str(cfg_err.value)
    assert "-1" not in str(cfg_err.value)


@pytest.mark.asyncio
async def test_webhook_config_crud_masking_and_ssrf_validation(test_environment: None) -> None:
    session = FakeAsyncSession()
    user = _make_user()
    secret_token = "99999999-secret-token-value-abcd"  # noqa: S105
    feishu_url = f"https://open.feishu.cn/open-apis/bot/v2/hook/{secret_token}"
    rotated_token = "rotated-secret-token-wxyz"  # noqa: S105
    dingtalk_url = f"https://oapi.dingtalk.com/robot/send?access_token={rotated_token}"

    assert mask_webhook_url(feishu_url) == "https://open.feishu.cn/...abcd"
    assert mask_webhook_url(dingtalk_url) == "https://oapi.dingtalk.com/...wxyz"
    assert mask_webhook_url("https://hooks.example.com/ab") == "https://hooks.example.com/..."

    async with _build_client(session=session, user=user) as client:
        initial = await client.get("/api/v1/webhooks/config")
        missing_url = await client.put(
            "/api/v1/webhooks/config",
            json={
                "provider": "feishu",
                "webhook_url": "   ",
                "language": "bilingual",
                "enabled": True,
                "min_score": 80,
                "daily_digest_enabled": True,
            },
        )
        bad_urls = [
            "http://open.feishu.cn/open-apis/bot/v2/hook/secret12345",
            "https://127.0.0.1/hook/secret12345",
            "https://169.254.169.254/latest/meta-data",
            "https://user:pass@open.feishu.cn/hook/secret12345",
            "https://open.feishu.cn:8443/hook/secret12345",
            "https://metadata.google.internal/hook",
        ]
        rejected = [
            await client.put(
                "/api/v1/webhooks/config",
                json={"provider": "feishu", "webhook_url": url},
            )
            for url in bad_urls
        ]
        created = await client.put(
            "/api/v1/webhooks/config",
            json={
                "provider": "feishu",
                "webhook_url": feishu_url,
                "language": "zh",
                "enabled": True,
                "min_score": 82,
                "daily_digest_enabled": False,
            },
        )
        fetched = await client.get("/api/v1/webhooks/config")
        updated_without_url = await client.put(
            "/api/v1/webhooks/config",
            json={
                "provider": "feishu",
                "language": "en",
                "enabled": False,
                "min_score": 90,
                "daily_digest_enabled": True,
            },
        )
        rotated = await client.put(
            "/api/v1/webhooks/config",
            json={
                "provider": "dingtalk",
                "webhook_url": dingtalk_url,
                "language": "bilingual",
                "enabled": True,
                "min_score": 75,
                "daily_digest_enabled": True,
            },
        )
        deleted = await client.delete("/api/v1/webhooks/config")
        deleted_again = await client.delete("/api/v1/webhooks/config")
        after_delete = await client.get("/api/v1/webhooks/config")

    assert initial.status_code == 200
    assert initial.json() == {
        "configured": False,
        "provider": None,
        "masked_target": None,
        "language": "bilingual",
        "enabled": False,
        "min_score": 75,
        "daily_digest_enabled": True,
        "last_sent_at": None,
        "last_error_code": None,
    }
    assert missing_url.status_code == 422
    assert missing_url.json()["error"]["code"] == "webhook_url_required"

    for response in rejected:
        assert response.status_code == 422
        assert "secret12345" not in response.text
        assert "user:pass" not in response.text

    assert created.status_code == 200
    assert created.json()["configured"] is True
    assert created.json()["provider"] == "feishu"
    assert created.json()["masked_target"] == "https://open.feishu.cn/...abcd"
    assert secret_token not in created.text
    assert secret_token not in fetched.text
    assert fetched.json()["min_score"] == 82

    assert updated_without_url.status_code == 200
    assert updated_without_url.json()["masked_target"] == "https://open.feishu.cn/...abcd"
    assert updated_without_url.json()["min_score"] == 90
    assert updated_without_url.json()["enabled"] is False
    assert updated_without_url.json()["language"] == "en"

    assert rotated.status_code == 200
    assert rotated.json()["provider"] == "dingtalk"
    assert rotated.json()["masked_target"] == "https://oapi.dingtalk.com/...wxyz"
    assert rotated_token not in rotated.text

    assert deleted.status_code == 204
    assert deleted_again.status_code == 204
    assert after_delete.json()["configured"] is False


@pytest.mark.asyncio
async def test_webhook_test_delivery_success_failure_and_unconfigured(
    test_environment: None,
) -> None:
    session = FakeAsyncSession()
    user = _make_user()
    secret_url = "https://hooks.slack.com/services/T00000000/B00000000/supersecret9876"  # noqa: S105
    seen_calls: list[tuple[WebhookTarget, AlertItem]] = []
    mode = {"fail": False}

    async def fake_sender(target: WebhookTarget, item: AlertItem) -> WebhookDeliveryResult:
        seen_calls.append((target, item))
        if mode["fail"]:
            raise WebhookError("provider_rejected", "Rejected", retryable=False, status_code=200)
        return WebhookDeliveryResult(
            delivered=True,
            provider=target.provider,
            status_code=200,
            payload_bytes=512,
        )

    async with _build_client(session=session, user=user, webhook_sender=fake_sender) as client:
        unconfigured = await client.post("/api/v1/webhooks/test")
        await client.put(
            "/api/v1/webhooks/config",
            json={
                "provider": "slack",
                "webhook_url": secret_url,
                "language": "bilingual",
                "enabled": True,
                "min_score": 75,
                "daily_digest_enabled": True,
            },
        )
        ok_test = await client.post("/api/v1/webhooks/test")
        after_ok = await client.get("/api/v1/webhooks/config")

        window_started = datetime(2026, 11, 23, 10, 0, tzinfo=UTC)
        digest_at = datetime(2026, 11, 23, 1, 0, tzinfo=UTC)
        backoff_until = datetime(2026, 11, 25, 14, 0, tzinfo=UTC)
        stored_cfg = session.webhook_configs[user.id]
        stored_cfg.alert_window_started_at = window_started
        stored_cfg.last_digest_sent_at = digest_at
        stored_cfg.alert_backoff_until = backoff_until
        stored_cfg.consecutive_alert_failures = 4

        ok_test_again = await client.post("/api/v1/webhooks/test")
        assert ok_test_again.status_code == 200
        assert stored_cfg.alert_window_started_at == window_started
        assert stored_cfg.last_digest_sent_at == digest_at
        assert stored_cfg.alert_backoff_until is None
        assert stored_cfg.consecutive_alert_failures == 0

        stored_cfg.alert_backoff_until = backoff_until
        stored_cfg.consecutive_alert_failures = 3
        mode["fail"] = True
        failed_test = await client.post("/api/v1/webhooks/test")
        after_fail = await client.get("/api/v1/webhooks/config")
        assert stored_cfg.alert_window_started_at == window_started
        assert stored_cfg.last_digest_sent_at == digest_at
        assert stored_cfg.alert_backoff_until == backoff_until
        assert stored_cfg.consecutive_alert_failures == 3

        # Disabling then re-enabling resets alert backoff & consecutive failure counters.
        await client.put(
            "/api/v1/webhooks/config",
            json={
                "provider": "slack",
                "language": "bilingual",
                "enabled": False,
                "min_score": 75,
                "daily_digest_enabled": True,
            },
        )
        assert stored_cfg.alert_backoff_until == backoff_until
        assert stored_cfg.consecutive_alert_failures == 3
        await client.put(
            "/api/v1/webhooks/config",
            json={
                "provider": "slack",
                "language": "bilingual",
                "enabled": True,
                "min_score": 75,
                "daily_digest_enabled": True,
            },
        )
        assert stored_cfg.alert_backoff_until is None
        assert stored_cfg.consecutive_alert_failures == 0
        assert stored_cfg.alert_window_started_at == window_started
        assert stored_cfg.last_digest_sent_at == digest_at

        # Target change also resets backoff & consecutive failure counters.
        stored_cfg.alert_backoff_until = backoff_until
        stored_cfg.consecutive_alert_failures = 2
        await client.put(
            "/api/v1/webhooks/config",
            json={
                "provider": "discord",
                "webhook_url": "https://discord.com/api/webhooks/123456789/rotatedsecret",
                "language": "bilingual",
                "enabled": True,
                "min_score": 75,
                "daily_digest_enabled": True,
            },
        )
        assert stored_cfg.alert_backoff_until is None
        assert stored_cfg.consecutive_alert_failures == 0
        assert stored_cfg.last_error_code is None

    assert unconfigured.status_code == 404
    assert unconfigured.json()["error"]["code"] == "webhook_not_configured"

    assert ok_test.status_code == 200
    assert ok_test.json() == {
        "delivered": True,
        "provider": "slack",
        "status_code": 200,
        "error_code": None,
    }
    assert after_ok.json()["last_sent_at"] is not None
    assert after_ok.json()["last_error_code"] is None
    assert "supersecret9876" not in ok_test.text
    assert "supersecret9876" not in repr(session.webhook_configs[user.id])

    assert failed_test.status_code == 200
    assert failed_test.json() == {
        "delivered": False,
        "provider": "slack",
        "status_code": 200,
        "error_code": "provider_rejected",
    }
    assert after_fail.json()["last_error_code"] == "provider_rejected"
    assert len(seen_calls) == 3
    assert seen_calls[0][0].provider is WebhookProvider.SLACK
    assert seen_calls[0][1].recommendation == "act_now"


def test_user_webhook_config_model_and_migrations_0010_0011_contract() -> None:
    assert "user_webhook_configs" in Base.metadata.tables
    assert "webhook_alert_deliveries" in Base.metadata.tables
    cfg_table = Base.metadata.tables["user_webhook_configs"]
    expected_cfg_columns = {
        "user_id",
        "provider",
        "webhook_url",
        "language",
        "enabled",
        "min_score",
        "daily_digest_enabled",
        "last_sent_at",
        "last_error_code",
        "last_digest_sent_at",
        "alert_window_started_at",
        "alert_backoff_until",
        "consecutive_alert_failures",
        "created_at",
        "updated_at",
    }
    assert set(cfg_table.columns.keys()) == expected_cfg_columns
    assert "last_alert_cursor_at" not in cfg_table.columns
    assert "last_alert_cursor_id" not in cfg_table.columns
    assert any(
        constraint.name == "ck_user_webhook_configs_fail_count"
        for constraint in cfg_table.constraints
    )

    delivery_table = Base.metadata.tables["webhook_alert_deliveries"]
    expected_delivery_columns = {
        "notification_id",
        "user_id",
        "status",
        "attempts",
        "next_attempt_at",
        "claimed_at",
        "delivered_at",
        "last_error_code",
        "created_at",
        "updated_at",
    }
    assert set(delivery_table.columns.keys()) == expected_delivery_columns
    assert {idx.name for idx in delivery_table.indexes} == {
        "ix_webhook_alert_deliveries_user_status_next",
        "ix_webhook_alert_deliveries_status_claimed",
    }
    sample = UserWebhookConfig(
        user_id=uuid4(),
        provider="feishu",
        webhook_url="https://open.feishu.cn/open-apis/bot/v2/hook/must-never-appear",
    )
    assert "must-never-appear" not in repr(sample)
    delivery_sample = WebhookAlertDelivery(
        notification_id=uuid4(), user_id=uuid4(), status="claimed", attempts=1
    )
    assert "claimed" in repr(delivery_sample)

    migration_0010_path = (
        BACKEND_ROOT / "alembic" / "versions" / "20261123_0010_saas_webhook_configs.py"
    )
    source_0010 = migration_0010_path.read_text(encoding="utf-8")
    for forbidden_0011_col in (
        "last_alert_cursor_at",
        "last_alert_cursor_id",
        "last_digest_sent_at",
        "alert_window_started_at",
        "alert_backoff_until",
        "consecutive_alert_failures",
    ):
        assert forbidden_0011_col not in source_0010

    spec_0010 = importlib.util.spec_from_file_location("migration_0010", migration_0010_path)
    assert spec_0010 is not None and spec_0010.loader is not None
    mod_0010 = importlib.util.module_from_spec(spec_0010)
    spec_0010.loader.exec_module(mod_0010)
    assert mod_0010.revision == "20261123_0010"
    assert mod_0010.down_revision == "20261006_0009"
    assert callable(mod_0010.upgrade)
    assert callable(mod_0010.downgrade)

    migration_0011_path = (
        BACKEND_ROOT / "alembic" / "versions" / "20261125_0011_webhook_delivery_tracking.py"
    )
    source_0011 = migration_0011_path.read_text(encoding="utf-8")
    for required_token in (
        "last_digest_sent_at",
        "alert_window_started_at",
        "alert_backoff_until",
        "consecutive_alert_failures",
        "ck_user_webhook_configs_fail_count",
        "webhook_alert_deliveries",
        "ck_webhook_alert_deliveries_status",
        "ck_webhook_alert_deliveries_attempts",
        "ix_webhook_alert_deliveries_user_status_next",
        "ix_webhook_alert_deliveries_status_claimed",
        "SET alert_window_started_at = last_sent_at",
        "refusing to drop webhook_alert_deliveries",
    ):
        assert required_token in source_0011

    spec_0011 = importlib.util.spec_from_file_location("migration_0011", migration_0011_path)
    assert spec_0011 is not None and spec_0011.loader is not None
    mod_0011 = importlib.util.module_from_spec(spec_0011)
    spec_0011.loader.exec_module(mod_0011)
    assert mod_0011.revision == "20261125_0011"
    assert mod_0011.down_revision == "20261123_0010"
    assert callable(mod_0011.upgrade)
    assert callable(mod_0011.downgrade)

    migration_0012_path = (
        BACKEND_ROOT / "alembic" / "versions" / "20261127_0012_personal_wechat_webhooks.py"
    )
    spec_0012 = importlib.util.spec_from_file_location("migration_0012", migration_0012_path)
    assert spec_0012 is not None and spec_0012.loader is not None
    mod_0012 = importlib.util.module_from_spec(spec_0012)
    spec_0012.loader.exec_module(mod_0012)
    assert mod_0012.revision == "20261127_0012"
    assert mod_0012.down_revision == "20261125_0011"
    assert callable(mod_0012.upgrade)
    assert callable(mod_0012.downgrade)
    assert RadarType.POLICY.value == "policy"


@pytest.mark.asyncio
async def test_personal_wechat_webhook_providers_crud_and_masking(
    test_environment: None,
) -> None:
    session = FakeAsyncSession()
    user = _make_user()
    sc_key = "SCT2998877secretkey1234"
    pp_tok = "pushplus-secret-token-7788"
    async with _build_client(session=session, user=user) as client:
        sc = await client.put(
            "/api/v1/webhooks/config",
            json={
                "provider": "serverchan",
                "webhook_url": f"https://sctapi.ftqq.com/{sc_key}.send",
                "language": "zh",
                "enabled": True,
                "min_score": 75,
                "daily_digest_enabled": True,
            },
        )
        pp = await client.put(
            "/api/v1/webhooks/config",
            json={
                "provider": "pushplus",
                "webhook_url": f"https://www.pushplus.plus/send?token={pp_tok}",
                "language": "zh",
                "enabled": True,
                "min_score": 75,
                "daily_digest_enabled": True,
            },
        )
    assert sc.status_code == 200
    assert sc.json()["provider"] == "serverchan"
    assert sc_key not in sc.text
    assert pp.status_code == 200
    assert pp.json()["provider"] == "pushplus"
    assert pp_tok not in pp.text
