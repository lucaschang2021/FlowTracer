from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_vercel_json_declares_valid_hobby_schedules_alongside_services() -> None:
    config = json.loads((REPO_ROOT / "vercel.json").read_text(encoding="utf-8"))
    assert "services" in config and "schedules" in config
    schedules = config["schedules"]
    assert set(schedules) == {"scheduled-collect", "daily-digest"}
    assert schedules["scheduled-collect"]["path"] == "/api/internal/schedules/collect"
    assert schedules["scheduled-collect"]["requestMethod"] == "POST"
    assert schedules["scheduled-collect"]["timezone"] == "Asia/Shanghai"
    assert schedules["daily-digest"]["path"] == "/api/internal/schedules/daily-digest"
    assert schedules["daily-digest"]["requestMethod"] == "POST"
    assert schedules["daily-digest"]["timezone"] == "Asia/Shanghai"
    assert "jitter" not in schedules["scheduled-collect"]
    assert "jitter" not in schedules["daily-digest"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "endpoint",
    [
        "/api/internal/schedules/collect",
        "/api/internal/schedules/daily-digest",
        "/api/internal/schedules/evaluate",
    ],
)
async def test_vercel_schedule_routes_fail_closed_on_missing_or_wrong_cron_secret(
    monkeypatch: pytest.MonkeyPatch,
    test_environment: None,
    endpoint: str,
) -> None:
    import vercel_entry

    monkeypatch.setattr(vercel_entry, "_MIGRATION_DONE", True)
    transport = httpx.ASGITransport(app=vercel_entry.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        monkeypatch.delenv("CRON_SECRET", raising=False)
        unconfigured = await client.post(endpoint)
        assert unconfigured.status_code == 503
        assert unconfigured.json()["error"]["code"] == "cron_not_configured"

        monkeypatch.setenv("CRON_SECRET", "short")
        too_short = await client.post(endpoint, headers={"Authorization": "Bearer short"})
        assert too_short.status_code == 503

        secret = "test-cron-secret-value-at-least-32-chars"  # noqa: S105
        monkeypatch.setenv("CRON_SECRET", secret)
        wrong = await client.post(endpoint, headers={"Authorization": "Bearer wrong-token"})
        assert wrong.status_code == 401
        assert wrong.json()["error"]["code"] == "unauthorized"


@pytest.mark.asyncio
async def test_vercel_evaluate_rejects_rescore_fake_while_fake_provider_active(
    monkeypatch: pytest.MonkeyPatch,
    test_environment: None,
) -> None:
    import vercel_entry
    from app.core.config import get_settings

    get_settings.cache_clear()
    monkeypatch.setattr(vercel_entry, "_MIGRATION_DONE", True)
    secret = "test-cron-secret-value-at-least-32-chars"  # noqa: S105
    monkeypatch.setenv("CRON_SECRET", secret)
    monkeypatch.setenv("AI_PROVIDER", "fake")
    get_settings.cache_clear()

    transport = httpx.ASGITransport(app=vercel_entry.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        resp = await client.post(
            "/api/internal/schedules/evaluate",
            params={"rescore_fake": "true", "limit": 5},
            headers={"Authorization": f"Bearer {secret}"},
        )
    get_settings.cache_clear()
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "fake_provider_active"


@pytest.mark.asyncio
async def test_vercel_daily_digest_endpoint_calls_dispatcher_with_valid_secret(
    monkeypatch: pytest.MonkeyPatch,
    test_environment: None,
) -> None:
    import vercel_entry
    from app.services.webhook_dispatch import DigestDispatchSummary

    monkeypatch.setattr(vercel_entry, "_MIGRATION_DONE", True)
    secret = "test-cron-secret-value-at-least-32-chars"  # noqa: S105
    monkeypatch.setenv("CRON_SECRET", secret)

    async def fake_with_db(_settings: Any, operation: Any) -> Any:
        return await operation(None)

    async def fake_digests(_factory: Any) -> DigestDispatchSummary:
        return DigestDispatchSummary(
            users_checked=2, digests_sent=1, users_skipped=1, users_failed=0
        )

    monkeypatch.setattr(vercel_entry, "with_database", fake_with_db)
    monkeypatch.setattr(vercel_entry, "dispatch_daily_digests", fake_digests)

    transport = httpx.ASGITransport(app=vercel_entry.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        resp = await client.post(
            "/api/internal/schedules/daily-digest",
            headers={"Authorization": f"Bearer {secret}"},
        )
    assert resp.status_code == 200
    assert resp.json() == {
        "ok": True,
        "users_checked": 2,
        "digests_sent": 1,
        "users_skipped": 1,
        "users_failed": 0,
    }
