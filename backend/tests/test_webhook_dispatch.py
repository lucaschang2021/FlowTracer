from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import structlog.testing
from celery.schedules import crontab

from app.models.entities import (
    Analysis,
    AnalysisStatus,
    Document,
    DocumentStatus,
    Notification,
    NotificationPriority,
    NotificationStatus,
    Recommendation,
)
from app.models.opportunity import OpportunityItem, OpportunityScore
from app.models.saas import UserWebhookConfig
from app.services.webhook_dispatch import (
    AlertCandidate,
    DigestDispatchSummary,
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
    write_session = FakeAsyncSession(events=events)
    factory = FakeSessionFactory([read_session, write_session])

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
    assert write_session.committed is True
    # Proof: read session exits BEFORE HTTP I/O; status write session opens AFTER HTTP I/O.
    assert events == [
        "session_enter",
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
                    [(opp_row[0].id, cfg1), (ana_row[0].id, cfg1)],
                    [opp_row],
                    [ana_row],
                ]
            ),
            FakeAsyncSession(),
            FakeAsyncSession(),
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
