"""Reproducible real-PostgreSQL 16 E2E acceptance suite for SaaS Web MVP (Wave 5).

Requires ``TEST_DATABASE_URL`` pointing at an isolated PostgreSQL test database
whose name contains ``_test`` (matching ``test_opportunity.py`` / ``test_resources.py``).

Covers:
1. P1-A + P2: Upgrade from published ``20261123_0010`` to ``20261125_0011`` preserving data,
   cutover backfill ``alert_window_started_at = last_sent_at`` (zero replay of already-sent unread
   alerts while delivering unsent unread & new alerts), non-empty ``webhook_alert_deliveries``
   downgrade guard, clean downgrade/re-upgrade, and ``alembic check``.
2. P1-1 / P2-1 / P2-2 / P2-3: Preset first-apply (5 radars, 14 sources, 19 bindings),
   idempotent re-apply, concurrent ``asyncio.gather`` ``apply_radar_preset`` under tight
   quota, legacy ``SINGLE_PAGE``+``{}`` URL upgrade, and preservation of user custom
   profiles / explicit ``policy_profile_enabled=False`` / ``freelance-v1`` opt-outs.
3. P1-2 / P1-5 / P2-3 / P2-4 / P2-5: Grants.gov RSS + untitled multi-font PDF pipeline
   scoring both ``opportunity`` and ``academic`` radars on ``policy-tender-grant-score-v1``
   with ``ActionPayload``, ``17:00+08:00 -> 09:00Z``, ``USD 2-5 million -> 2M..5M``,
   and bilateral ``(deadline_after, deadline_before)`` active window filtering.
4. P1-3: Real PostgreSQL ``pg_advisory_xact_lock`` concurrent quotas on radars, sources,
   and daily analyses (``quota_exceeded`` with zero extra LLM calls).
5. P1-B: Fair per-user round-robin scheduling + exponential backoff + 51-item backlog +
   interleaved test/digest isolation.
6. P1-C: Real two-connection PostgreSQL out-of-order commit visibility (N1 older than N2
   commits after N2 is delivered) + overlapping ``asyncio.gather`` dispatcher deduplication.
7. Wave 6 P1 #1/#2: Slow 39-item batch per-claim clock + overlapping dispatcher (39 sends),
   stale-claim writeback rejection, and mid-batch disable/delete/rotation config fencing.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import subprocess
import sys
import zlib
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.core.config import Settings
from app.core.errors import AppError
from app.domains.policy_tender_grant_policy import POLICY_PAYLOAD_VERSION, POLICY_SCORE_VERSION
from app.domains.preset_catalog import RADAR_PRESETS, get_source_preset
from app.domains.provider_ports import (
    AnalysisRequest,
    OpportunityEvaluationRequest,
    ProviderResponse,
    ProviderUsage,
)
from app.models.entities import (
    AIUsageRecord,
    Analysis,
    AnalysisStatus,
    CollectionRun,
    CollectionRunStatus,
    CollectionTriggerType,
    DiscoveryMode,
    Notification,
    NotificationPriority,
    NotificationStatus,
    Radar,
    RadarSource,
    RadarType,
    RawItem,
    RawItemStatus,
    ResourceStatus,
    Source,
    SourceAcquisitionState,
    SourceFamily,
    SourceType,
    User,
)
from app.models.evidence import AcquisitionSnapshot, SourceArtifact
from app.models.opportunity import OpportunityActionPayload, OpportunityItem, OpportunityScore
from app.models.saas import UserWebhookConfig, WebhookAlertDelivery
from app.schemas.resources import AcquisitionProfileV1, RadarCreate, SourceCreate
from app.services import (
    intelligence,
    opportunity_queries,
    resources,
    saas_presets,
    saas_webhooks,
)
from app.services.acquisition_parsers import parse_feed, parse_pdf
from app.services.acquisition_types import FetchResponse
from app.services.change_tracking import record_version_evidence
from app.services.cleaning import clean_raw_item
from app.services.opportunity_evaluation import (
    dispatch_pending_opportunities,
    select_evaluation_profile,
)
from app.services.opportunity_ingest import record_opportunity_items
from app.services.url_normalization import normalize_source_url
from app.services.webhook_delivery_store import (
    DELIVERY_DELIVERED,
    DELIVERY_FAILED,
    claim_alert_delivery,
    mark_delivery_failed,
    mark_delivery_skipped,
    mark_delivery_succeeded,
)
from app.services.webhook_dispatch import (
    DigestDispatchSummary,
    dispatch_daily_digests,
    dispatch_recent_notification_alerts,
)
from app.services.webhook_push import (
    AlertItem,
    DailyDigest,
    WebhookDeliveryResult,
    WebhookError,
    WebhookTarget,
)

BACKEND_DIR = Path(__file__).resolve().parents[1]
FEISHU_TEST_URL = "https://open.feishu.cn/open-apis/bot/v2/hook/pg-e2e-feishu-0001"
WECOM_TEST_URL = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=pg-e2e-wecom-0002"
POLICY_GOOD_DIMS: dict[str, Any] = {
    "fit": 92,
    "expected_value": 89,
    "completion_probability": 90,
    "effort_efficiency": 86,
    "time_to_delivery": 88,
    "competition": 20,
    "ambiguity": 12,
    "risk": 15,
    "reason": "High relevance policy grant and procurement fit.",
}


def _run_alembic(*args: str) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "DATABASE_URL": os.environ["TEST_DATABASE_URL"]}
    return subprocess.run(  # noqa: S603 - fixed local alembic invocation
        [sys.executable, "-m", "alembic", *args],
        cwd=BACKEND_DIR,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


@pytest.fixture
async def pg_engine() -> AsyncIterator[AsyncEngine]:
    database_url = os.environ["TEST_DATABASE_URL"]
    assert "_test" in database_url.rsplit("/", maxsplit=1)[-1]
    engine = create_async_engine(database_url, pool_size=12, max_overflow=12)
    async with engine.begin() as conn:
        await conn.execute(text("TRUNCATE users CASCADE"))
    yield engine
    async with engine.begin() as conn:
        await conn.execute(text("TRUNCATE users CASCADE"))
    await engine.dispose()


async def _create_pg_user(engine: AsyncEngine, label: str) -> UUID:
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        user = User(
            id=uuid4(),
            email=f"{label}-{uuid4().hex[:8]}@example.com",
            password_hash="x" * 60,
            display_name=label,
        )
        session.add(user)
        await session.commit()
        return user.id


class _ScriptedPolicyProvider:
    name = "scripted-pg"
    model = "scripted-policy-v1"

    def __init__(self, payload: dict[str, Any]) -> None:
        self._payload = payload
        self.calls = 0

    async def evaluate(
        self, request: OpportunityEvaluationRequest, *, repair_error: str | None = None
    ) -> ProviderResponse:
        del request, repair_error
        self.calls += 1
        return ProviderResponse(json.dumps(self._payload), ProviderUsage(12, 24, 36))


class _ScriptedAnalysisProvider:
    name = "scripted-pg-analysis"
    model = "scripted-analysis-v1"

    def __init__(self, delay_seconds: float = 0.02) -> None:
        self._delay = delay_seconds
        self.calls = 0

    async def analyze(
        self, request: AnalysisRequest, *, repair_error: str | None = None
    ) -> ProviderResponse:
        del request, repair_error
        self.calls += 1
        await asyncio.sleep(self._delay)
        payload = {
            "summary": "Policy radar summary",
            "category": "policy",
            "relevance": 90,
            "importance": 85,
            "novelty": 75,
            "impact": 80,
            "reason": "Quota test analysis",
        }
        return ProviderResponse(json.dumps(payload), ProviderUsage(10, 20, 30))


class _RecordingWebhookSender:
    def __init__(self, *, fail_prefix: str | None = None, delay_seconds: float = 0.0) -> None:
        self.alerts: list[tuple[WebhookTarget, AlertItem]] = []
        self.digests: list[tuple[WebhookTarget, DailyDigest]] = []
        self.attempts_by_prefix: list[str] = []
        self.fail_prefix = fail_prefix
        self.delay_seconds = delay_seconds

    async def send_alert(self, target: WebhookTarget, item: AlertItem) -> WebhookDeliveryResult:
        if self.delay_seconds > 0:
            await asyncio.sleep(self.delay_seconds)
        if self.fail_prefix and item.title.startswith(self.fail_prefix):
            self.attempts_by_prefix.append(item.title)
            raise WebhookError(
                "http_error", "503 upstream failure", retryable=True, status_code=503
            )
        self.alerts.append((target, item))
        return WebhookDeliveryResult(True, target.provider, 200, 256)

    async def send_daily_digest(
        self, target: WebhookTarget, digest: DailyDigest
    ) -> WebhookDeliveryResult:
        self.digests.append((target, digest))
        return WebhookDeliveryResult(True, target.provider, 200, 512)


def _build_untitled_multifont_policy_pdf() -> bytes:
    """Synthesize an untitled multi-font PDF crossing char 160 with TZ + budget range."""
    cmap_f1 = zlib.compress(b"beginbfchar\n<01> <0041>\nendbfchar\n")
    cmap_f2 = zlib.compress(b"beginbfchar\n<01> <0042>\nendbfchar\n")
    long_line = (
        "National AI and Clean Energy Joint Research Funding Call Solicitation "
        "Programme Reference NSFC-2026-AI-8844 Open to Accredited Universities "
        "and Research Institutes Deadline: 2026-12-31T17:00:00+08:00 "
        "Funding Amount: USD 2-5 million"
    )
    stream = zlib.compress(
        b"BT /F1 12 Tf <01> Tj /F2 12 Tf <01> Tj ( "
        + long_line.encode("ascii")
        + b") Tj 0 -16 Td (Issuing Agency: National Science Foundation) Tj ET"
    )
    return b"".join(
        [
            b"%PDF-1.4\n",
            b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
            b"2 0 obj\n<< /Type /Pages /Count 1 /Kids [3 0 R] >>\nendobj\n",
            b"3 0 obj\n<< /Type /Page /Parent 2 0 R "
            b"/Resources << /Font << /F1 4 0 R /F2 5 0 R >> >> /Contents 8 0 R >>\nendobj\n",
            b"4 0 obj\n<< /Type /Font /Subtype /Type0 /ToUnicode 6 0 R >>\nendobj\n",
            b"5 0 obj\n<< /Type /Font /Subtype /Type0 /ToUnicode 7 0 R >>\nendobj\n",
            f"6 0 obj\n<< /Filter /FlateDecode /Length {len(cmap_f1)} >>\nstream\n".encode("ascii")
            + cmap_f1
            + b"\nendstream\nendobj\n",
            f"7 0 obj\n<< /Filter /FlateDecode /Length {len(cmap_f2)} >>\nstream\n".encode("ascii")
            + cmap_f2
            + b"\nendstream\nendobj\n",
            f"8 0 obj\n<< /Filter /FlateDecode /Length {len(stream)} >>\nstream\n".encode("ascii")
            + stream
            + b"\nendstream\nendobj\n",
            b"trailer\n<< /Root 1 0 R >>\n%%EOF\n",
        ]
    )


async def _seed_pg_webhook_user_context(
    session: AsyncSession,
    *,
    label: str,
    webhook_url: str,
    min_score: int = 75,
) -> tuple[UUID, UUID, UUID, UUID, UUID]:
    now = datetime(2026, 11, 25, 8, 0, tzinfo=UTC)
    user = User(
        id=uuid4(),
        email=f"{label}-{uuid4().hex[:8]}@example.com",
        password_hash="x" * 60,
        display_name=label,
    )
    radar = Radar(
        id=uuid4(),
        user_id=user.id,
        name=f"Radar {label}",
        goal="Track policy grants and tenders",
        radar_type=RadarType.OPPORTUNITY,
        categories=["public_tender"],
        keywords=["tender"],
        status=ResourceStatus.ACTIVE,
        notification_threshold=min_score,
    )
    source = Source(
        id=uuid4(),
        user_id=user.id,
        name=f"Source {label}",
        source_type=SourceType.URL,
        url="https://www.ccgp.gov.cn/cggg/zygg/",
        normalized_url=f"https://www.ccgp.gov.cn/cggg/zygg/?u={user.id.hex[:8]}",
        poll_interval_minutes=60,
        status=ResourceStatus.ACTIVE,
    )
    run = CollectionRun(
        id=uuid4(),
        source_id=source.id,
        trigger_type=CollectionTriggerType.SCHEDULE,
        status=CollectionRunStatus.SUCCEEDED,
    )
    artifact = SourceArtifact(
        id=uuid4(),
        source_id=source.id,
        artifact_key=f"art-{user.id.hex[:8]}",
        canonical_url="https://www.ccgp.gov.cn/cggg/zygg/",
        first_seen_at=now,
        last_seen_at=now,
    )
    cfg = UserWebhookConfig(
        user_id=user.id,
        provider="feishu" if "feishu" in webhook_url else "wecom",
        webhook_url=webhook_url,
        language="bilingual",
        enabled=True,
        min_score=min_score,
        daily_digest_enabled=True,
    )
    session.add(user)
    await session.flush()
    session.add_all([radar, source, cfg])
    await session.flush()
    session.add_all([RadarSource(radar_id=radar.id, source_id=source.id), run, artifact])
    await session.flush()
    return user.id, radar.id, source.id, run.id, artifact.id


async def _seed_pg_scored_opportunity(
    session: AsyncSession,
    *,
    user_id: UUID,
    radar_id: UUID,
    source_id: UUID,
    run_id: UUID,
    artifact_id: UUID,
    version: int,
    title: str,
    created_at: datetime,
    create_notification: bool = True,
    notification_id: UUID | None = None,
) -> tuple[UUID, UUID | None]:
    digest = hashlib.sha256(f"{artifact_id}:{version}:{title}".encode()).hexdigest()
    snapshot = AcquisitionSnapshot(
        id=uuid4(),
        artifact_id=artifact_id,
        collection_run_id=run_id,
        version=version,
        fetched_at=created_at,
        title=title,
        content_type="text/html",
        normalized_content=f"Official procurement notice for {title}",
        content_hash=digest,
        metadata_hash=digest,
        structure_hash=digest,
        extractor_version="acq-v1",
        quality_score=Decimal("0.9500"),
    )
    opp = OpportunityItem(
        id=uuid4(),
        user_id=user_id,
        source_id=source_id,
        artifact_id=artifact_id,
        snapshot_id=snapshot.id,
        profile_version="policy-tender-grant-v1",
        title=title,
        platform="CCGP",
        description=f"Official solicitation {title}",
        budget_min=Decimal("100000"),
        budget_max=Decimal("500000"),
        currency="CNY",
        skills=[],
        deadline=created_at + timedelta(days=20),
        client_metadata={"issuing_agency": "MOF", "region": "cn", "notice_type": "tender"},
        source_url=f"https://www.ccgp.gov.cn/cggg/zygg/{version}.htm",
        status="active",
        created_at=created_at,
    )
    score = OpportunityScore(
        id=uuid4(),
        opportunity_id=opp.id,
        radar_id=radar_id,
        score_version=POLICY_SCORE_VERSION,
        evaluation_version=1,
        hard_filter_passed=True,
        disqualifiers=[],
        fit=90,
        expected_value=90,
        completion_probability=90,
        effort_efficiency=90,
        time_to_delivery=90,
        competition=20,
        ambiguity=15,
        risk=15,
        overall_score=Decimal("90.00"),
        recommendation="act_now",
        reason=f"High fit {title}",
        scored_at=created_at,
        created_at=created_at,
    )
    session.add(snapshot)
    await session.flush()
    session.add(opp)
    await session.flush()
    session.add(score)
    await session.flush()
    if not create_notification:
        return score.id, None
    notif = Notification(
        id=notification_id or uuid4(),
        user_id=user_id,
        opportunity_score_id=score.id,
        title=title,
        content=f"Notice {title}",
        priority=NotificationPriority.HIGH,
        reason=f"Matched {title}",
        url=opp.source_url,
        status=NotificationStatus.UNREAD,
        created_at=created_at,
    )
    session.add(notif)
    await session.flush()
    return score.id, notif.id


@pytest.mark.asyncio
async def test_pg_old_0010_upgrade_to_0011_preserves_data_and_fresh_install(
    pg_engine: AsyncEngine,
) -> None:
    t_last = datetime(2026, 11, 25, 9, 0, tzinfo=UTC)
    try:
        await pg_engine.dispose()
        down = _run_alembic("downgrade", "20261123_0010")
        assert down.returncode == 0, down.stderr
        async with pg_engine.begin() as conn:
            cols = set(
                (
                    await conn.scalars(
                        text(
                            "SELECT column_name FROM information_schema.columns "
                            "WHERE table_name = 'user_webhook_configs'"
                        )
                    )
                ).all()
            )
            for absent in (
                "last_digest_sent_at",
                "alert_window_started_at",
                "alert_backoff_until",
                "consecutive_alert_failures",
                "last_alert_cursor_at",
                "last_alert_cursor_id",
            ):
                assert absent not in cols
            delivery_tbl = await conn.scalar(
                text(
                    "SELECT count(*) FROM information_schema.tables "
                    "WHERE table_name = 'webhook_alert_deliveries'"
                )
            )
            assert int(delivery_tbl or 0) == 0

            uid = uuid4()
            await conn.execute(
                text(
                    "INSERT INTO users (id, email, password_hash, display_name, profile) "
                    "VALUES (:id, :email, :pw, 'Migrated', '{}'::jsonb)"
                ),
                {"id": uid, "email": f"mig-{uid.hex[:8]}@example.com", "pw": "x" * 60},
            )
            await conn.execute(
                text(
                    "INSERT INTO user_webhook_configs "
                    "(user_id, provider, webhook_url, language, enabled, min_score, "
                    "daily_digest_enabled, last_sent_at) "
                    "VALUES (:uid, 'feishu', :url, 'bilingual', true, 80, true, :last_sent_at)"
                ),
                {"uid": uid, "url": FEISHU_TEST_URL, "last_sent_at": t_last},
            )

        # Seed 0010 notifications: already-sent unread (<= T_last) & unsent (> T_last).
        factory = async_sessionmaker(pg_engine, expire_on_commit=False)
        async with factory() as session:
            radar = Radar(
                id=uuid4(),
                user_id=uid,
                name="Migrated Radar",
                goal="Track policy grants",
                radar_type=RadarType.OPPORTUNITY,
                categories=["public_tender"],
                keywords=["tender"],
                status=ResourceStatus.ACTIVE,
                notification_threshold=80,
            )
            source = Source(
                id=uuid4(),
                user_id=uid,
                name="Migrated Source",
                source_type=SourceType.URL,
                url="https://www.ccgp.gov.cn/cggg/zygg/",
                normalized_url=f"https://www.ccgp.gov.cn/cggg/zygg/?u={uid.hex[:8]}",
                poll_interval_minutes=60,
                status=ResourceStatus.ACTIVE,
            )
            run = CollectionRun(
                id=uuid4(),
                source_id=source.id,
                trigger_type=CollectionTriggerType.SCHEDULE,
                status=CollectionRunStatus.SUCCEEDED,
            )
            artifact = SourceArtifact(
                id=uuid4(),
                source_id=source.id,
                artifact_key=f"art-mig-{uid.hex[:8]}",
                canonical_url="https://www.ccgp.gov.cn/cggg/zygg/",
                first_seen_at=t_last - timedelta(hours=1),
                last_seen_at=t_last,
            )
            session.add_all([radar, source])
            await session.flush()
            session.add_all([RadarSource(radar_id=radar.id, source_id=source.id), run, artifact])
            await session.flush()
            await _seed_pg_scored_opportunity(
                session,
                user_id=uid,
                radar_id=radar.id,
                source_id=source.id,
                run_id=run.id,
                artifact_id=artifact.id,
                version=1,
                title="Already Sent Unread Before",
                created_at=t_last - timedelta(minutes=10),
            )
            await _seed_pg_scored_opportunity(
                session,
                user_id=uid,
                radar_id=radar.id,
                source_id=source.id,
                run_id=run.id,
                artifact_id=artifact.id,
                version=2,
                title="Already Sent Unread Boundary",
                created_at=t_last,
            )
            await _seed_pg_scored_opportunity(
                session,
                user_id=uid,
                radar_id=radar.id,
                source_id=source.id,
                run_id=run.id,
                artifact_id=artifact.id,
                version=3,
                title="Unsent Unread Pre-Upgrade",
                created_at=t_last + timedelta(minutes=5),
            )
            await session.commit()

        await pg_engine.dispose()
        up = _run_alembic("upgrade", "head")
        assert up.returncode == 0, up.stderr

        # Verify 0011 backfilled alert_window_started_at == last_sent_at and preserves config.
        async with factory() as session:
            view = await saas_webhooks.get_webhook_config(session, user_id=uid)
            assert view.configured is True
            assert view.provider == "feishu"
            assert view.min_score == 80
            row = await session.get(UserWebhookConfig, uid)
            assert row is not None
            assert row.consecutive_alert_failures == 0
            assert row.alert_window_started_at == t_last

            # Seed post-upgrade new notification (> T_last).
            await _seed_pg_scored_opportunity(
                session,
                user_id=uid,
                radar_id=radar.id,
                source_id=source.id,
                run_id=run.id,
                artifact_id=artifact.id,
                version=4,
                title="New Post-Upgrade Notice",
                created_at=t_last + timedelta(minutes=15),
            )
            await session.commit()

        # Cutover rule: delivers ONLY unsent unread (> T_last) + new post-upgrade (0 replays!).
        cutover_sender = _RecordingWebhookSender()
        delivered = await dispatch_recent_notification_alerts(
            factory,
            lookback_minutes=1440,
            batch_size=50,
            sender=cutover_sender,
            now=t_last + timedelta(minutes=20),
        )
        assert delivered == 2
        assert [item.title for _, item in cutover_sender.alerts] == [
            "Unsent Unread Pre-Upgrade",
            "New Post-Upgrade Notice",
        ]
        assert (
            await dispatch_recent_notification_alerts(
                factory,
                lookback_minutes=1440,
                batch_size=50,
                sender=cutover_sender,
                now=t_last + timedelta(minutes=25),
            )
            == 0
        )

        async with factory() as session:
            row_after = await session.get(UserWebhookConfig, uid)
            assert row_after is not None and row_after.alert_window_started_at == t_last

            async def ok_sender(target: WebhookTarget, item: AlertItem) -> WebhookDeliveryResult:
                del item
                return WebhookDeliveryResult(True, target.provider, 200, 128)

            test_res = await saas_webhooks.send_test_webhook(session, user_id=uid, sender=ok_sender)
            assert test_res.delivered is True

        # Non-empty webhook_alert_deliveries MUST refuse downgrade to 20261123_0010.
        await pg_engine.dispose()
        guarded = _run_alembic("downgrade", "20261123_0010")
        assert guarded.returncode != 0
        assert "refusing to drop webhook_alert_deliveries" in (guarded.stderr + guarded.stdout)

        # Emptying delivery rows allows clean 0011 -> 0010 -> head round-trip & alembic check.
        async with pg_engine.begin() as conn:
            await conn.execute(text("TRUNCATE users CASCADE"))
        await pg_engine.dispose()
        clean_down = _run_alembic("downgrade", "20261123_0010")
        assert clean_down.returncode == 0, clean_down.stderr
        clean_up = _run_alembic("upgrade", "head")
        assert clean_up.returncode == 0, clean_up.stderr
        current = _run_alembic("current")
        assert "20261125_0011" in current.stdout
        check = _run_alembic("check")
        assert check.returncode == 0, check.stderr
    finally:
        await pg_engine.dispose()
        _run_alembic("upgrade", "head")


@pytest.mark.asyncio
async def test_pg_presets_first_apply_idempotent_concurrent_and_legacy_reuse(
    pg_engine: AsyncEngine,
) -> None:
    factory = async_sessionmaker(pg_engine, expire_on_commit=False)

    # 1. Empty account first-apply all 5 presets + idempotent re-apply.
    user_a = await _create_pg_user(pg_engine, "preset-all")
    async with factory() as session:
        for preset in RADAR_PRESETS:
            await saas_presets.apply_radar_preset(
                session, user_id=user_a, preset_id=preset.preset_id, language="bilingual"
            )
    async with factory() as session:
        radars = list((await session.scalars(select(Radar).where(Radar.user_id == user_a))).all())
        sources = list(
            (await session.scalars(select(Source).where(Source.user_id == user_a))).all()
        )
        bindings = list(
            (
                await session.scalars(
                    select(RadarSource).where(RadarSource.radar_id.in_([r.id for r in radars]))
                )
            ).all()
        )
        states = list(
            (
                await session.scalars(
                    select(SourceAcquisitionState).where(
                        SourceAcquisitionState.source_id.in_([s.id for s in sources])
                    )
                )
            ).all()
        )
        assert len(radars) == 5
        assert len(sources) == 14
        assert len(bindings) == 19
        assert len(states) == 14
        assert all(s.config.get("opportunity_profile") == "policy-tender-grant-v1" for s in sources)
        url_sources = [s for s in sources if s.source_type == SourceType.URL]
        assert len(url_sources) == 10
        assert all(
            s.discovery_mode in {DiscoveryMode.SAME_PATH, DiscoveryMode.SAME_DOMAIN}
            and bool(s.acquisition_profile)
            for s in url_sources
        )
        for preset in RADAR_PRESETS:
            reapplied = await saas_presets.apply_radar_preset(
                session, user_id=user_a, preset_id=preset.preset_id, language="bilingual"
            )
            assert reapplied.sources_created == 0 and reapplied.sources_bound == 0

    # 2. Concurrent apply_radar_preset with tight max_radars=1 quota (0 false 429, 0 conflicts).
    user_b = await _create_pg_user(pg_engine, "preset-race")
    tight_settings = Settings().model_copy(
        update={"free_beta_max_radars": 1, "free_beta_max_sources": 10}
    )

    async def _apply_once() -> saas_presets.AppliedPresetResult:
        async with factory() as session:
            return await saas_presets.apply_radar_preset(
                session,
                user_id=user_b,
                preset_id="cn-public-procurement-tender",
                language="bilingual",
                settings=tight_settings,
            )

    race_results = await asyncio.gather(_apply_once(), _apply_once(), _apply_once())
    assert len({r.radar_id for r in race_results}) == 1
    async with factory() as session:
        b_radars = int(
            await session.scalar(
                select(func.count()).select_from(Radar).where(Radar.user_id == user_b)
            )
            or 0
        )
        assert b_radars == 1

    # 3. Legacy SINGLE_PAGE+{} URL upgrade vs user customization & explicit opt-out preservation.
    user_c = await _create_pg_user(pg_engine, "preset-reuse")
    p_gov = get_source_preset("cn-gov-policy-library")
    p_miit = get_source_preset("cn-miit-policy")
    p_gd = get_source_preset("cn-gd-provincial-policy")
    p_ccgp = get_source_preset("cn-ccgp-tenders")
    assert p_gov is not None and p_miit is not None and p_gd is not None and p_ccgp is not None
    custom_profile = AcquisitionProfileV1.model_validate(
        {"resource_budget": {"max_pages": 7}}
    ).storage_dict()
    async with factory() as session:
        s_legacy = Source(
            id=uuid4(),
            user_id=user_c,
            name="Legacy Gov",
            source_type=SourceType.URL,
            url=p_gov.url,
            normalized_url=normalize_source_url(p_gov.url)[1],
            poll_interval_minutes=60,
            status=ResourceStatus.ACTIVE,
            source_family=SourceFamily.POLICY,
            discovery_mode=DiscoveryMode.SINGLE_PAGE,
            acquisition_profile={},
            config={},
        )
        s_custom = Source(
            id=uuid4(),
            user_id=user_c,
            name="Custom MIIT",
            source_type=SourceType.URL,
            url=p_miit.url,
            normalized_url=normalize_source_url(p_miit.url)[1],
            poll_interval_minutes=60,
            status=ResourceStatus.ACTIVE,
            source_family=SourceFamily.POLICY,
            discovery_mode=DiscoveryMode.SAME_PATH,
            acquisition_profile=custom_profile,
            config={"custom_flag": True},
        )
        s_optout = Source(
            id=uuid4(),
            user_id=user_c,
            name="OptOut GD",
            source_type=SourceType.URL,
            url=p_gd.url,
            normalized_url=normalize_source_url(p_gd.url)[1],
            poll_interval_minutes=60,
            status=ResourceStatus.ACTIVE,
            source_family=SourceFamily.OPPORTUNITY,
            discovery_mode=DiscoveryMode.SINGLE_PAGE,
            acquisition_profile={},
            config={"policy_profile_enabled": False},
        )
        s_freelance = Source(
            id=uuid4(),
            user_id=user_c,
            name="Freelance CCGP",
            source_type=SourceType.URL,
            url=p_ccgp.url,
            normalized_url=normalize_source_url(p_ccgp.url)[1],
            poll_interval_minutes=60,
            status=ResourceStatus.ACTIVE,
            source_family=SourceFamily.OPPORTUNITY,
            discovery_mode=DiscoveryMode.SINGLE_PAGE,
            acquisition_profile={},
            config={"opportunity_profile": "freelance-v1"},
        )
        session.add_all([s_legacy, s_custom, s_optout, s_freelance])
        await session.flush()
        for src in (s_legacy, s_custom, s_optout, s_freelance):
            session.add(SourceAcquisitionState(source_id=src.id))
        await session.commit()

    async with factory() as session:
        applied_policy = await saas_presets.apply_radar_preset(
            session, user_id=user_c, preset_id="cn-central-provincial-policy", language="bilingual"
        )
        applied_tender = await saas_presets.apply_radar_preset(
            session, user_id=user_c, preset_id="cn-public-procurement-tender", language="bilingual"
        )
        radar_policy = await session.get(Radar, applied_policy.radar_id)
        radar_tender = await session.get(Radar, applied_tender.radar_id)
        refreshed_legacy = await session.get(Source, s_legacy.id)
        refreshed_custom = await session.get(Source, s_custom.id)
        refreshed_optout = await session.get(Source, s_optout.id)
        refreshed_freelance = await session.get(Source, s_freelance.id)
        assert radar_policy is not None and radar_tender is not None
        assert refreshed_legacy is not None and refreshed_custom is not None
        assert refreshed_optout is not None and refreshed_freelance is not None
        assert refreshed_legacy.discovery_mode == DiscoveryMode.SAME_PATH
        assert refreshed_legacy.acquisition_profile.get("content_profile") == "listing"
        assert refreshed_legacy.config.get("opportunity_profile") == "policy-tender-grant-v1"
        assert refreshed_custom.discovery_mode == DiscoveryMode.SAME_PATH
        assert refreshed_custom.acquisition_profile["resource_budget"]["max_pages"] == 7
        assert refreshed_custom.config.get("custom_flag") is True
        assert refreshed_optout.discovery_mode == DiscoveryMode.SINGLE_PAGE
        assert refreshed_optout.acquisition_profile == {}
        assert refreshed_optout.config == {"policy_profile_enabled": False}
        assert (
            select_evaluation_profile(
                OpportunityItem(profile_version="freelance-v1"), radar_policy, refreshed_optout
            )[0]
            == "freelance-v1"
        )
        assert refreshed_freelance.discovery_mode == DiscoveryMode.SINGLE_PAGE
        assert refreshed_freelance.acquisition_profile == {}
        assert refreshed_freelance.config == {"opportunity_profile": "freelance-v1"}
        assert (
            select_evaluation_profile(
                OpportunityItem(profile_version="freelance-v1"), radar_tender, refreshed_freelance
            )[0]
            == "freelance-v1"
        )


@pytest.mark.asyncio
async def test_pg_grants_and_academic_pdf_pipeline_tz_budget_and_window(
    pg_engine: AsyncEngine,
) -> None:
    now = datetime(2026, 11, 25, 10, 0, tzinfo=UTC)
    factory = async_sessionmaker(pg_engine, expire_on_commit=False)
    user_id = await _create_pg_user(pg_engine, "pipeline")

    async with factory() as session:
        opp_radar = Radar(
            id=uuid4(),
            user_id=user_id,
            name="US Grants Radar",
            goal="Track US federal grants",
            radar_type=RadarType.OPPORTUNITY,
            categories=["federal_grant"],
            keywords=["grant", "AI"],
            status=ResourceStatus.ACTIVE,
            notification_threshold=75,
        )
        acad_radar = Radar(
            id=uuid4(),
            user_id=user_id,
            name="Academic Research Grants Radar",
            goal="Track academic research grants",
            radar_type=RadarType.ACADEMIC,
            categories=["academic_grant"],
            keywords=["NSFC", "research", "AI"],
            status=ResourceStatus.ACTIVE,
            notification_threshold=75,
        )
        grants_src = Source(
            id=uuid4(),
            user_id=user_id,
            name="Grants.gov RSS",
            source_type=SourceType.RSS,
            url="https://www.grants.gov/rss/GG_NewOppByAgency.xml",
            normalized_url="https://www.grants.gov/rss/GG_NewOppByAgency.xml",
            source_family=SourceFamily.OPPORTUNITY,
            config={
                "opportunity_profile": "policy-tender-grant-v1",
                "policy_profile_enabled": True,
            },
            status=ResourceStatus.ACTIVE,
        )
        pdf_src = Source(
            id=uuid4(),
            user_id=user_id,
            name="NSFC PDF Calls",
            source_type=SourceType.URL,
            url="https://www.nsfc.gov.cn/publish/portal0/tab434/",
            normalized_url="https://www.nsfc.gov.cn/publish/portal0/tab434/",
            source_family=SourceFamily.ACADEMIC,
            discovery_mode=DiscoveryMode.SAME_PATH,
            acquisition_profile=AcquisitionProfileV1().storage_dict(),
            config={
                "opportunity_profile": "policy-tender-grant-v1",
                "policy_profile_enabled": True,
            },
            status=ResourceStatus.ACTIVE,
        )
        session.add_all([opp_radar, acad_radar, grants_src, pdf_src])
        await session.flush()
        session.add_all(
            [
                RadarSource(radar_id=opp_radar.id, source_id=grants_src.id),
                RadarSource(radar_id=acad_radar.id, source_id=pdf_src.id),
                SourceAcquisitionState(source_id=grants_src.id),
                SourceAcquisitionState(source_id=pdf_src.id),
            ]
        )
        await session.commit()

    # Ingest Grants.gov RSS (active near-term + active far-future + expired for window filter test).
    rss_xml = (
        b'<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel>'
        b"<title>Grants.gov</title>"
        b"<item><title>DOE Clean Energy AI Research Grant NOFO</title>"
        b"<link>https://www.grants.gov/search-results-detail/99001</link>"
        b"<description>Issuing Agency: U.S. Department of Energy. Funding: USD 1-3 million. "
        b"Deadline: 2026-12-20T17:00:00+08:00. Open to universities and SMEs.</description></item>"
        b"<item><title>NSF Multi-Year AI Infrastructure Grant NOFO</title>"
        b"<link>https://www.grants.gov/search-results-detail/99003</link>"
        b"<description>Issuing Agency: National Science Foundation. Funding: USD 2-4 million. "
        b"Deadline: 2027-06-15T17:00:00+08:00. Open to universities.</description></item>"
        b"<item><title>Expired Historical Grant Call</title>"
        b"<link>https://www.grants.gov/search-results-detail/99002</link>"
        b"<description>Issuing Agency: U.S. Department of Energy. Funding: USD 500,000. "
        b"Deadline: 2026-11-01T17:00:00+08:00.</description></item>"
        b"</channel></rss>"
    )
    rss_parsed = parse_feed(
        FetchResponse(
            final_url=grants_src.url,
            content_type="application/rss+xml",
            body=rss_xml,
        )
    )
    pdf_bytes = _build_untitled_multifont_policy_pdf()
    pdf_url = "https://www.nsfc.gov.cn/publish/portal0/tab434/call-2026.pdf"
    pdf_parsed = parse_pdf(
        FetchResponse(final_url=pdf_url, content_type="application/pdf", body=pdf_bytes),
        pdf_url,
    )
    pdf_cand = pdf_parsed.candidates[0]
    assert pdf_cand.title is not None
    assert pdf_cand.title.startswith("AB ")
    assert 40 <= len(pdf_cand.title) <= 160
    assert pdf_cand.raw_text[len(pdf_cand.title) : len(pdf_cand.title) + 1] in {"", " ", "\n"}

    async with factory() as session:
        for src, parsed, body in (
            (grants_src, rss_parsed, rss_xml),
            (pdf_src, pdf_parsed, pdf_bytes),
        ):
            run = CollectionRun(
                id=uuid4(),
                source_id=src.id,
                trigger_type=CollectionTriggerType.MANUAL,
                status=CollectionRunStatus.SUCCEEDED,
            )
            session.add(run)
            await session.flush()
            ev = await record_version_evidence(
                session,
                run=run,
                parsed=parsed,
                body=body,
                quality_score=Decimal("0.9000"),
                fetched_at=now,
            )
            await record_opportunity_items(session, source=src, evidence=ev, body=body)
        await session.commit()

    provider = _ScriptedPolicyProvider(POLICY_GOOD_DIMS)
    evaluated = await dispatch_pending_opportunities(factory, provider, Settings(), now=now)
    assert evaluated == 3

    async with factory() as session:
        scores = list((await session.scalars(select(OpportunityScore))).all())
        scored_ok = [sc for sc in scores if sc.hard_filter_passed]
        assert len(scored_ok) == 3
        assert {sc.radar_id for sc in scored_ok} == {opp_radar.id, acad_radar.id}
        assert all(sc.score_version == POLICY_SCORE_VERSION for sc in scored_ok)

        payloads = list((await session.scalars(select(OpportunityActionPayload))).all())
        assert len(payloads) == 3
        assert all(
            p.payload_version == POLICY_PAYLOAD_VERSION and p.payload.get("read_only") is True
            for p in payloads
        )
        notifs = list((await session.scalars(select(Notification))).all())
        assert len(notifs) == 3

        expired_item = await session.scalar(
            select(OpportunityItem).where(
                OpportunityItem.source_url == "https://www.grants.gov/search-results-detail/99002"
            )
        )
        assert expired_item is not None and expired_item.status == "expired"

        pdf_item = await session.scalar(
            select(OpportunityItem).where(OpportunityItem.source_id == pdf_src.id)
        )
        assert pdf_item is not None
        assert pdf_item.deadline == datetime(2026, 12, 31, 9, 0, tzinfo=UTC)
        assert pdf_item.budget_min == Decimal("2000000.00")
        assert pdf_item.budget_max == Decimal("5000000.00")
        assert pdf_item.currency == "USD"

        # Bilateral active deadline window [now, now + 60d] excludes expired AND far-future items.
        window_rows, window_total = await opportunity_queries.list_opportunities(
            session,
            user_id=user_id,
            page=1,
            page_size=20,
            radar_id=None,
            status="active",
            recommendation=None,
            min_score=None,
            currency=None,
            deadline_before=now + timedelta(days=60),
            deadline_after=now,
        )
        assert window_total == 2
        assert all(
            item.deadline is not None and now <= item.deadline <= now + timedelta(days=60)
            for item, _ in window_rows
        )
        # Tighter bilateral window [now + 30d, now + 60d] proves deadline_after excludes Dec 20!
        tight_rows, tight_total = await opportunity_queries.list_opportunities(
            session,
            user_id=user_id,
            page=1,
            page_size=20,
            radar_id=None,
            status="active",
            recommendation=None,
            min_score=None,
            currency=None,
            deadline_before=now + timedelta(days=60),
            deadline_after=now + timedelta(days=30),
        )
        assert tight_total == 1
        assert tight_rows[0][0].id == pdf_item.id


@pytest.mark.asyncio
async def test_pg_concurrent_quotas_radar_source_and_analysis(pg_engine: AsyncEngine) -> None:
    factory = async_sessionmaker(pg_engine, expire_on_commit=False)
    user_id = await _create_pg_user(pg_engine, "quotas")
    quota_settings = Settings().model_copy(
        update={
            "free_beta_max_radars": 2,
            "free_beta_max_sources": 2,
            "free_beta_daily_analyses": 2,
        }
    )

    async def _try_radar(idx: int) -> str:
        async with factory() as session:
            try:
                await resources.create_radar(
                    session,
                    user_id=user_id,
                    payload=RadarCreate(
                        name=f"Quota Radar {idx}",
                        goal="Monitor policy updates",
                        radar_type=RadarType.POLICY,
                        categories=["policy"],
                        keywords=["subsidy"],
                        notification_threshold=75,
                    ),
                    settings=quota_settings,
                )
            except AppError as exc:
                return f"{exc.status_code}:{exc.code}"
            return "ok"

    radar_outcomes = await asyncio.gather(*(_try_radar(i) for i in range(5)))
    assert radar_outcomes.count("ok") == 2
    assert radar_outcomes.count("429:quota_exceeded") == 3

    async def _try_source(idx: int) -> str:
        async with factory() as session:
            try:
                await resources.create_source(
                    session,
                    user_id=user_id,
                    payload=SourceCreate(
                        name=f"Quota Source {idx}",
                        source_type=SourceType.RSS,
                        url=f"https://www.grants.gov/rss/feed-{idx}.xml",
                        poll_interval_minutes=60,
                    ),
                    settings=quota_settings,
                )
            except AppError as exc:
                return f"{exc.status_code}:{exc.code}"
            return "ok"

    source_outcomes = await asyncio.gather(*(_try_source(i) for i in range(5)))
    assert source_outcomes.count("ok") == 2
    assert source_outcomes.count("429:quota_exceeded") == 3

    # Seed 4 pending analyses for the user and race run_analysis under daily_analyses=2.
    async with factory() as session:
        radar = await session.scalar(select(Radar).where(Radar.user_id == user_id).limit(1))
        source = await session.scalar(select(Source).where(Source.user_id == user_id).limit(1))
        assert radar is not None and source is not None
        session.add(RadarSource(radar_id=radar.id, source_id=source.id))
        run = CollectionRun(
            id=uuid4(),
            source_id=source.id,
            trigger_type=CollectionTriggerType.MANUAL,
            status=CollectionRunStatus.SUCCEEDED,
        )
        session.add(run)
        await session.flush()
        raw_ids: list[UUID] = []
        for idx in range(4):
            body = f"Policy update document number {idx} for daily quota concurrency check."
            raw = RawItem(
                id=uuid4(),
                source_id=source.id,
                collection_run_id=run.id,
                canonical_url=f"https://www.grants.gov/doc/{idx}",
                title=f"Doc {idx}",
                fetched_at=datetime.now(UTC),
                raw_text=body,
                content_hash=hashlib.sha256(body.encode()).hexdigest(),
                item_metadata={},
                status=RawItemStatus.FETCHED,
            )
            session.add(raw)
            raw_ids.append(raw.id)
        await session.commit()

    analysis_ids: list[UUID] = []
    for rid in raw_ids:
        cleaned = await clean_raw_item(factory, rid)
        analysis_ids.extend(cleaned.analysis_ids)
    assert len(analysis_ids) == 4

    analysis_provider = _ScriptedAnalysisProvider(delay_seconds=0.03)
    analysis_outcomes = await asyncio.gather(
        *(
            intelligence.run_analysis(factory, aid, analysis_provider, quota_settings)
            for aid in analysis_ids
        )
    )
    assert analysis_outcomes.count(True) == 2
    assert analysis_outcomes.count(False) == 2
    assert analysis_provider.calls == 2

    async with factory() as session:
        rows = list(
            (await session.scalars(select(Analysis).where(Analysis.id.in_(analysis_ids)))).all()
        )
        assert sum(1 for a in rows if a.status == AnalysisStatus.COMPLETED) == 2
        assert (
            sum(
                1
                for a in rows
                if a.status == AnalysisStatus.FAILED and a.error_code == "quota_exceeded"
            )
            == 2
        )
        usage_count = int(
            await session.scalar(select(func.count()).select_from(AIUsageRecord)) or 0
        )
        assert usage_count == 2


@pytest.mark.asyncio
async def test_pg_webhook_fair_scheduling_backoff_and_51_backlog(pg_engine: AsyncEngine) -> None:
    factory = async_sessionmaker(pg_engine, expire_on_commit=False)
    base = datetime(2026, 11, 25, 8, 0, tzinfo=UTC)
    t0 = datetime(2026, 11, 25, 10, 0, tzinfo=UTC)

    async with factory() as session:
        ua, ra, sa, run_a, art_a = await _seed_pg_webhook_user_context(
            session, label="fair-a", webhook_url=FEISHU_TEST_URL
        )
        ub, rb, sb, run_b, art_b = await _seed_pg_webhook_user_context(
            session, label="fair-b", webhook_url=WECOM_TEST_URL
        )
        for idx in range(1, 51):
            await _seed_pg_scored_opportunity(
                session,
                user_id=ua,
                radar_id=ra,
                source_id=sa,
                run_id=run_a,
                artifact_id=art_a,
                version=idx,
                title=f"UserA #{idx:02d}",
                created_at=base + timedelta(seconds=idx),
            )
        await _seed_pg_scored_opportunity(
            session,
            user_id=ub,
            radar_id=rb,
            source_id=sb,
            run_id=run_b,
            artifact_id=art_b,
            version=1,
            title="UserB #01",
            created_at=base + timedelta(seconds=51),
        )
        await session.commit()

    sender = _RecordingWebhookSender(fail_prefix="UserA")
    # Round 1: User A fails on #01 and enters 30s backoff; User B (#51) delivers IMMEDIATELY!
    r1 = await dispatch_recent_notification_alerts(factory, batch_size=50, sender=sender, now=t0)
    assert r1 == 1
    assert [item.title for _, item in sender.alerts] == ["UserB #01"]
    assert sender.attempts_by_prefix == ["UserA #01"]
    async with factory() as session:
        cfg_a1 = await session.get(UserWebhookConfig, ua)
        assert cfg_a1 is not None
        assert cfg_a1.consecutive_alert_failures == 1
        assert cfg_a1.alert_backoff_until == t0 + timedelta(seconds=30)

    # Interleaved daily digest + test push on User B never disturb User A's pending backlog.
    async with factory() as session:

        async def ok_test(target: WebhookTarget, item: AlertItem) -> WebhookDeliveryResult:
            del item
            return WebhookDeliveryResult(True, target.provider, 200, 128)

        test_out = await saas_webhooks.send_test_webhook(session, user_id=ub, sender=ok_test)
        assert test_out.delivered is True
    digest_res = await dispatch_daily_digests(factory, sender=sender, now=t0 + timedelta(seconds=5))
    assert digest_res == DigestDispatchSummary(users_checked=2, digests_sent=2)

    # Round 2 inside User A's 30s backoff: 0 wasted attempts on User A; new User B #02 delivers!
    async with factory() as session:
        await _seed_pg_scored_opportunity(
            session,
            user_id=ub,
            radar_id=rb,
            source_id=sb,
            run_id=run_b,
            artifact_id=art_b,
            version=2,
            title="UserB #02",
            created_at=t0 + timedelta(seconds=6),
        )
        await session.commit()
    r2 = await dispatch_recent_notification_alerts(
        factory, batch_size=50, sender=sender, now=t0 + timedelta(seconds=10)
    )
    assert r2 == 1
    assert len(sender.attempts_by_prefix) == 1

    # Round 2b right after 30s backoff: 2nd failure doubles exponential backoff to 60s!
    t_fail2 = t0 + timedelta(seconds=31)
    r2b = await dispatch_recent_notification_alerts(
        factory, batch_size=50, sender=sender, now=t_fail2
    )
    assert r2b == 0
    assert sender.attempts_by_prefix == ["UserA #01", "UserA #01"]
    async with factory() as session:
        cfg_a2 = await session.get(UserWebhookConfig, ua)
        assert cfg_a2 is not None
        assert cfg_a2.consecutive_alert_failures == 2
        assert cfg_a2.alert_backoff_until == t_fail2 + timedelta(seconds=60)

    # Inside the 60s exponential backoff (t_fail2 + 40s): still 0 wasted attempts on User A.
    r2c = await dispatch_recent_notification_alerts(
        factory, batch_size=50, sender=sender, now=t_fail2 + timedelta(seconds=40)
    )
    assert r2c == 0
    assert len(sender.attempts_by_prefix) == 2

    # User A recovers and 60s backoff elapses -> ALL 50 deliver cleanly (0 drops, 0 dupes).
    sender.fail_prefix = None
    t_recover = t_fail2 + timedelta(seconds=65)
    r3 = await dispatch_recent_notification_alerts(
        factory, lookback_minutes=15, batch_size=50, sender=sender, now=t_recover
    )
    assert r3 == 50
    r4 = await dispatch_recent_notification_alerts(
        factory, batch_size=50, sender=sender, now=t_recover + timedelta(minutes=1)
    )
    assert r4 == 0
    delivered_a = [item.title for _, item in sender.alerts if item.title.startswith("UserA")]
    assert delivered_a == [f"UserA #{i:02d}" for i in range(1, 51)]
    async with factory() as session:
        cfg_a = await session.get(UserWebhookConfig, ua)
        assert cfg_a is not None
        assert cfg_a.consecutive_alert_failures == 0
        assert cfg_a.alert_backoff_until is None
        assert cfg_a.last_error_code is None
        failed_rows = int(
            await session.scalar(
                select(func.count())
                .select_from(WebhookAlertDelivery)
                .where(WebhookAlertDelivery.status == DELIVERY_FAILED)
            )
            or 0
        )
        assert failed_rows == 0


@pytest.mark.asyncio
async def test_pg_webhook_out_of_order_two_connections_and_overlapping_dispatch(
    pg_engine: AsyncEngine,
) -> None:
    factory = async_sessionmaker(pg_engine, expire_on_commit=False)
    now = datetime(2026, 11, 25, 11, 0, tzinfo=UTC)
    t_older = now - timedelta(seconds=10)
    t_newer = now - timedelta(seconds=2)

    # Pre-commit parent rows (User, Radar, Source, OpportunityScores) so ONLY Notification commits
    # race across two independent PostgreSQL connections.
    async with factory() as session:
        uid, rid, sid, run_id, art_id = await _seed_pg_webhook_user_context(
            session, label="mvcc", webhook_url=FEISHU_TEST_URL
        )
        score_n1, _ = await _seed_pg_scored_opportunity(
            session,
            user_id=uid,
            radar_id=rid,
            source_id=sid,
            run_id=run_id,
            artifact_id=art_id,
            version=1,
            title="MVCC N1 Older",
            created_at=t_older,
            create_notification=False,
        )
        score_n2, _ = await _seed_pg_scored_opportunity(
            session,
            user_id=uid,
            radar_id=rid,
            source_id=sid,
            run_id=run_id,
            artifact_id=art_id,
            version=2,
            title="MVCC N2 Newer",
            created_at=t_newer,
            create_notification=False,
        )
        await session.commit()

    n1_id, n2_id = uuid4(), uuid4()
    insert_notif_sql = text(
        "INSERT INTO notifications "
        "(id, user_id, opportunity_score_id, title, content, priority, reason, url, status, "
        "created_at) "
        "VALUES (:id, :uid, :sid, :title, :content, 'high', :reason, :url, 'unread', :created_at)"
    )

    slow_sender = _RecordingWebhookSender(delay_seconds=0.04)
    async with pg_engine.connect() as conn1:
        tx1 = await conn1.begin()
        try:
            # Connection 1 inserts N1 (OLDER created_at) and stays UNCOMMITTED!
            await conn1.execute(
                insert_notif_sql,
                {
                    "id": n1_id,
                    "uid": uid,
                    "sid": score_n1,
                    "title": "MVCC N1 Older",
                    "content": "Older txn body",
                    "reason": "Older match",
                    "url": "https://www.ccgp.gov.cn/cggg/zygg/1.htm",
                    "created_at": t_older,
                },
            )

            # Connection 2 inserts N2 (NEWER created_at) and COMMITS FIRST!
            async with pg_engine.connect() as conn2:
                async with conn2.begin():
                    await conn2.execute(
                        insert_notif_sql,
                        {
                            "id": n2_id,
                            "uid": uid,
                            "sid": score_n2,
                            "title": "MVCC N2 Newer",
                            "content": "Newer txn body",
                            "reason": "Newer match",
                            "url": "https://www.ccgp.gov.cn/cggg/zygg/2.htm",
                            "created_at": t_newer,
                        },
                    )

            # Overlapping concurrent dispatchers see N2 and deliver N2 EXACTLY ONCE!
            pass1_counts = await asyncio.gather(
                dispatch_recent_notification_alerts(
                    factory, lookback_minutes=15, sender=slow_sender, now=now
                ),
                dispatch_recent_notification_alerts(
                    factory, lookback_minutes=15, sender=slow_sender, now=now
                ),
                dispatch_recent_notification_alerts(
                    factory, lookback_minutes=15, sender=slow_sender, now=now
                ),
            )
            assert sum(pass1_counts) == 1
            assert [item.title for _, item in slow_sender.alerts] == ["MVCC N2 Newer"]

            # Connection 1 NOW commits N1 (with older created_at < N2.created_at)!
            await tx1.commit()
        except Exception:
            await tx1.rollback()
            raise

    # Overlapping concurrent dispatchers (even 30 min later!) deliver N1 EXACTLY ONCE!
    t_later = now + timedelta(minutes=30)
    pass2_counts = await asyncio.gather(
        dispatch_recent_notification_alerts(
            factory, lookback_minutes=15, sender=slow_sender, now=t_later
        ),
        dispatch_recent_notification_alerts(
            factory, lookback_minutes=15, sender=slow_sender, now=t_later
        ),
        dispatch_recent_notification_alerts(
            factory, lookback_minutes=15, sender=slow_sender, now=t_later
        ),
    )
    assert sum(pass2_counts) == 1
    assert [item.title for _, item in slow_sender.alerts] == ["MVCC N2 Newer", "MVCC N1 Older"]

    async with factory() as session:
        rows = list((await session.scalars(select(WebhookAlertDelivery))).all())
        assert {r.notification_id for r in rows} == {n1_id, n2_id}
        assert all(r.status == DELIVERY_DELIVERED and r.attempts == 1 for r in rows)


@pytest.mark.asyncio
async def test_pg_webhook_slow_batch_fencing_and_mid_batch_config_changes(
    pg_engine: AsyncEngine,
) -> None:
    factory = async_sessionmaker(pg_engine, expire_on_commit=False)
    t0 = datetime(2026, 11, 26, 10, 0, tzinfo=UTC)
    base = t0 - timedelta(minutes=30)

    # Part A: Slow 39-item batch (8s/item -> #39 claimed at +304s) overlapped by 2nd dispatcher
    # with stale_claim_seconds=300 produces EXACTLY 39 sends (0 duplicates).
    slow_ids: list[UUID] = []
    async with factory() as session:
        u_slow, r_slow, s_slow, run_slow, art_slow = await _seed_pg_webhook_user_context(
            session, label="pg-slow", webhook_url=FEISHU_TEST_URL
        )
        for idx in range(1, 40):
            _, nid = await _seed_pg_scored_opportunity(
                session,
                user_id=u_slow,
                radar_id=r_slow,
                source_id=s_slow,
                run_id=run_slow,
                artifact_id=art_slow,
                version=idx,
                title=f"PG Slow #{idx:02d}",
                created_at=base + timedelta(seconds=idx),
            )
            assert nid is not None
            slow_ids.append(nid)
        await session.commit()

    current = [t0]
    overlap_counts: list[int] = []

    def clock() -> datetime:
        return current[0]

    class _SlowPgSender(_RecordingWebhookSender):
        async def send_alert(self, target: WebhookTarget, item: AlertItem) -> WebhookDeliveryResult:
            if item.title == "PG Slow #39" and not overlap_counts:
                overlap_counts.append(
                    await dispatch_recent_notification_alerts(
                        factory,
                        batch_size=50,
                        sender=self,
                        clock=clock,
                        stale_claim_seconds=300,
                    )
                )
            current[0] += timedelta(seconds=8)
            return await super().send_alert(target, item)

    slow_sender = _SlowPgSender()
    delivered_slow = await dispatch_recent_notification_alerts(
        factory, batch_size=50, sender=slow_sender, clock=clock, stale_claim_seconds=300
    )
    assert delivered_slow == 39
    assert overlap_counts == [0]
    slow_titles = [item.title for _, item in slow_sender.alerts]
    assert slow_titles == [f"PG Slow #{i:02d}" for i in range(1, 40)]
    async with factory() as session:
        d39 = await session.get(WebhookAlertDelivery, slow_ids[38])
        assert d39 is not None
        assert d39.claimed_at == t0 + timedelta(seconds=38 * 8)
        assert d39.delivered_at == t0 + timedelta(seconds=39 * 8)
        assert d39.attempts == 1

    # Part B: Stale worker writeback rejection after newer reclaim & delivery.
    t1 = t0 + timedelta(hours=1)
    async with factory() as session:
        _, stale_nid = await _seed_pg_scored_opportunity(
            session,
            user_id=u_slow,
            radar_id=r_slow,
            source_id=s_slow,
            run_id=run_slow,
            artifact_id=art_slow,
            version=40,
            title="PG Stale Fence",
            created_at=t1 - timedelta(minutes=1),
        )
        assert stale_nid is not None
        await session.commit()

    claim1 = await claim_alert_delivery(
        factory, notification_id=stale_nid, user_id=u_slow, now_utc=t1, stale_claim_seconds=300
    )
    assert claim1 is not None and claim1.attempts == 1
    claim2 = await claim_alert_delivery(
        factory,
        notification_id=stale_nid,
        user_id=u_slow,
        now_utc=t1 + timedelta(seconds=305),
        stale_claim_seconds=300,
    )
    assert claim2 is not None and claim2.attempts == 2
    assert await mark_delivery_succeeded(factory, claim=claim2, now_utc=t1 + timedelta(seconds=306))
    assert (
        await mark_delivery_failed(
            factory,
            claim=claim1,
            error_code="stale_err",
            now_utc=t1 + timedelta(seconds=310),
        )
        is None
    )
    assert (
        await mark_delivery_succeeded(factory, claim=claim1, now_utc=t1 + timedelta(seconds=311))
        is False
    )
    assert (
        await mark_delivery_skipped(factory, claim=claim1, now_utc=t1 + timedelta(seconds=312))
        is False
    )
    async with factory() as session:
        d_stale = await session.get(WebhookAlertDelivery, stale_nid)
        cfg_slow = await session.get(UserWebhookConfig, u_slow)
        assert d_stale is not None and cfg_slow is not None
        assert d_stale.status == DELIVERY_DELIVERED and d_stale.attempts == 2
        assert d_stale.delivered_at == t1 + timedelta(seconds=306)
        assert cfg_slow.last_sent_at == t1 + timedelta(seconds=306)
        assert cfg_slow.consecutive_alert_failures == 0
        assert cfg_slow.alert_backoff_until is None
        assert cfg_slow.last_error_code is None

    # Part C: Mid-batch disable, delete, and URL rotation (both success & failure on old URL).
    t2 = t1 + timedelta(hours=1)
    async with factory() as session:
        u_dis, r_dis, s_dis, run_dis, art_dis = await _seed_pg_webhook_user_context(
            session, label="pg-dis", webhook_url=FEISHU_TEST_URL
        )
        u_del, r_del, s_del, run_del, art_del = await _seed_pg_webhook_user_context(
            session, label="pg-del", webhook_url=FEISHU_TEST_URL
        )
        u_ro, r_ro, s_ro, run_ro, art_ro = await _seed_pg_webhook_user_context(
            session, label="pg-rotok", webhook_url=FEISHU_TEST_URL
        )
        u_rf, r_rf, s_rf, run_rf, art_rf = await _seed_pg_webhook_user_context(
            session, label="pg-rotfail", webhook_url=FEISHU_TEST_URL
        )
        _, n_dis2 = await _seed_pg_scored_opportunity(
            session,
            user_id=u_dis,
            radar_id=r_dis,
            source_id=s_dis,
            run_id=run_dis,
            artifact_id=art_dis,
            version=2,
            title="PG DIS #2",
            created_at=t2 - timedelta(seconds=8),
        )
        await _seed_pg_scored_opportunity(
            session,
            user_id=u_dis,
            radar_id=r_dis,
            source_id=s_dis,
            run_id=run_dis,
            artifact_id=art_dis,
            version=1,
            title="PG DIS #1",
            created_at=t2 - timedelta(seconds=9),
        )
        _, n_del2 = await _seed_pg_scored_opportunity(
            session,
            user_id=u_del,
            radar_id=r_del,
            source_id=s_del,
            run_id=run_del,
            artifact_id=art_del,
            version=2,
            title="PG DEL #2",
            created_at=t2 - timedelta(seconds=6),
        )
        await _seed_pg_scored_opportunity(
            session,
            user_id=u_del,
            radar_id=r_del,
            source_id=s_del,
            run_id=run_del,
            artifact_id=art_del,
            version=1,
            title="PG DEL #1",
            created_at=t2 - timedelta(seconds=7),
        )
        await _seed_pg_scored_opportunity(
            session,
            user_id=u_ro,
            radar_id=r_ro,
            source_id=s_ro,
            run_id=run_ro,
            artifact_id=art_ro,
            version=1,
            title="PG ROTOK #1",
            created_at=t2 - timedelta(seconds=5),
        )
        await _seed_pg_scored_opportunity(
            session,
            user_id=u_ro,
            radar_id=r_ro,
            source_id=s_ro,
            run_id=run_ro,
            artifact_id=art_ro,
            version=2,
            title="PG ROTOK #2",
            created_at=t2 - timedelta(seconds=4),
        )
        _, n_rf1 = await _seed_pg_scored_opportunity(
            session,
            user_id=u_rf,
            radar_id=r_rf,
            source_id=s_rf,
            run_id=run_rf,
            artifact_id=art_rf,
            version=1,
            title="PG ROTFAIL #1",
            created_at=t2 - timedelta(seconds=3),
        )
        await _seed_pg_scored_opportunity(
            session,
            user_id=u_rf,
            radar_id=r_rf,
            source_id=s_rf,
            run_id=run_rf,
            artifact_id=art_rf,
            version=2,
            title="PG ROTFAIL #2",
            created_at=t2 - timedelta(seconds=2),
        )
        assert n_dis2 is not None and n_del2 is not None and n_rf1 is not None
        await session.commit()

    class _MutatingPgSender(_RecordingWebhookSender):
        async def send_alert(self, target: WebhookTarget, item: AlertItem) -> WebhookDeliveryResult:
            if item.title == "PG DIS #1":
                async with factory() as s:
                    cfg = await s.get(UserWebhookConfig, u_dis)
                    assert cfg is not None
                    cfg.enabled = False
                    cfg.last_error_code = "user_disabled"
                    await s.commit()
            elif item.title == "PG DEL #1":
                async with factory() as s:
                    cfg = await s.get(UserWebhookConfig, u_del)
                    assert cfg is not None
                    await s.delete(cfg)
                    await s.commit()
            elif item.title == "PG ROTOK #1":
                async with factory() as s:
                    cfg = await s.get(UserWebhookConfig, u_ro)
                    assert cfg is not None
                    cfg.provider = "wecom"
                    cfg.webhook_url = WECOM_TEST_URL
                    cfg.last_sent_at = None
                    cfg.last_error_code = "fresh_rotated"
                    await s.commit()
            elif item.title == "PG ROTOK #2":
                async with factory() as s:
                    cfg = await s.get(UserWebhookConfig, u_ro)
                    assert cfg is not None
                    assert cfg.last_sent_at is None
                    assert cfg.last_error_code == "fresh_rotated"
            elif item.title == "PG ROTFAIL #1" and target.url == FEISHU_TEST_URL:
                async with factory() as s:
                    cfg = await s.get(UserWebhookConfig, u_rf)
                    assert cfg is not None
                    cfg.provider = "wecom"
                    cfg.webhook_url = WECOM_TEST_URL
                    cfg.consecutive_alert_failures = 0
                    cfg.alert_backoff_until = None
                    cfg.last_error_code = None
                    await s.commit()
                raise WebhookError("http_error", "old url 502", retryable=True, status_code=502)
            return await super().send_alert(target, item)

    mut_sender = _MutatingPgSender()
    delivered_mut = await dispatch_recent_notification_alerts(
        factory, batch_size=50, sender=mut_sender, now=t2
    )
    assert delivered_mut == 5
    pairs = [(t.url, i.title) for t, i in mut_sender.alerts]
    assert (FEISHU_TEST_URL, "PG DIS #1") in pairs
    assert all(title != "PG DIS #2" for _, title in pairs)
    assert (FEISHU_TEST_URL, "PG DEL #1") in pairs
    assert all(title != "PG DEL #2" for _, title in pairs)
    assert (FEISHU_TEST_URL, "PG ROTOK #1") in pairs
    assert (WECOM_TEST_URL, "PG ROTOK #2") in pairs
    assert (WECOM_TEST_URL, "PG ROTFAIL #2") in pairs

    async with factory() as session:
        c_dis = await session.get(UserWebhookConfig, u_dis)
        c_del = await session.get(UserWebhookConfig, u_del)
        c_rf = await session.get(UserWebhookConfig, u_rf)
        d_rf1 = await session.get(WebhookAlertDelivery, n_rf1)
        assert c_dis is not None and c_dis.enabled is False
        assert c_dis.last_error_code == "user_disabled" and c_dis.last_sent_at is None
        assert await session.get(WebhookAlertDelivery, n_dis2) is None
        assert c_del is None
        assert await session.get(WebhookAlertDelivery, n_del2) is None
        assert c_rf is not None and c_rf.webhook_url == WECOM_TEST_URL
        assert c_rf.consecutive_alert_failures == 0 and c_rf.alert_backoff_until is None
        assert c_rf.last_error_code is None
        assert d_rf1 is not None and d_rf1.status == DELIVERY_FAILED
        assert d_rf1.next_attempt_at == t2

    # Next pass immediately retries PG ROTFAIL #1 on rotated WECOM_TEST_URL.
    retried = await dispatch_recent_notification_alerts(
        factory, batch_size=50, sender=mut_sender, now=t2
    )
    assert retried == 1
    assert (WECOM_TEST_URL, "PG ROTFAIL #1") in [(t.url, i.title) for t, i in mut_sender.alerts]
