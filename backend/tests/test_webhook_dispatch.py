from __future__ import annotations

import asyncio
import json
import sqlite3
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import structlog.testing
from celery.schedules import crontab
from sqlalchemy import (
    CheckConstraint,
    Column,
    ForeignKey,
    MetaData,
    Table,
    create_engine,
    event,
    select,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session, sessionmaker

from app.models.entities import (
    Analysis,
    AnalysisStatus,
    CollectionRun,
    CollectionRunStatus,
    CollectionTriggerType,
    Document,
    DocumentStatus,
    Notification,
    NotificationPriority,
    NotificationStatus,
    Radar,
    RadarType,
    RawItem,
    Recommendation,
    ResourceStatus,
    Source,
    SourceType,
    User,
)
from app.models.evidence import AcquisitionSnapshot, SourceArtifact
from app.models.opportunity import OpportunityItem, OpportunityScore
from app.models.saas import UserWebhookConfig, WebhookAlertDelivery
from app.services.webhook_delivery_store import (
    DELIVERY_CLAIMED,
    DELIVERY_DELIVERED,
    DELIVERY_FAILED,
    DELIVERY_SKIPPED,
    compute_backoff_seconds,
)
from app.services.webhook_dispatch import (
    AlertCandidate,
    DigestDispatchSummary,
    WebhookStatusPatch,
    alert_item_from_candidate,
    build_daily_digest,
    dispatch_alert_for_notification,
    dispatch_daily_digests,
    dispatch_digest_for_user,
    dispatch_recent_notification_alerts,
    dispatch_webhook_alert_by_notification_id,
    extract_candidate_from_analysis,
    extract_candidate_from_opportunity,
    extract_change_indicator,
    normalize_language,
    sanitize_error_code,
    sort_digest_candidates,
    target_from_config,
)
from app.services.webhook_push import (
    AlertItem,
    DailyDigest,
    WebhookDeliveryResult,
    WebhookError,
    WebhookProvider,
    WebhookPushService,
    WebhookTarget,
)
from app.tasks import notifications as notification_tasks
from app.tasks.celery_app import celery_app

FEISHU_HOOK_ID = "feishu-dispatch-hook-778899"
WECOM_HOOK_KEY = "wecom-dispatch-key-445566"
FEISHU_URL = f"https://open.feishu.cn/open-apis/bot/v2/hook/{FEISHU_HOOK_ID}"
WECOM_URL = f"https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key={WECOM_HOOK_KEY}"


@dataclass
class FakeWebhookConfig:
    user_id: UUID
    provider: str = "feishu"
    webhook_url: str = FEISHU_URL
    language: str = "bilingual"
    enabled: bool = True
    min_score: int = 75
    daily_digest_enabled: bool = True
    last_sent_at: datetime | None = None
    last_error_code: str | None = None
    last_digest_sent_at: datetime | None = None
    alert_window_started_at: datetime | None = None
    alert_backoff_until: datetime | None = None
    consecutive_alert_failures: int = 0


class RecordingSender:
    def __init__(
        self,
        *,
        alert_exc: Exception | None = None,
        digest_exc: Exception | None = None,
    ) -> None:
        self.alerts: list[tuple[WebhookTarget, AlertItem]] = []
        self.digests: list[tuple[WebhookTarget, DailyDigest]] = []
        self.alert_exc = alert_exc
        self.digest_exc = digest_exc

    async def send_alert(self, target: WebhookTarget, item: AlertItem) -> WebhookDeliveryResult:
        self.alerts.append((target, item))
        if self.alert_exc is not None:
            raise self.alert_exc
        return WebhookDeliveryResult(True, target.provider, 200, 256)

    async def send_daily_digest(
        self, target: WebhookTarget, digest: DailyDigest
    ) -> WebhookDeliveryResult:
        self.digests.append((target, digest))
        if self.digest_exc is not None:
            raise self.digest_exc
        return WebhookDeliveryResult(True, target.provider, 200, 512)


class _FakeResult:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def all(self) -> list[Any]:
        return list(self._rows)

    def scalar_one_or_none(self) -> Any:
        if not self._rows:
            return None
        first = self._rows[0]
        return first[0] if isinstance(first, tuple) else first


class FakeAsyncSession:
    def __init__(
        self,
        *,
        objects: dict[tuple[type[Any], UUID], Any] | None = None,
        execute_results: list[list[Any]] | None = None,
        scalar_results: list[list[Any]] | None = None,
        raise_on_execute: Exception | None = None,
        events: list[str] | None = None,
    ) -> None:
        self._objects = objects or {}
        self._execute_results = list(execute_results or [])
        self._scalar_results = list(scalar_results or [])
        self._raise_on_execute = raise_on_execute
        self.executed: list[Any] = []
        self.committed = False
        self._events = events

    async def __aenter__(self) -> FakeAsyncSession:
        if self._events is not None:
            self._events.append("session_enter")
        return self

    async def __aexit__(self, *_args: object) -> None:
        if self._events is not None:
            self._events.append("session_exit")

    async def get(self, model: type[Any], key: UUID) -> Any:
        return self._objects.get((model, key))

    async def execute(self, statement: Any) -> _FakeResult:
        self.executed.append(statement)
        if self._raise_on_execute is not None:
            raise self._raise_on_execute
        rows = self._execute_results.pop(0) if self._execute_results else []
        return _FakeResult(rows)

    async def scalars(self, statement: Any) -> _FakeResult:
        self.executed.append(statement)
        if self._raise_on_execute is not None:
            raise self._raise_on_execute
        rows = self._scalar_results.pop(0) if self._scalar_results else []
        return _FakeResult(rows)

    async def commit(self) -> None:
        self.committed = True
        if self._events is not None:
            self._events.append("session_commit")


class FakeSessionFactory:
    def __init__(self, sessions: list[FakeAsyncSession]) -> None:
        self._sessions = list(sessions)
        self.opened: list[FakeAsyncSession] = []

    def __call__(self) -> FakeAsyncSession:
        session = self._sessions.pop(0)
        self.opened.append(session)
        return session


def _candidate(
    *,
    user_id: UUID | None = None,
    score: Decimal = Decimal("88.50"),
    deadline: datetime | None = datetime(2026, 12, 10, 12, 0, tzinfo=UTC),
    created_at: datetime | None = datetime(2026, 11, 23, 8, 0, tzinfo=UTC),
    change_indicator: str | None = "amended",
    radar_name: str = "中国政府采购雷达",
    title: str = "2026年智慧政务公开招标公告",
) -> AlertCandidate:
    item = AlertItem(
        title=title,
        source_url="https://www.ccgp.gov.cn/cggg/zygg/2026-001.htm",
        score=score,
        recommendation="act_now" if score >= Decimal("85") else "review",
        agency_or_source="财政部政府采购中心",
        category="public_tender",
        region="cn",
        deadline=deadline,
        budget_min=Decimal("1000000"),
        budget_max=Decimal("3000000"),
        currency="CNY",
        change_indicator=change_indicator,
        summary="核心业务高度匹配且预算充足。",
    )
    return AlertCandidate(
        notification_id=uuid4(),
        user_id=user_id or uuid4(),
        item=item,
        radar_name=radar_name,
        created_at=created_at,
    )


def _opportunity_join_row(
    user_id: UUID, *, score_value: Decimal | None = Decimal("90.00")
) -> tuple[Notification, OpportunityScore, OpportunityItem, str]:
    now = datetime(2026, 11, 23, 9, 0, tzinfo=UTC)
    score_id = uuid4()
    notif = Notification(
        id=uuid4(),
        user_id=user_id,
        opportunity_score_id=score_id,
        title="联邦科研资助更正公告",
        content="summary body",
        priority=NotificationPriority.HIGH,
        reason="高匹配科研基金并已延期",
        url="https://www.grants.gov/search-results-detail/12345",
        status=NotificationStatus.UNREAD,
        created_at=now,
    )
    opp_item = OpportunityItem(
        id=uuid4(),
        user_id=user_id,
        source_id=uuid4(),
        artifact_id=uuid4(),
        snapshot_id=uuid4(),
        profile_version="policy-tender-grant-v1",
        title="NSF AI Research Grant Amendment",
        platform="Grants.gov",
        description="Official solicitation",
        budget_min=Decimal("250000"),
        budget_max=Decimal("500000"),
        currency="USD",
        skills=[],
        deadline=datetime(2026, 12, 20, 17, 0, tzinfo=UTC),
        client_metadata={
            "issuing_agency": "National Science Foundation",
            "region": "US",
            "notice_type": "grant",
            "amendment_detected": True,
        },
        source_url="https://www.grants.gov/search-results-detail/12345",
        status="active",
    )
    opp_score = OpportunityScore(
        id=score_id,
        opportunity_id=opp_item.id,
        radar_id=uuid4(),
        score_version="policy-tender-grant-score-v1",
        evaluation_version=1,
        hard_filter_passed=True,
        disqualifiers=[],
        overall_score=score_value,
        recommendation="act_now",
        reason="Strong grant fit",
        scored_at=now,
        created_at=now,
    )
    return notif, opp_score, opp_item, "US Federal Grants Radar"


def _analysis_join_row(
    user_id: UUID, *, score_value: Decimal | None = Decimal("82.00")
) -> tuple[Notification, Analysis, Document, str, str]:
    now = datetime(2026, 11, 23, 9, 30, tzinfo=UTC)
    analysis_id = uuid4()
    notif = Notification(
        id=uuid4(),
        user_id=user_id,
        analysis_id=analysis_id,
        title="工信部专精特新专项政策",
        content="policy content",
        priority=NotificationPriority.NORMAL,
        reason="符合重点补贴条件",
        url="https://www.miit.gov.cn/zwgk/zcwj/2026-01.html",
        status=NotificationStatus.UNREAD,
        created_at=now,
    )
    doc = Document(
        id=uuid4(),
        raw_item_id=uuid4(),
        canonical_url="https://www.miit.gov.cn/zwgk/zcwj/2026-01.html",
        title="工信部2026年专精特新专项补贴通知",
        content="body",
        word_count=100,
        content_hash="a" * 64,
        status=DocumentStatus.READY,
    )
    analysis = Analysis(
        id=analysis_id,
        document_id=doc.id,
        radar_id=uuid4(),
        pipeline_version="alpha-v1",
        prompt_version="intelligence-v1",
        summary="支持制造业智能化升级专项资金申报。",
        category="subsidy",
        radar_score=score_value,
        recommendation=Recommendation.READ,
        reason="政策补贴相关性高",
        status=AnalysisStatus.COMPLETED,
    )
    return notif, analysis, doc, "中国产业政策雷达", "工信部官网"


def test_pure_helpers_change_detection_and_digest_sorting() -> None:
    assert sanitize_error_code("SSRF_BLOCKED! https://secret/x")[:12] == "ssrf_blocked"
    assert len(sanitize_error_code("x" * 120)) == 80
    assert sanitize_error_code("   ") == "webhook_dispatch_error"

    assert normalize_language("ZH") == "zh"
    assert normalize_language("en") == "en"
    assert normalize_language("other") == "bilingual"

    cfg = FakeWebhookConfig(user_id=uuid4(), provider="dingtalk", webhook_url=WECOM_URL)
    target = target_from_config(cfg)
    assert target.provider == WebhookProvider.DINGTALK
    assert target.language == "bilingual"

    with pytest.raises(WebhookError) as bad_prov:
        target_from_config(FakeWebhookConfig(user_id=uuid4(), provider="telegram"))
    assert bad_prov.value.code == "invalid_provider"

    with pytest.raises(WebhookError) as empty_url:
        target_from_config(FakeWebhookConfig(user_id=uuid4(), webhook_url="   "))
    assert empty_url.value.code == "invalid_webhook_url"

    assert extract_change_indicator({"change_indicator": "custom_flag"}) == "custom_flag"
    assert extract_change_indicator({"deadline_extended": True}) == "deadline_extended"
    assert extract_change_indicator({"amendment_detected": True}) == "amended"
    assert extract_change_indicator({"material_change": True}) == "material_change"
    assert extract_change_indicator(None, title="项目废标公告") == "closed"
    assert extract_change_indicator(None, title="截止时间顺延通知") == "deadline_extended"
    assert extract_change_indicator(None, reason="Contract corrigendum") == "amended"
    assert extract_change_indicator(None, title="常规采购公告") is None

    # Sorting: score DESC, then soonest deadline ASC (None last), then newest created_at DESC.
    uid = uuid4()
    c_high_late = _candidate(
        user_id=uid, score=Decimal("95"), deadline=datetime(2026, 12, 30, tzinfo=UTC)
    )
    c_high_soon = _candidate(
        user_id=uid, score=Decimal("95"), deadline=datetime(2026, 12, 5, tzinfo=UTC)
    )
    c_high_none = _candidate(user_id=uid, score=Decimal("95"), deadline=None)
    c_mid = _candidate(user_id=uid, score=Decimal("80"), change_indicator="new")
    ordered = sort_digest_candidates([c_mid, c_high_none, c_high_late, c_high_soon])
    assert [c.notification_id for c in ordered] == [
        c_high_soon.notification_id,
        c_high_late.notification_id,
        c_high_none.notification_id,
        c_mid.notification_id,
    ]
    assert alert_item_from_candidate(c_mid) is c_mid.item

    digest = build_daily_digest(
        [c_mid, c_high_soon, c_high_late], digest_date=date(2026, 11, 23), max_items=2
    )
    assert digest.radar_name == "中国政府采购雷达"
    assert len(digest.items) == 2
    assert digest.total_evaluated == 3
    assert digest.high_priority_count == 2
    assert digest.changed_count == 2  # "new" excluded from changed count


def test_extract_candidates_from_opportunity_and_analysis() -> None:
    uid = uuid4()
    notif, opp_score, opp_item, rname = _opportunity_join_row(uid)
    cand = extract_candidate_from_opportunity(notif, opp_score, opp_item, radar_name=rname)
    assert cand is not None
    assert cand.item.agency_or_source == "National Science Foundation"
    assert cand.item.change_indicator == "amended"
    assert cand.item.currency == "USD"

    notif_null, opp_score_null, opp_item_null, _ = _opportunity_join_row(uid, score_value=None)
    assert extract_candidate_from_opportunity(notif_null, opp_score_null, opp_item_null) is None

    an_notif, analysis, doc, an_radar, src_name = _analysis_join_row(uid)
    an_cand = extract_candidate_from_analysis(
        an_notif, analysis, doc, radar_name=an_radar, source_name=src_name
    )
    assert an_cand is not None
    assert an_cand.item.agency_or_source == "工信部官网"
    assert an_cand.item.score == Decimal("82.00")

    an_notif_null, analysis_null, doc_null, _, _ = _analysis_join_row(uid, score_value=None)
    assert extract_candidate_from_analysis(an_notif_null, analysis_null, doc_null) is None


async def test_dispatch_alert_gating_ssrf_isolation_and_zero_secret_logs() -> None:
    uid = uuid4()
    now = datetime(2026, 11, 23, 10, 0, tzinfo=UTC)
    sender = RecordingSender()

    # 1. Disabled config skips cleanly.
    disabled_cfg = FakeWebhookConfig(user_id=uid, enabled=False)
    res_disabled = await dispatch_alert_for_notification(
        disabled_cfg, _candidate(user_id=uid, score=Decimal("95")), sender=sender, now=now
    )
    assert res_disabled.delivered is False and res_disabled.skipped_reason == "disabled"
    assert sender.alerts == []

    # 2. Below min_score skips cleanly.
    cfg = FakeWebhookConfig(user_id=uid, min_score=85, last_error_code="old_error")
    res_low = await dispatch_alert_for_notification(
        cfg, _candidate(user_id=uid, score=Decimal("84.99")), sender=sender, now=now
    )
    assert res_low.delivered is False and res_low.skipped_reason == "below_min_score"
    assert cfg.last_sent_at is None and cfg.last_error_code == "old_error"

    # 3. Exact min_score succeeds, updates last_sent_at, and clears last_error_code.
    with structlog.testing.capture_logs() as cap_logs:
        res_ok = await dispatch_alert_for_notification(
            cfg, _candidate(user_id=uid, score=Decimal("85.00")), sender=sender, now=now
        )
        assert res_ok.delivered is True and res_ok.status_code == 200
        assert cfg.last_sent_at == now and cfg.last_error_code is None

        # 4. Real WebhookPushService blocks SSRF target without raising or leaking URL/token.
        async def private_dns(_host: str) -> list[str]:
            return ["169.254.169.254"]

        ssrf_sender = WebhookPushService(resolver=private_dns)
        ssrf_cfg = FakeWebhookConfig(
            user_id=uid, provider="wecom", webhook_url=WECOM_URL, last_sent_at=now
        )
        res_ssrf = await dispatch_alert_for_notification(
            ssrf_cfg, _candidate(user_id=uid, score=Decimal("92")), sender=ssrf_sender, now=now
        )
        assert res_ssrf.delivered is False and res_ssrf.error_code == "ssrf_blocked"
        assert ssrf_cfg.last_error_code == "ssrf_blocked"
        assert ssrf_cfg.last_sent_at == now

        # 5. Unexpected runtime failure & status-persist error never crash or leak secret URL.
        boom_sender = RecordingSender(alert_exc=RuntimeError(f"boom {FEISHU_URL}"))

        async def broken_persist(*_args: Any) -> None:
            raise OSError("db hiccup")

        res_boom = await dispatch_alert_for_notification(
            cfg,
            _candidate(user_id=uid, score=Decimal("95")),
            sender=boom_sender,
            persist_status=broken_persist,
            now=now,
        )
        assert res_boom.delivered is False and res_boom.error_code == "webhook_dispatch_error"

    serialized = json.dumps(cap_logs, ensure_ascii=False)
    for forbidden in (FEISHU_HOOK_ID, WECOM_HOOK_KEY, "open.feishu.cn", "qyapi.weixin.qq.com"):
        assert forbidden not in serialized


async def test_dispatch_digest_for_user_gating_and_error_isolation() -> None:
    uid = uuid4()
    now = datetime(2026, 11, 23, 1, 0, tzinfo=UTC)
    sender = RecordingSender()

    # Disabled daily_digest skips.
    cfg_off = FakeWebhookConfig(user_id=uid, daily_digest_enabled=False)
    res_off = await dispatch_digest_for_user(cfg_off, [_candidate(user_id=uid)], sender=sender)
    assert res_off.skipped_reason == "disabled"

    # No qualifying items skips.
    cfg = FakeWebhookConfig(user_id=uid, min_score=90)
    res_empty = await dispatch_digest_for_user(
        cfg, [_candidate(user_id=uid, score=Decimal("70"))], sender=sender
    )
    assert res_empty.skipped_reason == "no_items"

    # Qualifying items delivered and status updated.
    res_ok = await dispatch_digest_for_user(
        cfg,
        [
            _candidate(user_id=uid, score=Decimal("91")),
            _candidate(user_id=uid, score=Decimal("70")),
        ],
        sender=sender,
        now=now,
    )
    assert res_ok.delivered is True
    assert len(sender.digests) == 1
    assert len(sender.digests[0][1].items) == 1
    assert sender.digests[0][1].total_evaluated == 2
    assert cfg.last_sent_at == now and cfg.last_error_code is None
    assert cfg.last_digest_sent_at == now
    assert cfg.alert_window_started_at is None
    assert cfg.alert_backoff_until is None
    assert cfg.consecutive_alert_failures == 0

    # WebhookError and unexpected errors are isolated.
    err_sender = RecordingSender(
        digest_exc=WebhookError("http_error", "bad gateway", retryable=True, status_code=502)
    )
    res_err = await dispatch_digest_for_user(
        cfg, [_candidate(user_id=uid, score=Decimal("95"))], sender=err_sender, now=now
    )
    assert res_err.delivered is False and res_err.error_code == "http_error"
    assert cfg.last_error_code == "http_error"

    crash_sender = RecordingSender(digest_exc=ValueError(f"leak {FEISHU_URL}"))
    with structlog.testing.capture_logs() as cap_logs:
        res_crash = await dispatch_digest_for_user(
            cfg, [_candidate(user_id=uid, score=Decimal("95"))], sender=crash_sender, now=now
        )
    assert res_crash.delivered is False and res_crash.error_code == "webhook_dispatch_error"
    assert FEISHU_HOOK_ID not in json.dumps(cap_logs, ensure_ascii=False)


async def test_session_backed_alert_dispatch_closes_read_session_before_http() -> None:
    uid = uuid4()
    notif, opp_score, opp_item, rname = _opportunity_join_row(uid)
    cfg = UserWebhookConfig(
        user_id=uid,
        provider="feishu",
        webhook_url=FEISHU_URL,
        language="bilingual",
        enabled=True,
        min_score=75,
        daily_digest_enabled=True,
    )
    events: list[str] = []
    read_session = FakeAsyncSession(
        objects={(Notification, notif.id): notif, (UserWebhookConfig, uid): cfg},
        execute_results=[[(notif, opp_score, opp_item, rname)], []],
        events=events,
    )
    claim_session = FakeAsyncSession(execute_results=[[(notif.id,)]], events=events)
    write_session = FakeAsyncSession(events=events)
    factory = FakeSessionFactory([read_session, claim_session, write_session])

    class EventSender(RecordingSender):
        async def send_alert(self, target: WebhookTarget, item: AlertItem) -> WebhookDeliveryResult:
            events.append("http_send")
            return await super().send_alert(target, item)

    sender = EventSender()
    outcome = await dispatch_webhook_alert_by_notification_id(
        factory,  # type: ignore[arg-type]
        notif.id,
        sender=sender,
        now=datetime(2026, 11, 23, 10, 0, tzinfo=UTC),
    )
    assert outcome.delivered is True
    assert claim_session.committed is True
    assert write_session.committed is True
    # Proof: read & claim sessions exit BEFORE HTTP I/O; finalize write opens AFTER HTTP I/O.
    assert events == [
        "session_enter",
        "session_exit",
        "session_enter",
        "session_commit",
        "session_exit",
        "http_send",
        "session_enter",
        "session_commit",
        "session_exit",
    ]

    # Missing notification / unconfigured webhook return clean skip reasons.
    empty_factory = FakeSessionFactory([FakeAsyncSession()])
    res_missing = await dispatch_webhook_alert_by_notification_id(
        empty_factory,  # type: ignore[arg-type]
        uuid4(),
        sender=sender,
    )
    assert res_missing.skipped_reason == "not_found"

    no_cfg_factory = FakeSessionFactory(
        [FakeAsyncSession(objects={(Notification, notif.id): notif})]
    )
    res_unconf = await dispatch_webhook_alert_by_notification_id(
        no_cfg_factory,  # type: ignore[arg-type]
        notif.id,
        sender=sender,
    )
    assert res_unconf.skipped_reason == "not_configured"


async def test_session_backed_recent_alerts_and_daily_digests_sweep() -> None:
    uid1, uid2, uid3 = uuid4(), uuid4(), uuid4()
    now = datetime(2026, 11, 23, 10, 0, tzinfo=UTC)
    cfg1 = UserWebhookConfig(
        user_id=uid1,
        provider="feishu",
        webhook_url=FEISHU_URL,
        language="zh",
        enabled=True,
        min_score=75,
        daily_digest_enabled=True,
    )
    cfg2 = UserWebhookConfig(
        user_id=uid2,
        provider="wecom",
        webhook_url=WECOM_URL,
        language="en",
        enabled=True,
        min_score=95,
        daily_digest_enabled=True,
    )
    cfg3 = UserWebhookConfig(
        user_id=uid3,
        provider="slack",
        webhook_url="https://hooks.slack.com/services/T/B/X",
        language="bilingual",
        enabled=True,
        min_score=75,
        daily_digest_enabled=True,
    )
    opp_row = _opportunity_join_row(uid1)
    ana_row = _analysis_join_row(uid1)

    # 1. Recent alerts: delivers both opportunity and analysis notifications cleanly.
    recent_factory = FakeSessionFactory(
        [
            FakeAsyncSession(
                execute_results=[
                    [
                        (opp_row[0].id, opp_row[0].user_id, opp_row[0].created_at, cfg1),
                        (ana_row[0].id, ana_row[0].user_id, ana_row[0].created_at, cfg1),
                    ],
                    [opp_row],
                    [ana_row],
                ]
            ),
            FakeAsyncSession(execute_results=[[(opp_row[0].id,)]]),  # claim opp
            FakeAsyncSession(),  # finalize opp
            FakeAsyncSession(execute_results=[[(ana_row[0].id,)]]),  # claim ana
            FakeAsyncSession(),  # finalize ana
        ]
    )
    sender = RecordingSender()
    delivered = await dispatch_recent_notification_alerts(
        recent_factory,  # type: ignore[arg-type]
        sender=sender,
        now=now,
    )
    assert delivered == 2
    assert len(sender.alerts) == 2
    assert cfg1.last_digest_sent_at is None

    # DB failure during recent alert query returns 0 without raising.
    failing_recent = FakeSessionFactory(
        [FakeAsyncSession(raise_on_execute=RuntimeError("db down"))]
    )
    assert await dispatch_recent_notification_alerts(failing_recent, sender=sender) == 0  # type: ignore[arg-type]

    # 2. Daily digests sweep: user1 sent, user2 skipped, user3 query error isolated.
    digest_factory = FakeSessionFactory(
        [
            FakeAsyncSession(scalar_results=[[cfg1, cfg2, cfg3]]),
            FakeAsyncSession(scalar_results=[[opp_row[0].id]], execute_results=[[opp_row], []]),
            FakeAsyncSession(),  # status persist for user1
            FakeAsyncSession(scalar_results=[[]]),  # user2 has no items
            FakeAsyncSession(raise_on_execute=RuntimeError("user3 query failed")),
        ]
    )
    digest_sender = RecordingSender()
    summary = await dispatch_daily_digests(
        digest_factory,  # type: ignore[arg-type]
        since=now - timedelta(hours=24),
        sender=digest_sender,
        now=now,
    )
    assert summary == DigestDispatchSummary(
        users_checked=3, digests_sent=1, users_skipped=1, users_failed=1
    )
    assert len(digest_sender.digests) == 1

    # Empty digest configs returns all zeros.
    none_factory = FakeSessionFactory([FakeAsyncSession(scalar_results=[[]])])
    assert (
        await dispatch_daily_digests(none_factory, sender=digest_sender) == DigestDispatchSummary()
    )  # type: ignore[arg-type]


def test_celery_notification_and_daily_digest_tasks(monkeypatch: pytest.MonkeyPatch) -> None:
    # 1. Existing dispatch_notifications runs notification facts then webhook recent alerts.
    calls: list[str] = []
    factory = object()
    publisher = object()

    async def fake_invoke(_settings: object, operation: Any) -> int:
        return int(await operation(factory, publisher))

    async def fake_facts(f: object, p: object) -> int:
        assert f is factory and p is publisher
        calls.append("facts")
        return 4

    async def fake_recent(f: object) -> int:
        assert f is factory
        calls.append("recent_webhooks")
        return 2

    monkeypatch.setattr(notification_tasks, "invoke_with_runtime", fake_invoke)
    monkeypatch.setattr(notification_tasks, "dispatch_notification_facts", fake_facts)
    monkeypatch.setattr(notification_tasks, "dispatch_recent_notification_alerts", fake_recent)
    res_all = notification_tasks.dispatch_notifications.apply()
    assert res_all.successful() and res_all.get() == 4
    assert calls == ["facts", "recent_webhooks"]

    # 2. Single notification webhook alert task + invalid UUID guard.
    async def fake_single(nid: UUID) -> bool:
        assert isinstance(nid, UUID)
        return True

    monkeypatch.setattr(notification_tasks, "_dispatch_notification_webhook", fake_single)
    assert (
        notification_tasks.dispatch_notification_webhook_alert.apply(args=[str(uuid4())]).get()
        is True
    )
    assert (
        notification_tasks.dispatch_notification_webhook_alert.apply(args=["not-a-uuid"]).get()
        is False
    )

    # 3. Daily digest task + beat schedule verification.
    async def fake_digests() -> int:
        return 5

    monkeypatch.setattr(notification_tasks, "_dispatch_daily_digests", fake_digests)
    res_digest = notification_tasks.dispatch_daily_webhook_digests.apply()
    assert res_digest.successful() and res_digest.get() == 5

    beat_entry = celery_app.conf.beat_schedule["dispatch-daily-webhook-digests"]
    assert beat_entry["task"] == "flowtracer.tasks.notifications.dispatch_daily_webhook_digests"
    assert beat_entry["schedule"] == crontab(hour=1, minute=0)


async def test_celery_webhook_wrapper_helpers_use_with_database(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    factory = object()
    nid = uuid4()

    async def fake_with_db(_settings: object, op: Any) -> Any:
        return await op(factory)

    async def fake_by_id(f: object, notification_id: UUID) -> Any:
        assert f is factory and notification_id == nid
        return type("Out", (), {"delivered": True})()

    async def fake_daily(f: object) -> DigestDispatchSummary:
        assert f is factory
        return DigestDispatchSummary(users_checked=2, digests_sent=2)

    monkeypatch.setattr(notification_tasks, "with_database", fake_with_db)
    monkeypatch.setattr(notification_tasks, "dispatch_webhook_alert_by_notification_id", fake_by_id)
    monkeypatch.setattr(notification_tasks, "dispatch_daily_digests", fake_daily)
    assert await notification_tasks._dispatch_notification_webhook(nid) is True
    assert await notification_tasks._dispatch_daily_digests() == 2


@compiles(JSONB, "sqlite")
def _compile_jsonb_sqlite(_type: Any, _compiler: Any, **_kw: Any) -> str:
    return "JSON"


@compiles(PG_UUID, "sqlite")
def _compile_uuid_sqlite(_type: Any, _compiler: Any, **_kw: Any) -> str:
    return "CHAR(32)"


_SQLITE_ORM_MODELS: tuple[Any, ...] = (
    User,
    Radar,
    Source,
    CollectionRun,
    RawItem,
    Document,
    Analysis,
    SourceArtifact,
    AcquisitionSnapshot,
    OpportunityItem,
    OpportunityScore,
    Notification,
    UserWebhookConfig,
    WebhookAlertDelivery,
)


def _sqlite_server_default(col: Column[Any]) -> Any:
    default = col.server_default
    if default is None or not hasattr(default, "arg"):
        return None
    raw = str(default.arg).strip()
    if raw == "now()":
        return text("CURRENT_TIMESTAMP")
    if raw.endswith("::jsonb"):
        return text(raw.removesuffix("::jsonb"))
    if raw == "true":
        return text("1")
    if raw == "false":
        return text("0")
    return default


def _build_sqlite_metadata() -> MetaData:
    meta = MetaData()
    included = {model.__table__.name for model in _SQLITE_ORM_MODELS}
    for model in _SQLITE_ORM_MODELS:
        src_table: Table = model.__table__
        cols: list[Any] = []
        for col in src_table.columns:
            fks = [
                ForeignKey(fk.target_fullname, ondelete=fk.ondelete)
                for fk in col.foreign_keys
                if fk.column.table.name in included
            ]
            cols.append(
                Column(
                    col.name,
                    col.type,
                    *fks,
                    primary_key=col.primary_key,
                    nullable=col.nullable,
                    server_default=_sqlite_server_default(col),
                )
            )
        for constraint in src_table.constraints:
            if isinstance(constraint, CheckConstraint):
                sql_text = str(constraint.sqltext)
                if any(pg in sql_text for pg in ("jsonb_typeof", "pg_column_size", "~", "::")):
                    continue
                cols.append(CheckConstraint(sql_text, name=constraint.name))
        Table(src_table.name, meta, *cols)
    return meta


class _AsyncSqliteSession:
    """Thin async adapter over a real FK-enforced SQLAlchemy SQLite Session."""

    def __init__(self, sync_session: Session) -> None:
        self._sync = sync_session

    @property
    def bind(self) -> Any:
        return self._sync.get_bind()

    def get_bind(self) -> Any:
        return self._sync.get_bind()

    async def __aenter__(self) -> _AsyncSqliteSession:
        return self

    async def __aexit__(self, *_args: object) -> None:
        self._sync.close()

    async def get(self, model: type[Any], key: UUID) -> Any:
        return self._sync.get(model, key)

    async def execute(self, statement: Any) -> Any:
        return self._sync.execute(statement)

    async def scalar(self, statement: Any) -> Any:
        return self._sync.scalar(statement)

    async def scalars(self, statement: Any) -> Any:
        return self._sync.scalars(statement)

    async def commit(self) -> None:
        self._sync.commit()


class _SqliteSessionFactory:
    def __init__(self) -> None:
        self.engine = create_engine("sqlite:///:memory:")

        @event.listens_for(self.engine, "connect")
        def _enable_fk(dbapi_conn: sqlite3.Connection, _record: Any) -> None:
            dbapi_conn.create_function(
                "now", 0, lambda: datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S.%f")
            )
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA foreign_keys=ON")
            cur.close()

        _build_sqlite_metadata().create_all(self.engine)
        self._maker = sessionmaker(bind=self.engine, expire_on_commit=False)

    def __call__(self) -> _AsyncSqliteSession:
        return _AsyncSqliteSession(self._maker())

    def sync_session(self) -> Session:
        return self._maker()


def _utc_norm(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _seed_user_environment(
    session: Session,
    *,
    email: str,
    webhook_url: str = FEISHU_URL,
    min_score: int = 75,
    daily_digest_enabled: bool = True,
) -> tuple[User, Radar, Source, SourceArtifact, AcquisitionSnapshot, UserWebhookConfig]:
    now = datetime(2026, 11, 23, 8, 0, tzinfo=UTC)
    user = User(
        id=uuid4(),
        email=email,
        password_hash="x" * 60,
        display_name=email.split("@")[0],
    )
    radar = Radar(
        id=uuid4(),
        user_id=user.id,
        name=f"Radar {user.display_name}",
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
        name=f"Source {user.display_name}",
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
    snapshot = AcquisitionSnapshot(
        id=uuid4(),
        artifact_id=artifact.id,
        collection_run_id=run.id,
        version=1,
        fetched_at=now,
        title="CCGP Portal",
        content_type="text/html",
        normalized_content="Official public procurement listing",
        content_hash="b" * 64,
        metadata_hash="c" * 64,
        structure_hash="d" * 64,
        extractor_version="acq-v1",
        quality_score=Decimal("0.9500"),
    )
    cfg = UserWebhookConfig(
        user_id=user.id,
        provider="feishu",
        webhook_url=webhook_url,
        language="bilingual",
        enabled=True,
        min_score=min_score,
        daily_digest_enabled=daily_digest_enabled,
    )
    # Stage parent-before-child flushes (no ORM relationships define insert order).
    for batch in ([user], [radar, source], [run], [artifact], [snapshot], [cfg]):
        session.add_all(batch)
        session.flush()
    return user, radar, source, artifact, snapshot, cfg


def _seed_opportunity_notification(
    session: Session,
    *,
    user_id: UUID,
    radar_id: UUID,
    source_id: UUID,
    artifact_id: UUID,
    snapshot_id: UUID,
    title: str,
    created_at: datetime,
    score_value: Decimal | None = Decimal("90.00"),
    notification_id: UUID | None = None,
) -> Notification:
    opp = OpportunityItem(
        id=uuid4(),
        user_id=user_id,
        source_id=source_id,
        artifact_id=artifact_id,
        snapshot_id=snapshot_id,
        profile_version="policy-tender-grant-v1",
        title=title,
        platform="CCGP",
        description=f"Official notice for {title}",
        budget_min=Decimal("100000"),
        budget_max=Decimal("500000"),
        currency="CNY",
        skills=[],
        deadline=created_at + timedelta(days=15),
        client_metadata={"issuing_agency": "MOF", "region": "cn", "notice_type": "tender"},
        source_url=f"https://www.ccgp.gov.cn/cggg/zygg/{uuid4().hex[:8]}.htm",
        status="active",
        created_at=created_at,
    )
    passed = score_value is not None
    dim = int(score_value) if score_value is not None else None
    score = OpportunityScore(
        id=uuid4(),
        opportunity_id=opp.id,
        radar_id=radar_id,
        score_version="policy-tender-grant-score-v1",
        evaluation_version=1,
        hard_filter_passed=passed,
        disqualifiers=[] if passed else ["budget_missing"],
        fit=dim,
        expected_value=dim,
        completion_probability=dim,
        effort_efficiency=dim,
        time_to_delivery=dim,
        competition=dim,
        ambiguity=dim,
        risk=dim,
        overall_score=score_value,
        recommendation="act_now" if passed else "dismiss",
        reason=f"High fit {title}",
        scored_at=created_at,
        created_at=created_at,
    )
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
    for batch in ([opp], [score], [notif]):
        session.add_all(batch)
        session.flush()
    return notif


async def test_sqlite_orm_51_notifications_with_identical_timestamps_zero_drops_zero_dups() -> None:
    factory = _SqliteSessionFactory()
    base = datetime(2026, 11, 23, 9, 0, tzinfo=UTC)
    now = datetime(2026, 11, 23, 10, 0, tzinfo=UTC)
    # Deterministic ascending UUIDs across items sharing identical timestamps (including #50 & #51).
    shared_ts = base + timedelta(minutes=45)
    ordered_notifs: list[Notification] = []
    with factory.sync_session() as s:
        user, radar, source, art, snap, _ = _seed_user_environment(s, email="batch51@example.com")
        for idx in range(1, 52):
            ts = shared_ts if idx >= 45 else base + timedelta(minutes=idx)
            nid = UUID(f"00000000-0000-4000-8000-{idx:012x}")
            notif = _seed_opportunity_notification(
                s,
                user_id=user.id,
                radar_id=radar.id,
                source_id=source.id,
                artifact_id=art.id,
                snapshot_id=snap.id,
                title=f"Tender #{idx:02d}",
                created_at=ts,
                notification_id=nid,
            )
            ordered_notifs.append(notif)
        s.commit()

    sender = RecordingSender()
    # Batch 1 delivers #1..#50 and anchors alert_window_started_at to cutoff.
    delivered_1 = await dispatch_recent_notification_alerts(
        factory,  # type: ignore[arg-type]
        batch_size=50,
        sender=sender,
        now=now,
    )
    assert delivered_1 == 50
    with factory.sync_session() as s:
        cfg = s.get(UserWebhookConfig, user.id)
        assert cfg is not None
        assert _utc_norm(cfg.last_sent_at) == now
        assert cfg.last_error_code is None
        assert cfg.last_digest_sent_at is None
        assert cfg.alert_window_started_at is not None
        assert cfg.consecutive_alert_failures == 0
        assert cfg.alert_backoff_until is None
        rows_1 = list(s.scalars(select(WebhookAlertDelivery)).all())
        assert len(rows_1) == 50
        assert all(r.status == DELIVERY_DELIVERED and r.attempts == 1 for r in rows_1)

    # Batch 2 runs 3 hours later with short lookback_minutes=15; anchored window still delivers #51!
    later = now + timedelta(hours=3)
    delivered_2 = await dispatch_recent_notification_alerts(
        factory,  # type: ignore[arg-type]
        lookback_minutes=15,
        batch_size=50,
        sender=sender,
        now=later,
    )
    assert delivered_2 == 1
    # Batch 3 must return 0 (no duplicates).
    delivered_3 = await dispatch_recent_notification_alerts(
        factory,  # type: ignore[arg-type]
        lookback_minutes=15,
        batch_size=50,
        sender=sender,
        now=later + timedelta(minutes=5),
    )
    assert delivered_3 == 0

    titles = [item.title for _, item in sender.alerts]
    assert titles == [f"Tender #{idx:02d}" for idx in range(1, 52)]
    assert len(set(titles)) == 51
    with factory.sync_session() as s:
        d51 = s.get(WebhookAlertDelivery, ordered_notifs[50].id)
        assert d51 is not None and d51.status == DELIVERY_DELIVERED


async def test_sqlite_orm_test_push_and_daily_digest_never_skip_pending_alerts() -> None:
    factory = _SqliteSessionFactory()
    base = datetime(2026, 11, 23, 9, 0, tzinfo=UTC)
    now = datetime(2026, 11, 23, 10, 0, tzinfo=UTC)
    notifs: list[Notification] = []
    with factory.sync_session() as s:
        user, radar, source, art, snap, cfg = _seed_user_environment(
            s, email="isolated@example.com"
        )
        for idx in range(1, 6):
            notifs.append(
                _seed_opportunity_notification(
                    s,
                    user_id=user.id,
                    radar_id=radar.id,
                    source_id=source.id,
                    artifact_id=art.id,
                    snapshot_id=snap.id,
                    title=f"Pending Notice #{idx}",
                    created_at=base + timedelta(minutes=idx),
                    notification_id=UUID(f"00000000-0000-4000-9000-{idx:012x}"),
                )
            )
        # 1. Simulate a test push updating last_sent_at far in the future.
        cfg.last_sent_at = now + timedelta(hours=2)
        s.commit()

    sender = RecordingSender()
    # 2. Daily digest updates last_digest_sent_at + last_sent_at, leaving alert window untouched.
    digest_time = now + timedelta(minutes=10)
    digest_summary = await dispatch_daily_digests(
        factory,  # type: ignore[arg-type]
        sender=sender,
        now=digest_time,
    )
    assert digest_summary == DigestDispatchSummary(users_checked=1, digests_sent=1)
    with factory.sync_session() as s:
        cfg_after_digest = s.get(UserWebhookConfig, user.id)
        assert cfg_after_digest is not None
        assert _utc_norm(cfg_after_digest.last_digest_sent_at) == digest_time
        assert _utc_norm(cfg_after_digest.last_sent_at) == digest_time
        assert cfg_after_digest.alert_window_started_at is None

    # Re-running daily digest with no newer notifications reads last_digest_sent_at and skips.
    digest_repeat = await dispatch_daily_digests(
        factory,  # type: ignore[arg-type]
        sender=sender,
        now=digest_time + timedelta(minutes=5),
    )
    assert digest_repeat == DigestDispatchSummary(users_checked=1, users_skipped=1)

    # 3. Targeted single push on newest #5 claims/delivers #5 without hiding older #1..#4.
    single_out = await dispatch_webhook_alert_by_notification_id(
        factory,  # type: ignore[arg-type]
        notifs[4].id,
        sender=sender,
        now=digest_time + timedelta(minutes=6),
    )
    assert single_out.delivered is True
    # Duplicate targeted push on #5 is cleanly blocked by atomic ledger claim.
    dup_single = await dispatch_webhook_alert_by_notification_id(
        factory,  # type: ignore[arg-type]
        notifs[4].id,
        sender=sender,
        now=digest_time + timedelta(minutes=7),
    )
    assert dup_single.delivered is False and dup_single.skipped_reason == "already_claimed"
    with factory.sync_session() as s:
        cfg_after_single = s.get(UserWebhookConfig, user.id)
        assert cfg_after_single is not None
        assert cfg_after_single.alert_window_started_at is None

    # 4. Batch dispatch delivers remaining #1..#4 intact without duplicating #5!
    delivered = await dispatch_recent_notification_alerts(
        factory,  # type: ignore[arg-type]
        sender=sender,
        now=digest_time + timedelta(minutes=10),
    )
    assert delivered == 4
    delivered_titles = [item.title for _, item in sender.alerts]
    assert delivered_titles == [
        "Pending Notice #5",
        "Pending Notice #1",
        "Pending Notice #2",
        "Pending Notice #3",
        "Pending Notice #4",
    ]
    assert len(set(delivered_titles)) == 5
    with factory.sync_session() as s:
        cfg_final = s.get(UserWebhookConfig, user.id)
        assert cfg_final is not None
        assert _utc_norm(cfg_final.last_digest_sent_at) == digest_time


async def test_sqlite_orm_failure_at_item_25_halts_and_recovers_all_51() -> None:
    factory = _SqliteSessionFactory()
    base = datetime(2026, 11, 23, 8, 30, tzinfo=UTC)
    t1 = datetime(2026, 11, 23, 10, 0, tzinfo=UTC)
    user_a_notifs: list[Notification] = []
    with factory.sync_session() as s:
        user_a, radar_a, src_a, art_a, snap_a, _ = _seed_user_environment(
            s, email="usera@example.com", webhook_url=FEISHU_URL
        )
        user_b, radar_b, src_b, art_b, snap_b, _ = _seed_user_environment(
            s, email="userb@example.com", webhook_url=WECOM_URL
        )
        for idx in range(1, 52):
            user_a_notifs.append(
                _seed_opportunity_notification(
                    s,
                    user_id=user_a.id,
                    radar_id=radar_a.id,
                    source_id=src_a.id,
                    artifact_id=art_a.id,
                    snapshot_id=snap_a.id,
                    title=f"UserA #{idx:02d}",
                    created_at=base + timedelta(seconds=idx * 10),
                    notification_id=UUID(f"00000000-0000-4000-a000-{idx:012x}"),
                )
            )
        user_b_notif = _seed_opportunity_notification(
            s,
            user_id=user_b.id,
            radar_id=radar_b.id,
            source_id=src_b.id,
            artifact_id=art_b.id,
            snapshot_id=snap_b.id,
            title="UserB Healthy #01",
            created_at=base + timedelta(seconds=600),
            notification_id=UUID("00000000-0000-4000-b000-000000000001"),
        )
        s.commit()

    class FlakyItem25Sender(RecordingSender):
        def __init__(self) -> None:
            super().__init__()
            self.fail_on_25 = True
            self.attempted_a: list[str] = []

        async def send_alert(self, target: WebhookTarget, item: AlertItem) -> WebhookDeliveryResult:
            if item.title.startswith("UserA"):
                self.attempted_a.append(item.title)
                if self.fail_on_25 and item.title == "UserA #25":
                    raise WebhookError(
                        "http_error", "502 bad gateway", retryable=True, status_code=502
                    )
            return await super().send_alert(target, item)

    sender = FlakyItem25Sender()
    # Pass 1: User A delivers #1..#24, fails on #25 -> backoff; User B delivers in round-robin!
    delivered_1 = await dispatch_recent_notification_alerts(
        factory,  # type: ignore[arg-type]
        batch_size=50,
        sender=sender,
        now=t1,
    )
    assert delivered_1 == 25  # 24 for User A + 1 for User B
    assert sender.attempted_a == [f"UserA #{i:02d}" for i in range(1, 26)]
    with factory.sync_session() as s:
        cfg_a = s.get(UserWebhookConfig, user_a.id)
        cfg_b = s.get(UserWebhookConfig, user_b.id)
        d25 = s.get(WebhookAlertDelivery, user_a_notifs[24].id)
        db1 = s.get(WebhookAlertDelivery, user_b_notif.id)
        assert cfg_a is not None and cfg_b is not None and d25 is not None and db1 is not None
        assert cfg_a.last_error_code == "http_error"
        assert cfg_a.consecutive_alert_failures == 1
        assert _utc_norm(cfg_a.alert_backoff_until) == t1 + timedelta(seconds=30)
        assert d25.status == DELIVERY_FAILED and d25.attempts == 1
        assert db1.status == DELIVERY_DELIVERED
        assert cfg_b.last_error_code is None

    # During backoff (t1 + 10s), User A is skipped with 0 wasted attempts.
    assert (
        await dispatch_recent_notification_alerts(
            factory,  # type: ignore[arg-type]
            batch_size=50,
            sender=sender,
            now=t1 + timedelta(seconds=10),
        )
        == 0
    )
    assert len(sender.attempted_a) == 25

    # Pass 2 after recovery (2h later, lookback_minutes=15): delivers #25..#51 intact.
    sender.fail_on_25 = False
    t2 = t1 + timedelta(hours=2)
    delivered_2 = await dispatch_recent_notification_alerts(
        factory,  # type: ignore[arg-type]
        lookback_minutes=15,
        batch_size=50,
        sender=sender,
        now=t2,
    )
    assert delivered_2 == 27
    assert (
        await dispatch_recent_notification_alerts(
            factory,  # type: ignore[arg-type]
            batch_size=50,
            sender=sender,
            now=t2 + timedelta(minutes=5),
        )
        == 0
    )
    user_a_delivered = [item.title for _, item in sender.alerts if item.title.startswith("UserA")]
    assert user_a_delivered == [f"UserA #{i:02d}" for i in range(1, 52)]
    with factory.sync_session() as s:
        cfg_a = s.get(UserWebhookConfig, user_a.id)
        d25_after = s.get(WebhookAlertDelivery, user_a_notifs[24].id)
        assert cfg_a is not None and d25_after is not None
        assert cfg_a.last_error_code is None
        assert cfg_a.consecutive_alert_failures == 0
        assert cfg_a.alert_backoff_until is None
        assert _utc_norm(cfg_a.last_sent_at) == t2
        assert d25_after.status == DELIVERY_DELIVERED and d25_after.attempts == 2


async def test_sqlite_orm_ineligible_below_min_score_and_null_score_marked_skipped() -> None:
    factory = _SqliteSessionFactory()
    base = datetime(2026, 11, 23, 9, 0, tzinfo=UTC)
    now = datetime(2026, 11, 23, 10, 0, tzinfo=UTC)
    with factory.sync_session() as s:
        user, radar, src, art, snap, _ = _seed_user_environment(
            s, email="ineligible@example.com", min_score=85
        )
        n_low = _seed_opportunity_notification(
            s,
            user_id=user.id,
            radar_id=radar.id,
            source_id=src.id,
            artifact_id=art.id,
            snapshot_id=snap.id,
            title="Low Score Notice",
            created_at=base + timedelta(minutes=1),
            score_value=Decimal("70.00"),
            notification_id=UUID("00000000-0000-4000-c000-000000000001"),
        )
        n_null = _seed_opportunity_notification(
            s,
            user_id=user.id,
            radar_id=radar.id,
            source_id=src.id,
            artifact_id=art.id,
            snapshot_id=snap.id,
            title="Null Score Notice",
            created_at=base + timedelta(minutes=2),
            score_value=None,
            notification_id=UUID("00000000-0000-4000-c000-000000000002"),
        )
        n_high = _seed_opportunity_notification(
            s,
            user_id=user.id,
            radar_id=radar.id,
            source_id=src.id,
            artifact_id=art.id,
            snapshot_id=snap.id,
            title="High Score Notice",
            created_at=base + timedelta(minutes=3),
            score_value=Decimal("94.00"),
            notification_id=UUID("00000000-0000-4000-c000-000000000003"),
        )
        s.commit()

    sender = RecordingSender()
    # Batch 1 (size 2) marks low-score + null-score skipped without touching last_sent_at.
    assert (
        await dispatch_recent_notification_alerts(
            factory,  # type: ignore[arg-type]
            batch_size=2,
            sender=sender,
            now=now,
        )
        == 0
    )
    with factory.sync_session() as s:
        cfg = s.get(UserWebhookConfig, user.id)
        d_low = s.get(WebhookAlertDelivery, n_low.id)
        d_null = s.get(WebhookAlertDelivery, n_null.id)
        assert cfg is not None and d_low is not None and d_null is not None
        assert d_low.status == DELIVERY_SKIPPED and d_null.status == DELIVERY_SKIPPED
        assert cfg.alert_window_started_at is not None
        assert cfg.last_sent_at is None
        assert cfg.last_error_code is None

    # Batch 2 delivers #3 cleanly (low/null skipped rows are never re-selected).
    assert (
        await dispatch_recent_notification_alerts(
            factory,  # type: ignore[arg-type]
            batch_size=2,
            sender=sender,
            now=now,
        )
        == 1
    )
    assert [item.title for _, item in sender.alerts] == ["High Score Notice"]
    assert (
        await dispatch_recent_notification_alerts(
            factory,  # type: ignore[arg-type]
            batch_size=10,
            sender=sender,
            now=now,
        )
        == 0
    )
    assert WebhookStatusPatch().to_values() == {}
    assert n_high.id is not None


async def test_sqlite_orm_delivered_false_result_fails_closed_at_item_25_and_retries() -> None:
    factory = _SqliteSessionFactory()
    base = datetime(2026, 11, 23, 8, 30, tzinfo=UTC)
    t1 = datetime(2026, 11, 23, 10, 0, tzinfo=UTC)
    notifs: list[Notification] = []
    with factory.sync_session() as s:
        user, radar, src, art, snap, _ = _seed_user_environment(
            s, email="delivered_false@example.com", webhook_url=FEISHU_URL
        )
        for idx in range(1, 52):
            notifs.append(
                _seed_opportunity_notification(
                    s,
                    user_id=user.id,
                    radar_id=radar.id,
                    source_id=src.id,
                    artifact_id=art.id,
                    snapshot_id=snap.id,
                    title=f"Notice #{idx:02d}",
                    created_at=base + timedelta(seconds=idx * 10),
                    notification_id=UUID(f"00000000-0000-4000-d000-{idx:012x}"),
                )
            )
        s.commit()

    class FalseResultOn25Sender(RecordingSender):
        def __init__(self) -> None:
            super().__init__()
            self.return_false_on_25 = True
            self.attempted: list[str] = []

        async def send_alert(self, target: WebhookTarget, item: AlertItem) -> WebhookDeliveryResult:
            self.attempted.append(item.title)
            if self.return_false_on_25 and item.title == "Notice #25":
                return WebhookDeliveryResult(
                    delivered=False,
                    provider=target.provider,
                    status_code=503,
                    payload_bytes=128,
                )
            return await super().send_alert(target, item)

        async def send_daily_digest(
            self, target: WebhookTarget, digest: DailyDigest
        ) -> WebhookDeliveryResult:
            return WebhookDeliveryResult(
                delivered=False,
                provider=target.provider,
                status_code=503,
                payload_bytes=256,
            )

    sender = FalseResultOn25Sender()
    unit_cfg = FakeWebhookConfig(user_id=user.id)
    digest_out = await dispatch_digest_for_user(
        unit_cfg, [_candidate(user_id=user.id, score=Decimal("90"))], sender=sender, now=t1
    )
    assert digest_out.delivered is False
    assert digest_out.status_code == 503
    assert digest_out.error_code == "webhook_delivery_failed"
    assert unit_cfg.last_error_code == "webhook_delivery_failed"
    assert unit_cfg.last_digest_sent_at is None
    assert unit_cfg.last_sent_at is None

    with structlog.testing.capture_logs() as cap_logs:
        delivered_1 = await dispatch_recent_notification_alerts(
            factory,  # type: ignore[arg-type]
            batch_size=50,
            sender=sender,
            now=t1,
        )
    assert delivered_1 == 24
    assert sender.attempted == [f"Notice #{i:02d}" for i in range(1, 26)]
    assert any(
        entry.get("event") == "webhook_alert_dispatch_failed"
        and entry.get("error_code") == "webhook_delivery_failed"
        and entry.get("status_code") == 503
        for entry in cap_logs
    )
    assert FEISHU_HOOK_ID not in json.dumps(cap_logs, ensure_ascii=False)
    with factory.sync_session() as s:
        cfg = s.get(UserWebhookConfig, user.id)
        d25 = s.get(WebhookAlertDelivery, notifs[24].id)
        assert cfg is not None and d25 is not None
        assert cfg.last_error_code == "webhook_delivery_failed"
        assert cfg.consecutive_alert_failures == 1
        assert _utc_norm(cfg.alert_backoff_until) == t1 + timedelta(seconds=30)
        assert d25.status == DELIVERY_FAILED

    sender.return_false_on_25 = False
    t2 = t1 + timedelta(hours=2)
    delivered_2 = await dispatch_recent_notification_alerts(
        factory,  # type: ignore[arg-type]
        lookback_minutes=15,
        batch_size=50,
        sender=sender,
        now=t2,
    )
    assert delivered_2 == 27
    assert (
        await dispatch_recent_notification_alerts(
            factory,  # type: ignore[arg-type]
            batch_size=50,
            sender=sender,
            now=t2 + timedelta(minutes=5),
        )
        == 0
    )
    assert [item.title for _, item in sender.alerts] == [f"Notice #{i:02d}" for i in range(1, 52)]
    with factory.sync_session() as s:
        cfg = s.get(UserWebhookConfig, user.id)
        assert cfg is not None
        assert cfg.last_error_code is None
        assert cfg.consecutive_alert_failures == 0
        assert cfg.alert_backoff_until is None
        assert _utc_norm(cfg.last_sent_at) == t2


async def test_sqlite_orm_p1b_fair_round_robin_and_exponential_backoff() -> None:
    assert [compute_backoff_seconds(n) for n in range(1, 9)] == [
        30,
        60,
        120,
        240,
        480,
        960,
        1800,
        1800,
    ]
    factory = _SqliteSessionFactory()
    base = datetime(2026, 11, 23, 8, 0, tzinfo=UTC)
    t0 = datetime(2026, 11, 23, 10, 0, tzinfo=UTC)
    with factory.sync_session() as s:
        user_a, radar_a, src_a, art_a, snap_a, _ = _seed_user_environment(
            s, email="backlog_a@example.com", webhook_url=FEISHU_URL
        )
        user_b, radar_b, src_b, art_b, snap_b, _ = _seed_user_environment(
            s, email="healthy_b@example.com", webhook_url=WECOM_URL
        )
        # User A has the earliest 50 unread notifications (all failing initially).
        for idx in range(1, 51):
            _seed_opportunity_notification(
                s,
                user_id=user_a.id,
                radar_id=radar_a.id,
                source_id=src_a.id,
                artifact_id=art_a.id,
                snapshot_id=snap_a.id,
                title=f"BacklogA #{idx:02d}",
                created_at=base + timedelta(seconds=idx),
                notification_id=UUID(f"00000000-0000-4000-e000-{idx:012x}"),
            )
        # User B has #51 (created AFTER all 50 of User A!).
        _seed_opportunity_notification(
            s,
            user_id=user_b.id,
            radar_id=radar_b.id,
            source_id=src_b.id,
            artifact_id=art_b.id,
            snapshot_id=snap_b.id,
            title="HealthyB #01",
            created_at=base + timedelta(seconds=51),
            notification_id=UUID("00000000-0000-4000-f000-000000000001"),
        )
        s.commit()

    class FailingASender(RecordingSender):
        def __init__(self) -> None:
            super().__init__()
            self.fail_a = True
            self.attempts_a: list[str] = []

        async def send_alert(self, target: WebhookTarget, item: AlertItem) -> WebhookDeliveryResult:
            if item.title.startswith("BacklogA"):
                self.attempts_a.append(item.title)
                if self.fail_a:
                    raise WebhookError("http_error", "503", retryable=True, status_code=503)
            return await super().send_alert(target, item)

    sender = FailingASender()
    # Round 1 (batch_size=50): A#1 fails -> enters 30s backoff; B#01 delivers IMMEDIATELY!
    r1 = await dispatch_recent_notification_alerts(factory, batch_size=50, sender=sender, now=t0)  # type: ignore[arg-type]
    assert r1 == 1
    assert [item.title for _, item in sender.alerts] == ["HealthyB #01"]
    assert sender.attempts_a == ["BacklogA #01"]

    # Round 2 (t0 + 10s, inside A's 30s backoff): new HealthyB #02 delivers, 0 wasted A attempts!
    with factory.sync_session() as s:
        _seed_opportunity_notification(
            s,
            user_id=user_b.id,
            radar_id=radar_b.id,
            source_id=src_b.id,
            artifact_id=art_b.id,
            snapshot_id=snap_b.id,
            title="HealthyB #02",
            created_at=t0 + timedelta(seconds=5),
            notification_id=UUID("00000000-0000-4000-f000-000000000002"),
        )
        s.commit()
    r2 = await dispatch_recent_notification_alerts(
        factory,  # type: ignore[arg-type]
        batch_size=50,
        sender=sender,
        now=t0 + timedelta(seconds=10),
    )
    assert r2 == 1
    assert len(sender.attempts_a) == 1
    assert [item.title for _, item in sender.alerts] == ["HealthyB #01", "HealthyB #02"]

    # Round 3 (t0 + 31s, still failing): A#1 retries and enters 60s exponential backoff!
    t_r3 = t0 + timedelta(seconds=31)
    r3 = await dispatch_recent_notification_alerts(factory, batch_size=50, sender=sender, now=t_r3)  # type: ignore[arg-type]
    assert r3 == 0
    assert sender.attempts_a == ["BacklogA #01", "BacklogA #01"]
    with factory.sync_session() as s:
        cfg_a = s.get(UserWebhookConfig, user_a.id)
        assert cfg_a is not None
        assert cfg_a.consecutive_alert_failures == 2
        assert _utc_norm(cfg_a.alert_backoff_until) == t_r3 + timedelta(seconds=60)

    # Round 4 (t_r3 + 30s, inside 60s backoff): still 0 wasted attempts for A.
    assert (
        await dispatch_recent_notification_alerts(
            factory,  # type: ignore[arg-type]
            batch_size=50,
            sender=sender,
            now=t_r3 + timedelta(seconds=30),
        )
        == 0
    )
    assert len(sender.attempts_a) == 2

    # Round 5 (after 60s backoff elapses & A recovers): all 50 of A deliver with 0 drops/dupes!
    sender.fail_a = False
    t_recover = t_r3 + timedelta(seconds=61)
    r5 = await dispatch_recent_notification_alerts(
        factory,  # type: ignore[arg-type]
        lookback_minutes=15,
        batch_size=50,
        sender=sender,
        now=t_recover,
    )
    assert r5 == 50
    delivered_a = [item.title for _, item in sender.alerts if item.title.startswith("BacklogA")]
    assert delivered_a == [f"BacklogA #{i:02d}" for i in range(1, 51)]
    assert (
        await dispatch_recent_notification_alerts(
            factory,  # type: ignore[arg-type]
            batch_size=50,
            sender=sender,
            now=t_recover + timedelta(minutes=1),
        )
        == 0
    )
    with factory.sync_session() as s:
        cfg_a = s.get(UserWebhookConfig, user_a.id)
        assert cfg_a is not None
        assert cfg_a.consecutive_alert_failures == 0
        assert cfg_a.alert_backoff_until is None
        assert cfg_a.last_error_code is None


async def test_sqlite_orm_p1c_out_of_order_commit_overlapping_dispatch_and_stale_claim() -> None:
    factory = _SqliteSessionFactory()
    t_base = datetime(2026, 11, 23, 9, 55, tzinfo=UTC)
    now = datetime(2026, 11, 23, 10, 0, tzinfo=UTC)
    with factory.sync_session() as s:
        user, radar, src, art, snap, _ = _seed_user_environment(s, email="p1c@example.com")
        # 1. N2 (newer timestamp T+5s) becomes visible and delivers FIRST.
        n2 = _seed_opportunity_notification(
            s,
            user_id=user.id,
            radar_id=radar.id,
            source_id=src.id,
            artifact_id=art.id,
            snapshot_id=snap.id,
            title="OutOfOrder N2",
            created_at=t_base + timedelta(seconds=5),
            notification_id=UUID("00000000-0000-4000-1111-000000000002"),
        )
        s.commit()

    sender = RecordingSender()
    assert (
        await dispatch_recent_notification_alerts(
            factory,  # type: ignore[arg-type]
            lookback_minutes=15,
            sender=sender,
            now=now,
        )
        == 1
    )
    assert [item.title for _, item in sender.alerts] == ["OutOfOrder N2"]

    # Now N1 (OLDER timestamp T!) commits after N2 was already delivered.
    with factory.sync_session() as s:
        n1 = _seed_opportunity_notification(
            s,
            user_id=user.id,
            radar_id=radar.id,
            source_id=src.id,
            artifact_id=art.id,
            snapshot_id=snap.id,
            title="OutOfOrder N1",
            created_at=t_base,
            notification_id=UUID("00000000-0000-4000-1111-000000000001"),
        )
        s.commit()

    assert (
        await dispatch_recent_notification_alerts(
            factory,  # type: ignore[arg-type]
            lookback_minutes=15,
            sender=sender,
            now=now + timedelta(minutes=30),
        )
        == 1
    )
    assert [item.title for _, item in sender.alerts] == ["OutOfOrder N2", "OutOfOrder N1"]
    assert n1.id != n2.id

    # 2. Overlapping concurrent dispatchers deliver 10 notifications exactly once (0 duplicates!).
    with factory.sync_session() as s:
        for idx in range(1, 11):
            _seed_opportunity_notification(
                s,
                user_id=user.id,
                radar_id=radar.id,
                source_id=src.id,
                artifact_id=art.id,
                snapshot_id=snap.id,
                title=f"Concurrent #{idx:02d}",
                created_at=now + timedelta(minutes=31, seconds=idx),
                notification_id=UUID(f"00000000-0000-4000-2222-{idx:012x}"),
            )
        s.commit()

    class SlowSender(RecordingSender):
        async def send_alert(self, target: WebhookTarget, item: AlertItem) -> WebhookDeliveryResult:
            await asyncio.sleep(0.01)
            return await super().send_alert(target, item)

    slow_sender = SlowSender()
    t_conc = now + timedelta(minutes=32)
    counts = await asyncio.gather(
        dispatch_recent_notification_alerts(factory, sender=slow_sender, now=t_conc),  # type: ignore[arg-type]
        dispatch_recent_notification_alerts(factory, sender=slow_sender, now=t_conc),  # type: ignore[arg-type]
        dispatch_recent_notification_alerts(factory, sender=slow_sender, now=t_conc),  # type: ignore[arg-type]
    )
    assert sum(counts) == 10
    conc_titles = [item.title for _, item in slow_sender.alerts]
    assert len(conc_titles) == 10 and len(set(conc_titles)) == 10

    # 3. Stale 'claimed' lease (> stale_claim_seconds) is reclaimed; fresh 'claimed' is preserved.
    t_stale = now + timedelta(minutes=45)
    with factory.sync_session() as s:
        s_stale = _seed_opportunity_notification(
            s,
            user_id=user.id,
            radar_id=radar.id,
            source_id=src.id,
            artifact_id=art.id,
            snapshot_id=snap.id,
            title="Stale Claimed Notice",
            created_at=t_stale - timedelta(minutes=10),
            notification_id=UUID("00000000-0000-4000-3333-000000000001"),
        )
        s_fresh = _seed_opportunity_notification(
            s,
            user_id=user.id,
            radar_id=radar.id,
            source_id=src.id,
            artifact_id=art.id,
            snapshot_id=snap.id,
            title="Fresh Claimed Notice",
            created_at=t_stale - timedelta(minutes=2),
            notification_id=UUID("00000000-0000-4000-3333-000000000002"),
        )
        s.add_all(
            [
                WebhookAlertDelivery(
                    notification_id=s_stale.id,
                    user_id=user.id,
                    status=DELIVERY_CLAIMED,
                    attempts=1,
                    claimed_at=t_stale - timedelta(seconds=400),
                ),
                WebhookAlertDelivery(
                    notification_id=s_fresh.id,
                    user_id=user.id,
                    status=DELIVERY_CLAIMED,
                    attempts=1,
                    claimed_at=t_stale - timedelta(seconds=60),
                ),
            ]
        )
        s.commit()

    reclaim_sender = RecordingSender()
    reclaimed_count = await dispatch_recent_notification_alerts(
        factory,  # type: ignore[arg-type]
        sender=reclaim_sender,
        now=t_stale,
        stale_claim_seconds=300,
    )
    assert reclaimed_count == 1
    assert [item.title for _, item in reclaim_sender.alerts] == ["Stale Claimed Notice"]
    with factory.sync_session() as s:
        row_stale = s.get(WebhookAlertDelivery, s_stale.id)
        row_fresh = s.get(WebhookAlertDelivery, s_fresh.id)
        assert row_stale is not None and row_fresh is not None
        assert row_stale.status == DELIVERY_DELIVERED and row_stale.attempts == 2
        assert row_fresh.status == DELIVERY_CLAIMED and row_fresh.attempts == 1
