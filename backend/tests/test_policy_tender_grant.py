"""Offline test suite for the bilingual (CN/EN) policy-tender-grant-v1 engine.

Covers bilingual classification, hard filter & eligibility rules, deterministic
weighted Decimal scoring and recommendation bands, read-only bilingual action
checklists, profile selection & evaluation service wiring, provider prompt
awareness, freelance-v1 backward compatibility, and domain purity invariants.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from pydantic import SecretStr

from app.core.config import Settings
from app.domains.opportunity_policy import (
    PAYLOAD_VERSION,
    POLICY_PROFILE_VERSION,
    PROFILE_VERSION,
    SCORE_VERSION,
    Dimensions,
    EvaluationOutput,
    OpportunityFacts,
    hard_filter,
    notification_qualified,
    overall_score,
    parse_evaluation,
    recommendation_for,
)
from app.domains.policy_tender_grant_policy import (
    POLICY_DISQUALIFIER_CODES,
    POLICY_PAYLOAD_VERSION,
    POLICY_SCORE_VERSION,
    PolicyScoreDimensions,
    PolicyTenderGrantFacts,
    PolicyTenderGrantProfile,
    build_policy_action_payload,
    classify_notice_type,
    detect_amendment_signals,
    detect_language,
    extract_eligibility_requirements,
    is_policy_evaluation_request,
    policy_dimensions_from_evaluation,
    policy_facts_from_opportunity,
    policy_hard_filter,
    policy_overall_from_evaluation,
    policy_overall_score,
    policy_profile_from_config,
    policy_recommendation_for,
    resolve_opportunity_profile,
    score_policy_facts,
)
from app.domains.provider_ports import (
    OpportunityEvaluationRequest,
    ProviderResponse,
    ProviderUsage,
)
from app.models.entities import Radar, RadarType, ResourceStatus, Source, SourceFamily, SourceType
from app.models.opportunity import OpportunityItem
from app.providers.opportunity import OpenAICompatibleOpportunityProvider
from app.services.opportunity_evaluation import evaluate_opportunity, select_evaluation_profile
from app.services.opportunity_payload import canonical_payload, payload_digest

NOW = datetime(2026, 10, 5, 12, 0, tzinfo=UTC)
REPO_ROOT = Path(__file__).resolve().parents[2]


def make_policy_facts(**overrides: Any) -> PolicyTenderGrantFacts:
    base: dict[str, Any] = {
        "title": "Horizon Europe AI Safety Research Grant Call for Proposals",
        "description": (
            "Funding opportunity supporting applied AI safety research across EU member states. "
            "Eligible applicants: SMEs and accredited research institutions."
        ),
        "source_url": "https://ec.europa.eu/info/funding-tenders/opportunities/ai-safety-2026",
        "platform": "ec.europa.eu",
        "issuing_agency": "European Commission",
        "region": "EU",
        "budget_min": Decimal("100000.00"),
        "budget_max": Decimal("500000.00"),
        "currency": "EUR",
        "deadline": NOW + timedelta(days=20),
        "published_at": NOW - timedelta(days=2),
        "eligibility_requirements": ("SMEs and research organizations established in EU",),
        "tags": ("ai", "grant", "horizon"),
    }
    base.update(overrides)
    return PolicyTenderGrantFacts(**base)


def make_cn_tender(**overrides: Any) -> PolicyTenderGrantFacts:
    base: dict[str, Any] = {
        "title": "北京市人工智能算力平台政府采购公开招标公告",
        "description": (
            "本项目面向符合条件的中小企业开展公开招标采购,预算金额为人民币200万元。"
            "投标人资格要求: 具备独立法人资格及软件开发资质。"
        ),
        "source_url": "https://www.ccgp-beijing.gov.cn/notice/2026-ai-tender",
        "platform": "ccgp-beijing.gov.cn",
        "issuing_agency": "北京市政务服务和数据管理局",
        "region": "CN-BJ",
        "budget_min": Decimal("1500000.00"),
        "budget_max": Decimal("2000000.00"),
        "currency": "CNY",
        "deadline": NOW + timedelta(days=15),
        "published_at": NOW - timedelta(days=1),
        "tags": ("政府采购", "人工智能"),
    }
    base.update(overrides)
    return PolicyTenderGrantFacts(**base)


class TestBilingualClassificationAndLanguage:
    def test_classifies_cn_and_en_policy_tender_grant_notices(self) -> None:
        cn_policy = make_policy_facts(
            title="2026年上海市中小企业数字化转型专项补贴政策实施办法",
            description="对符合条件的中小企业给予财政资助与专项资金补贴扶持。",
            tags=("政策", "补贴"),
        )
        en_policy = make_policy_facts(
            title="Clean Energy Tax Credit Subsidy Guideline 2026",
            description="National incentive regulation offering rebate and tax credit support.",
            tags=("policy",),
        )
        cn_grant = make_policy_facts(
            title="国家自然科学基金2026年度人工智能重点科研基金课题申报指南",
            description="支持高校及科技企业申报重点研发计划与项目资助。",
            tags=("科研基金",),
        )
        en_tender = make_policy_facts(
            title="UNGM Public Tender RFP: Cloud Analytics Procurement",
            description="Open solicitation and contract notice for international bidding.",
            tags=("procurement",),
        )
        generic = make_policy_facts(
            title="Annual Industry Summit Announcement",
            description="Community meetup with keynote talks.",
            tags=(),
        )
        assert classify_notice_type(cn_policy) == "policy"
        assert classify_notice_type(en_policy) == "policy"
        assert classify_notice_type(make_cn_tender()) == "tender"
        assert classify_notice_type(en_tender) == "tender"
        assert classify_notice_type(cn_grant) == "grant"
        assert classify_notice_type(make_policy_facts()) == "grant"
        assert classify_notice_type(generic) == "general"
        assert classify_notice_type(make_policy_facts(notice_type="POLICY")) == "policy"

    def test_detects_zh_en_and_bilingual_languages(self) -> None:
        assert detect_language("北京市政府采购招标公告", "预算金额为200万元人民币") == "zh"
        assert detect_language("Federal Research Grant", "Open to eligible SMEs.") == "en"
        assert (
            detect_language(
                "北京市人工智能专项补贴政策 AI Subsidy Notice",
                "Supports qualified SMEs in Beijing with cloud compute vouchers.",
            )
            == "bilingual"
        )


class TestPolicyHardFilter:
    def test_missing_core_fields_fail_with_insufficient_data(self) -> None:
        for field in ("title", "description", "source_url"):
            outcome = policy_hard_filter(make_policy_facts(**{field: "   "}), now=NOW)
            assert not outcome.passed
            assert outcome.disqualifiers == ("insufficient_data",)

    def test_missing_budget_and_deadline_allowed_by_default(self) -> None:
        policy_notice = make_policy_facts(
            budget_min=None, budget_max=None, currency=None, deadline=None
        )
        assert policy_hard_filter(policy_notice, now=NOW).passed

    def test_deadline_expiry_boundaries_and_naive_datetime(self) -> None:
        assert policy_hard_filter(
            make_policy_facts(deadline=NOW - timedelta(seconds=1)), now=NOW
        ).disqualifiers == ("deadline_expired",)
        assert policy_hard_filter(make_policy_facts(deadline=NOW), now=NOW).disqualifiers == (
            "deadline_expired",
        )
        assert policy_hard_filter(
            make_policy_facts(deadline=NOW + timedelta(seconds=1)), now=NOW
        ).passed
        naive_past = NOW.replace(tzinfo=None) - timedelta(hours=1)
        assert policy_hard_filter(
            make_policy_facts(deadline=naive_past), now=NOW
        ).disqualifiers == ("deadline_expired",)
        strict_deadline = PolicyTenderGrantProfile(require_deadline=True, min_days_to_deadline=5)
        assert policy_hard_filter(
            make_policy_facts(deadline=None), now=NOW, profile=strict_deadline
        ).disqualifiers == ("deadline_expired",)
        assert policy_hard_filter(
            make_policy_facts(deadline=NOW + timedelta(days=5)), now=NOW, profile=strict_deadline
        ).disqualifiers == ("deadline_expired",)
        assert policy_hard_filter(
            make_policy_facts(deadline=NOW + timedelta(days=5, seconds=1)),
            now=NOW,
            profile=strict_deadline,
        ).passed

    @pytest.mark.parametrize(
        ("title", "description"),
        [
            ("【废标公告】某智慧城市采购项目", "因有效投标人不足三家,本项目废标。"),
            ("某医疗设备政府采购终止公告", "采购人决定终止本次采购活动。"),
            ("2026年科创补贴项目申报通知", "该项目报名已结束,现停止受理。"),
            ("[Cancelled] Federal Cloud Procurement RFP", "Procurement solicitation."),
            ("[Withdrawn] Clean Tech Grant Call", "Notice details."),
            ("NIH Research Funding Opportunity", "This solicitation has been cancelled."),
            ("EU Innovation Grant", "Applications closed and no longer accepting proposals."),
        ],
    )
    def test_closed_cancelled_withdrawn_notices_disqualified(
        self, title: str, description: str
    ) -> None:
        outcome = policy_hard_filter(
            make_policy_facts(title=title, description=description), now=NOW
        )
        assert not outcome.passed
        assert outcome.disqualifiers == ("notice_closed_or_cancelled",)

    def test_non_closed_text_does_not_false_positive(self) -> None:
        notice = make_policy_facts(
            title="Municipal Innovation Grant 2026",
            description=(
                "Awarded funds may not be withdrawn before milestone review; "
                "closing date is next month."
            ),
        )
        assert policy_hard_filter(notice, now=NOW).passed

    @pytest.mark.parametrize(
        "description",
        [
            "提供围标串标及挂靠资质代办中标服务,保证包过。",
            "Guaranteed award via collusive bidding and bid rigging.",
            "Please wire transfer processing fees to our bank account.",
        ],
    )
    def test_prohibited_and_spam_content_disqualified(self, description: str) -> None:
        outcome = policy_hard_filter(make_policy_facts(description=description), now=NOW)
        assert not outcome.passed
        assert outcome.disqualifiers == ("prohibited_content",)

    def test_optional_currency_and_budget_filters(self) -> None:
        profile = PolicyTenderGrantProfile(
            currency_allowlist=("CNY", "EUR"),
            budget_min=Decimal("100000"),
            budget_max=Decimal("1000000"),
            require_budget=True,
        )
        assert policy_hard_filter(make_policy_facts(), now=NOW, profile=profile).passed
        assert policy_hard_filter(
            make_policy_facts(currency="USD"), now=NOW, profile=profile
        ).disqualifiers == ("currency_unsupported",)
        assert policy_hard_filter(make_policy_facts(currency="EURO"), now=NOW).disqualifiers == (
            "currency_unsupported",
        )
        assert policy_hard_filter(
            make_policy_facts(budget_min=Decimal("10000"), budget_max=Decimal("99999.99")),
            now=NOW,
            profile=profile,
        ).disqualifiers == ("budget_out_of_profile",)
        assert policy_hard_filter(
            make_policy_facts(budget_min=Decimal("1000000.01"), budget_max=Decimal("2000000")),
            now=NOW,
            profile=profile,
        ).disqualifiers == ("budget_out_of_profile",)
        assert policy_hard_filter(
            make_policy_facts(budget_min=Decimal("500"), budget_max=Decimal("100")), now=NOW
        ).disqualifiers == ("budget_out_of_profile",)
        assert policy_hard_filter(
            make_policy_facts(budget_min=None, budget_max=None, currency=None),
            now=NOW,
            profile=profile,
        ).disqualifiers == ("currency_unsupported", "budget_out_of_profile")

    def test_region_eligibility_and_notice_type_filters(self) -> None:
        cn_profile = PolicyTenderGrantProfile(
            region_allowlist=("CN",),
            required_eligibility_keywords=("SME", "中小企业"),
            allowed_notice_types=("tender", "grant"),
        )
        assert policy_hard_filter(make_cn_tender(), now=NOW, profile=cn_profile).passed
        # Explicit US region rejected even if text mentions China.
        us_notice = make_policy_facts(
            region="US", description="US grant mentioning China research collaboration for SMEs."
        )
        assert policy_hard_filter(us_notice, now=NOW, profile=cn_profile).disqualifiers == (
            "region_out_of_profile",
        )
        # Bare 2-letter ASCII "us" in body text must NOT falsely match region_allowlist=("US",).
        contact_us = make_policy_facts(
            region=None,
            issuing_agency="Global Foundation",
            title="International Innovation Call",
            description="Contact us for submission guidelines.",
        )
        assert policy_hard_filter(
            contact_us, now=NOW, profile=PolicyTenderGrantProfile(region_allowlist=("US",))
        ).disqualifiers == ("region_out_of_profile",)
        # require_all_eligibility_keywords enforces all terms.
        all_elig = PolicyTenderGrantProfile(
            required_eligibility_keywords=("中小企业", "高新技术企业"),
            require_all_eligibility_keywords=True,
        )
        assert policy_hard_filter(make_cn_tender(), now=NOW, profile=all_elig).disqualifiers == (
            "eligibility_mismatch",
        )
        assert policy_hard_filter(
            make_cn_tender(eligibility_requirements=("中小企业", "高新技术企业")),
            now=NOW,
            profile=all_elig,
        ).passed
        # Notice type filter rejects policy notices when only tender/grant allowed.
        policy_only = make_policy_facts(
            title="北京市中小企业补贴政策管理办法",
            description="财政补贴扶持中小企业。",
            region="CN",
            tags=("政策",),
        )
        assert policy_hard_filter(policy_only, now=NOW, profile=cn_profile).disqualifiers == (
            "notice_type_unsupported",
        )

    def test_multiple_disqualifiers_follow_canonical_order(self) -> None:
        strict = PolicyTenderGrantProfile(
            currency_allowlist=("EUR",),
            budget_min=Decimal("100000"),
            region_allowlist=("EU",),
            required_eligibility_keywords=("university",),
            allowed_notice_types=("grant",),
        )
        bad = make_cn_tender(
            title="【废标公告】某设备采购",
            description="含围标行为的采购公告,预算仅5万元。",
            deadline=NOW - timedelta(days=1),
            budget_min=Decimal("10000"),
            budget_max=Decimal("50000"),
            currency="USD",
            region="CN-BJ",
        )
        outcome = policy_hard_filter(bad, now=NOW, profile=strict)
        assert not outcome.passed
        assert outcome.disqualifiers == (
            "deadline_expired",
            "notice_closed_or_cancelled",
            "prohibited_content",
            "currency_unsupported",
            "budget_out_of_profile",
            "region_out_of_profile",
            "eligibility_mismatch",
            "notice_type_unsupported",
        )
        assert set(outcome.disqualifiers).issubset(POLICY_DISQUALIFIER_CODES)


class TestPolicyWeightedScoring:
    def test_weighted_formula_bounds_and_round_half_up(self) -> None:
        assert policy_overall_score(PolicyScoreDimensions(100, 100, 100, 100)) == Decimal("100.00")
        assert policy_overall_score(PolicyScoreDimensions(0, 0, 0, 0)) == Decimal("0.00")
        # 85*0.35 + 77*0.25 + 63*0.20 + 91*0.20 = 29.75 + 19.25 + 12.60 + 18.20 = 79.80
        assert policy_overall_score(PolicyScoreDimensions(85, 77, 63, 91)) == Decimal("79.80")
        # 81*0.35 + 81*0.25 + 81*0.20 + 81*0.20 = 81.00
        assert policy_overall_score(PolicyScoreDimensions(81, 81, 81, 81)) == Decimal("81.00")
        for bad in (-1, 101, True, 80.5, "80"):
            with pytest.raises(ValueError, match="between 0 and 100"):
                policy_overall_score(PolicyScoreDimensions(bad, 50, 50, 50))  # type: ignore[arg-type]

    def test_recommendation_bands_match_opportunity_recommendations(self) -> None:
        assert policy_recommendation_for(Decimal("100.00")) == "act_now"
        assert policy_recommendation_for(Decimal("85.00")) == "act_now"
        assert policy_recommendation_for(Decimal("84.99")) == "review"
        assert policy_recommendation_for(Decimal("70.00")) == "review"
        assert policy_recommendation_for(Decimal("69.99")) == "watch"
        assert policy_recommendation_for(Decimal("50.00")) == "watch"
        assert policy_recommendation_for(Decimal("49.99")) == "dismiss"
        assert policy_recommendation_for(Decimal("0.00")) == "dismiss"

    def test_evaluation_dimensions_mapping_and_deterministic_roundtrip(self) -> None:
        best = Dimensions(100, 100, 100, 100, 100, 0, 0, 0)
        worst = Dimensions(0, 0, 0, 0, 0, 100, 100, 100)
        assert policy_overall_from_evaluation(best) == Decimal("100.00")
        assert policy_overall_from_evaluation(worst) == Decimal("0.00")
        # Odd sum (completion_probability=81, 100-ambiguity=80 -> 80.5 -> ROUND_HALF_UP -> 81)
        mapped = policy_dimensions_from_evaluation(Dimensions(90, 80, 81, 70, 85, 30, 20, 15))
        assert mapped == PolicyScoreDimensions(90, 80, 85, 81)
        assert policy_overall_from_evaluation(
            Dimensions(90, 80, 81, 70, 85, 30, 20, 15)
        ) == Decimal("84.70")

        scored_cn = score_policy_facts(
            make_cn_tender(), now=NOW, radar_keywords=("人工智能", "政府采购")
        )
        assert scored_cn.hard_filter.passed
        assert scored_cn.overall_score is not None
        assert Decimal("85.00") <= scored_cn.overall_score <= Decimal("100.00")
        assert scored_cn.recommendation == "act_now"
        assert scored_cn.dimensions is not None
        assert (
            policy_dimensions_from_evaluation(scored_cn.dimensions) == scored_cn.policy_dimensions
        )

        failed = score_policy_facts(make_cn_tender(deadline=NOW - timedelta(days=1)), now=NOW)
        assert not failed.hard_filter.passed
        assert failed.overall_score is None
        assert failed.dimensions is None
        assert failed.recommendation == "dismiss"


class TestPolicyActionPayload:
    def test_read_only_bilingual_payload_with_amendment_and_digest(self) -> None:
        cn_amend = make_cn_tender(
            title="【更正公告】北京市人工智能算力平台政府采购招标延期公告",
            description=(
                "原采购公告截止时间顺延。申报条件: 须为注册满两年的中小企业\uff1b"
                "投标人资格要求: 具备ISO27001认证。"
            ),
            eligibility_requirements=(),
        )
        is_amend, signals = detect_amendment_signals(cn_amend)
        assert is_amend is True
        assert "更正公告" in signals and "延期公告" in signals
        extracted = extract_eligibility_requirements(cn_amend)
        assert len(extracted) == 2

        dims = Dimensions(92, 88, 86, 84, 90, 25, 14, 15)
        evaluation = EvaluationOutput(
            dimensions=dims, reason="High-fit municipal AI tender with amendment.", missing=()
        )
        overall = policy_overall_from_evaluation(dims)
        rec = policy_recommendation_for(overall)
        opp_id, radar_id = uuid4(), uuid4()
        payload = build_policy_action_payload(
            facts=cn_amend,
            evaluation=evaluation,
            overall=overall,
            recommendation=rec,
            opportunity_id=opp_id,
            radar_id=radar_id,
            now=NOW,
        )
        assert payload["payload_version"] == POLICY_PAYLOAD_VERSION
        assert payload["read_only"] is True
        assert payload["execution_mode"] == "read_only_checklist"
        assert payload["requires_human_approval"] is True
        assert payload["issuing_agency"] == "北京市政务服务和数据管理局"
        assert payload["region"] == "CN-BJ"
        assert payload["deadline"] == cn_amend.deadline.isoformat() if cn_amend.deadline else False
        assert payload["budget"]["currency"] == "CNY"
        assert payload["budget"]["display"] == "CNY 1500000.00 - 2000000.00"
        assert payload["key_eligibility_requirements"] == list(extracted)
        assert payload["amendment"]["is_amendment"] is True
        assert payload["amendment"]["flag_label"]["zh"] == "变更/更正公告"
        assert payload["source_url"] == cn_amend.source_url
        assert payload["recommended_action"] == rec
        assert payload["context"]["profile_version"] == POLICY_PROFILE_VERSION
        assert payload["context"]["score_version"] == POLICY_SCORE_VERSION
        assert len(payload["checklist"]) == 6
        assert all(
            item["read_only"] is True and item["en"] and item["zh"] for item in payload["checklist"]
        )
        assert any(
            item["id"] == "check_amendment_status" and item["priority"] == "high"
            for item in payload["checklist"]
        )
        canonical, digest = payload_digest(payload)
        assert canonical == canonical_payload(payload)
        assert digest == hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        # Deterministic replay yields identical digest.
        _, digest2 = payload_digest(
            build_policy_action_payload(
                facts=cn_amend,
                evaluation=evaluation,
                overall=overall,
                recommendation=rec,
                opportunity_id=opp_id,
                radar_id=radar_id,
                now=NOW,
            )
        )
        assert digest == digest2

    def test_en_amendment_and_explicit_false_override(self) -> None:
        en_amend = make_policy_facts(title="Corrigendum: EU Grant Deadline Extended")
        assert detect_amendment_signals(en_amend)[0] is True
        suppressed = make_policy_facts(
            title="Corrigendum: EU Grant Deadline Extended", is_amendment=False
        )
        assert detect_amendment_signals(suppressed) == (False, ())


class TestProfileSelectionAndWiring:
    def test_resolve_opportunity_profile_matrix(self) -> None:
        # Default stays freelance-v1 for all existing opportunity fixtures.
        assert resolve_opportunity_profile() == PROFILE_VERSION
        assert resolve_opportunity_profile(source_family="opportunity") == PROFILE_VERSION
        assert resolve_opportunity_profile(source_family="policy") == PROFILE_VERSION
        # Enabled policy source or explicit profile selects policy-tender-grant-v1.
        assert (
            resolve_opportunity_profile(source_family="policy", policy_profile_enabled=True)
            == POLICY_PROFILE_VERSION
        )
        assert (
            resolve_opportunity_profile(
                source_family="policy", source_config={"policy_profile_enabled": True}
            )
            == POLICY_PROFILE_VERSION
        )
        assert (
            resolve_opportunity_profile(source_family="policy", radar_type="policy")
            == POLICY_PROFILE_VERSION
        )
        assert (
            resolve_opportunity_profile(
                source_family="policy",
                radar_type="policy",
                source_config={"policy_profile_enabled": False},
            )
            == PROFILE_VERSION
        )
        assert (
            resolve_opportunity_profile(
                source_config={"opportunity_profile": POLICY_PROFILE_VERSION}
            )
            == POLICY_PROFILE_VERSION
        )
        assert (
            resolve_opportunity_profile(
                source_family="policy",
                policy_profile_enabled=True,
                source_config={"opportunity_profile": PROFILE_VERSION},
            )
            == PROFILE_VERSION
        )
        assert (
            resolve_opportunity_profile(radar_categories=["profile:policy-tender-grant-v1"])
            == POLICY_PROFILE_VERSION
        )
        assert (
            resolve_opportunity_profile(item_profile_version=POLICY_PROFILE_VERSION)
            == POLICY_PROFILE_VERSION
        )

    def test_policy_profile_from_config_parses_and_handles_malformed_values(self) -> None:
        parsed = policy_profile_from_config(
            {
                "policy_profile": {
                    "currency_allowlist": ["cny", "EUR", "INVALID", "123"],
                    "budget_min": "50000",
                    "budget_max": 500000,
                    "require_budget": True,
                    "region_allowlist": ["CN", "EU"],
                    "required_eligibility_keywords": ["SME", "中小企业"],
                    "require_all_eligibility_keywords": True,
                    "require_deadline": True,
                    "min_days_to_deadline": 7,
                    "allowed_notice_types": ["grant", "invalid"],
                    "default_language": "zh",
                }
            }
        )
        assert parsed.currency_allowlist == ("CNY", "EUR")
        assert parsed.budget_min == Decimal("50000.00")
        assert parsed.budget_max == Decimal("500000.00")
        assert parsed.require_budget is True
        assert parsed.region_allowlist == ("CN", "EU")
        assert parsed.required_eligibility_keywords == ("SME", "中小企业")
        assert parsed.require_all_eligibility_keywords is True
        assert parsed.require_deadline is True
        assert parsed.min_days_to_deadline == 7
        assert parsed.allowed_notice_types == ("grant",)
        assert parsed.default_language == "zh"

        malformed = policy_profile_from_config(
            {
                "policy_profile": {
                    "budget_min": "not-a-number",
                    "budget_max": True,
                    "min_days_to_deadline": True,
                    "default_language": "fr",
                }
            }
        )
        assert malformed.budget_min is None
        assert malformed.budget_max is None
        assert malformed.min_days_to_deadline == 0
        assert malformed.default_language == "bilingual"

    def test_select_evaluation_profile_with_orm_entities(self) -> None:
        uid, sid, aid, snap_id = uuid4(), uuid4(), uuid4(), uuid4()
        item = OpportunityItem(
            id=uuid4(),
            user_id=uid,
            source_id=sid,
            artifact_id=aid,
            snapshot_id=snap_id,
            profile_version=PROFILE_VERSION,
            title="EU AI Grant",
            description="Funding opportunity for SMEs.",
            source_url="https://ec.europa.eu/grant-1",
            skills=[],
            client_metadata={"issuing_agency": "European Commission", "region": "EU"},
            status="active",
        )
        opp_radar = Radar(
            id=uuid4(),
            user_id=uid,
            name="Freelance",
            goal="Short gigs",
            radar_type=RadarType.OPPORTUNITY,
            categories=[],
            keywords=["react"],
            status=ResourceStatus.ACTIVE,
            notification_threshold=75,
        )
        opp_source = Source(
            id=sid,
            user_id=uid,
            name="Jobs",
            source_type=SourceType.URL,
            url="https://jobs.example.com",
            normalized_url="https://jobs.example.com",
            source_family=SourceFamily.OPPORTUNITY,
            config={},
        )
        assert select_evaluation_profile(item, opp_radar, opp_source)[0] == PROFILE_VERSION

        policy_source = Source(
            id=sid,
            user_id=uid,
            name="EU Tenders",
            source_type=SourceType.RSS,
            url="https://ec.europa.eu/rss",
            normalized_url="https://ec.europa.eu/rss",
            source_family=SourceFamily.POLICY,
            config={"policy_profile": {"region_allowlist": ["EU"]}},
        )
        policy_radar = Radar(
            id=uuid4(),
            user_id=uid,
            name="EU Policy",
            goal="Track EU grants and tenders",
            radar_type=RadarType.POLICY,
            categories=[],
            keywords=["grant"],
            status=ResourceStatus.ACTIVE,
            notification_threshold=75,
        )
        ver, prof = select_evaluation_profile(item, policy_radar, policy_source)
        assert ver == POLICY_PROFILE_VERSION
        assert prof.region_allowlist == ("EU",)

        adapted = policy_facts_from_opportunity(
            OpportunityFacts(
                title=item.title, description=item.description, source_url=item.source_url
            ),
            item.client_metadata,
        )
        assert adapted.issuing_agency == "European Commission"
        assert adapted.region == "EU"

    @pytest.mark.asyncio
    async def test_evaluate_opportunity_offline_policy_and_freelance_paths(self) -> None:
        from sqlalchemy.engine import CursorResult

        class FakeCursor(CursorResult):  # type: ignore[type-arg]
            def __init__(self, count: int) -> None:
                self._rowcount = count

            @property
            def rowcount(self) -> int:
                return self._rowcount

        class FakeExecuteResult:
            def __init__(self, row: Any) -> None:
                self._row = row

            def one_or_none(self) -> Any:
                return self._row

        class FakeSession:
            def __init__(self, state: dict[str, Any]) -> None:
                self._state = state

            async def __aenter__(self) -> FakeSession:
                return self

            async def __aexit__(self, *args: Any) -> None:
                return None

            async def scalar(self, stmt: Any) -> Any:
                sql = str(stmt)
                if "count(" in sql.lower():
                    return 0
                return 0

            async def execute(self, stmt: Any) -> Any:
                sql = str(stmt)
                if sql.lstrip().upper().startswith("SELECT"):
                    return FakeExecuteResult(
                        (self._state["item"], self._state["radar"], self._state["source"])
                    )
                params = stmt.compile().params
                table_name = getattr(getattr(stmt, "table", None), "name", "unknown")
                self._state["inserts"].append((table_name, dict(params)))
                return FakeCursor(1)

            def add(self, obj: Any) -> None:
                self._state["added"].append(obj)

            async def get(self, model: type[Any], key: UUID) -> Any:
                if model is OpportunityItem and key == self._state["item"].id:
                    return self._state["item"]
                if model is Radar and key == self._state["radar"].id:
                    return self._state["radar"]
                return None

            async def commit(self) -> None:
                return None

            async def rollback(self) -> None:
                return None

        class StubProvider:
            name = "stub"
            model = "stub-v1"

            def __init__(self, dims: dict[str, Any]) -> None:
                self.dims = dims
                self.calls = 0

            async def evaluate(
                self, request: OpportunityEvaluationRequest, *, repair_error: str | None = None
            ) -> ProviderResponse:
                del request, repair_error
                self.calls += 1
                return ProviderResponse(json.dumps(self.dims), ProviderUsage(10, 20, 30))

        good_dims = {
            "fit": 92,
            "expected_value": 88,
            "completion_probability": 90,
            "effort_efficiency": 85,
            "time_to_delivery": 86,
            "competition": 20,
            "ambiguity": 10,
            "risk": 15,
            "reason": "Strong policy grant fit.",
        }

        def build_state(
            *,
            source_family: SourceFamily,
            radar_type: RadarType,
            budget_max: Decimal,
            currency: str,
            deadline: datetime,
            source_config: dict[str, Any],
            metadata: dict[str, Any],
        ) -> dict[str, Any]:
            uid, sid = uuid4(), uuid4()
            item = OpportunityItem(
                id=uuid4(),
                user_id=uid,
                source_id=sid,
                artifact_id=uuid4(),
                snapshot_id=uuid4(),
                profile_version=PROFILE_VERSION,
                title="2026 Municipal AI Grant / 北京市人工智能科研基金申报指南",
                platform="beijing.gov.cn",
                description="Research funding grant for SMEs in AI safety. 申报条件: 中小企业。",
                budget_min=Decimal("50.00") if currency == "USD" else Decimal("500000.00"),
                budget_max=budget_max,
                currency=currency,
                skills=["AI"],
                deadline=deadline,
                published_at=NOW,
                estimated_effort_hours=Decimal("4.00"),
                delivery_type="one_off",
                client_metadata=metadata,
                source_url="https://beijing.gov.cn/grant-2026",
                status="active",
            )
            radar = Radar(
                id=uuid4(),
                user_id=uid,
                name="Policy Grant Radar",
                goal="Track CN/EN grants and tenders",
                radar_type=radar_type,
                categories=[],
                keywords=["AI", "grant"],
                status=ResourceStatus.ACTIVE,
                notification_threshold=75,
            )
            source = Source(
                id=sid,
                user_id=uid,
                name="Gov Portal",
                source_type=SourceType.RSS,
                url="https://beijing.gov.cn/rss",
                normalized_url="https://beijing.gov.cn/rss",
                source_family=source_family,
                config=source_config,
            )
            return {"item": item, "radar": radar, "source": source, "inserts": [], "added": []}

        # 1. Policy path: active grant passes policy filter (CNY 500k+) & emits policy payload.
        pol_state = build_state(
            source_family=SourceFamily.POLICY,
            radar_type=RadarType.POLICY,
            budget_max=Decimal("1000000.00"),
            currency="CNY",
            deadline=NOW + timedelta(days=15),
            source_config={"policy_profile": {"region_allowlist": ["CN"]}},
            metadata={"issuing_agency": "北京市科委", "region": "CN-BJ"},
        )
        pol_provider = StubProvider(good_dims)
        pol_out = await evaluate_opportunity(
            lambda: FakeSession(pol_state),  # type: ignore[arg-type]
            opportunity_id=pol_state["item"].id,
            radar_id=pol_state["radar"].id,
            provider=pol_provider,
            settings=Settings(),
            now=NOW,
        )
        assert pol_out == "scored"
        assert pol_provider.calls == 1
        tables = {name: params for name, params in pol_state["inserts"]}
        assert tables["opportunity_scores"]["score_version"] == POLICY_SCORE_VERSION
        assert tables["opportunity_scores"]["overall_score"] == Decimal("89.40")
        assert tables["opportunity_scores"]["recommendation"] == "act_now"
        assert tables["opportunity_action_payloads"]["payload_version"] == POLICY_PAYLOAD_VERSION
        assert tables["opportunity_action_payloads"]["payload"]["read_only"] is True
        assert tables["opportunity_action_payloads"]["payload"]["issuing_agency"] == "北京市科委"
        assert "notifications" in tables

        # 2. Policy path (expired deadline): dismissed without calling provider.
        exp_state = build_state(
            source_family=SourceFamily.POLICY,
            radar_type=RadarType.OPPORTUNITY,
            budget_max=Decimal("1000000.00"),
            currency="CNY",
            deadline=NOW - timedelta(hours=1),
            source_config={"policy_profile_enabled": True},
            metadata={"issuing_agency": "北京市科委", "region": "CN-BJ"},
        )
        exp_provider = StubProvider(good_dims)
        exp_out = await evaluate_opportunity(
            lambda: FakeSession(exp_state),  # type: ignore[arg-type]
            opportunity_id=exp_state["item"].id,
            radar_id=exp_state["radar"].id,
            provider=exp_provider,
            settings=Settings(),
            now=NOW,
        )
        assert exp_out == "dismissed"
        assert exp_provider.calls == 0
        exp_score = dict(exp_state["inserts"])["opportunity_scores"]
        assert exp_score["score_version"] == POLICY_SCORE_VERSION
        assert exp_score["disqualifiers"] == ["deadline_expired"]
        assert exp_score["recommendation"] == "dismiss"

        # 3. Freelance-v1 default path remains 100% backward compatible.
        fl_state = build_state(
            source_family=SourceFamily.OPPORTUNITY,
            radar_type=RadarType.OPPORTUNITY,
            budget_max=Decimal("60.00"),
            currency="USD",
            deadline=NOW + timedelta(days=1),
            source_config={},
            metadata={"required_meetings": 1},
        )
        fl_provider = StubProvider(good_dims)
        fl_out = await evaluate_opportunity(
            lambda: FakeSession(fl_state),  # type: ignore[arg-type]
            opportunity_id=fl_state["item"].id,
            radar_id=fl_state["radar"].id,
            provider=fl_provider,
            settings=Settings(),
            now=NOW,
        )
        assert fl_out == "scored"
        fl_tables = {name: params for name, params in fl_state["inserts"]}
        assert fl_tables["opportunity_scores"]["score_version"] == SCORE_VERSION
        assert fl_tables["opportunity_action_payloads"]["payload_version"] == PAYLOAD_VERSION

    @pytest.mark.asyncio
    async def test_openai_provider_policy_prompt_awareness_and_no_secret_leak(self) -> None:
        class OneChunk(httpx.AsyncByteStream):
            def __init__(self, data: bytes) -> None:
                self.data = data

            async def __aiter__(self) -> Any:
                yield self.data

            async def aclose(self) -> None:
                return None

        captured: list[dict[str, Any]] = []
        valid = {
            "fit": 88,
            "expected_value": 85,
            "completion_probability": 82,
            "effort_efficiency": 80,
            "time_to_delivery": 84,
            "competition": 25,
            "ambiguity": 18,
            "risk": 15,
            "reason": "Relevant grant call.",
        }

        def handler(req: httpx.Request) -> httpx.Response:
            captured.append(json.loads(req.content.decode("utf-8")))
            envelope = {
                "choices": [{"message": {"content": json.dumps(valid)}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 12, "total_tokens": 22},
            }
            return httpx.Response(200, stream=OneChunk(json.dumps(envelope).encode("utf-8")))

        settings = Settings().model_copy(
            update={
                "ai_provider": "openai_compatible",
                "ai_base_url": "https://analysis.example.test/v1",
                "ai_api_key": SecretStr("super-secret-policy-key"),
            }
        )
        policy_req = OpportunityEvaluationRequest(
            title="EU Horizon Grant",
            description="Applied AI grant",
            platform="ec.europa.eu",
            budget_min=Decimal("100000"),
            budget_max=Decimal("500000"),
            currency="EUR",
            skills=("AI",),
            deadline=NOW + timedelta(days=20),
            published_at=NOW,
            estimated_effort_hours=None,
            delivery_type=None,
            radar_name="EU Grants & Tenders",
            radar_goal="Monitor government grants and procurement notices",
            radar_keywords=("grant", "tender"),
        )
        freelance_req = OpportunityEvaluationRequest(
            title="Landing page fix",
            description="Small CSS fix",
            platform="jobs.example.com",
            budget_min=Decimal("40"),
            budget_max=Decimal("60"),
            currency="USD",
            skills=("CSS",),
            deadline=NOW + timedelta(days=1),
            published_at=NOW,
            estimated_effort_hours=Decimal("3"),
            delivery_type="one_off",
            radar_name="Freelance",
            radar_goal="Short frontend gigs",
            radar_keywords=("css",),
        )
        assert is_policy_evaluation_request(
            radar_name=policy_req.radar_name,
            radar_goal=policy_req.radar_goal,
            radar_keywords=policy_req.radar_keywords,
        )
        assert not is_policy_evaluation_request(
            radar_name=freelance_req.radar_name,
            radar_goal=freelance_req.radar_goal,
            radar_keywords=freelance_req.radar_keywords,
        )
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            provider = OpenAICompatibleOpportunityProvider(settings, client)
            await provider.evaluate(policy_req)
            await provider.evaluate(freelance_req)
        policy_sys = captured[0]["messages"][0]["content"]
        freelance_sys = captured[1]["messages"][0]["content"]
        assert "bilingual (CN/EN) policy, public tender, or grant notice" in policy_sys
        assert "bilingual" not in freelance_sys
        for body in captured:
            raw = json.dumps(body)
            assert "super-secret-policy-key" not in raw
            assert "authorization" not in raw.casefold()


class TestBackwardCompatibilityAndPurity:
    def test_freelance_v1_policy_behavior_is_unchanged(self) -> None:
        gig = OpportunityFacts(
            title="Landing page refresh",
            description="Build a small landing page with React.",
            source_url="https://jobs.example.com/gig-1",
            platform="jobs.example.com",
            budget_min=Decimal("50.00"),
            budget_max=Decimal("60.00"),
            currency="USD",
            skills=("React",),
            deadline=NOW + timedelta(days=1),
            published_at=NOW,
            estimated_effort_hours=Decimal("4.00"),
            delivery_type="one_off",
            required_meetings=1,
            maintenance_required=False,
        )
        assert hard_filter(gig).passed
        assert hard_filter(
            OpportunityFacts(
                title=gig.title,
                description=gig.description,
                source_url=gig.source_url,
                currency="EUR",
                budget_min=Decimal("50"),
            )
        ).disqualifiers == ("currency_unsupported",)
        dims = Dimensions(90, 88, 86, 84, 82, 20, 15, 10)
        assert overall_score(dims) == Decimal("86.55")
        assert recommendation_for(Decimal("86.55")) == "act_now"
        parsed = parse_evaluation(
            {
                "fit": 90,
                "expected_value": 88,
                "completion_probability": 86,
                "effort_efficiency": 84,
                "time_to_delivery": 82,
                "competition": 20,
                "ambiguity": 15,
                "risk": 10,
                "reason": "Strong fit.",
            }
        )
        assert parsed.dimensions == dims
        assert notification_qualified(
            hard_filter_passed=True,
            overall=Decimal("86.55"),
            risk=10,
            ambiguity=15,
            opportunity_status="active",
            deadline=NOW + timedelta(days=1),
            radar_threshold=75,
            now=NOW,
        )

    def test_owned_modules_satisfy_architecture_gate_with_zero_findings(self) -> None:
        from architecture_gate.gate import SourceModule, load_contract, scan_modules

        contract = load_contract(REPO_ROOT / "ARCHITECTURE.toml")
        owned_paths = (
            "backend/app/domains/policy_tender_grant_policy.py",
            "backend/app/domains/opportunity_policy.py",
            "backend/app/services/opportunity_evaluation.py",
            "backend/app/services/opportunity_ingest.py",
            "backend/app/services/opportunity_facts.py",
            "backend/app/services/pdf_parser.py",
            "backend/app/services/acquisition_parsers.py",
            "backend/app/providers/opportunity.py",
        )
        modules = [
            SourceModule(rel, (REPO_ROOT / rel).read_text(encoding="utf-8")) for rel in owned_paths
        ]
        findings, metrics = scan_modules(modules, contract)
        assert findings == []
        assert all(metric.lines < 600 for metric in metrics)
        assert all(lines < 80 for metric in metrics for _name, lines in metric.functions)


class TestWave2IngestFactsAndProviderHardening:
    def test_bilingual_deadline_and_budget_and_metadata_extraction(self) -> None:
        from app.services.acquisition_types import RawCandidate
        from app.services.opportunity_facts import (
            extract_bilingual_budget,
            extract_bilingual_deadline,
            extract_opportunity_facts,
        )

        # CN/EN deadlines
        assert extract_bilingual_deadline("申报截止时间\uff1a2026年12月31日") == datetime(
            2026, 12, 31, 23, 59, 59, tzinfo=UTC
        )
        assert extract_bilingual_deadline("截止时间: 2026-12-31 17:30") == datetime(
            2026, 12, 31, 17, 30, 0, tzinfo=UTC
        )
        assert extract_bilingual_deadline("请于2026年11月15日前提交申请材料") == datetime(
            2026, 11, 15, 23, 59, 59, tzinfo=UTC
        )
        assert extract_bilingual_deadline("Deadline: Dec 31, 2026") == datetime(
            2026, 12, 31, 23, 59, 59, tzinfo=UTC
        )
        assert extract_bilingual_deadline("Closing Date: 15 November 2026") == datetime(
            2026, 11, 15, 23, 59, 59, tzinfo=UTC
        )
        assert extract_bilingual_deadline("Valid through: 2026-10-30") == datetime(
            2026, 10, 30, 23, 59, 59, tzinfo=UTC
        )
        assert extract_bilingual_deadline("Deadline: 2026-02-31") is None

        # CN/EN budgets
        assert extract_bilingual_budget("采购预算500万元") == (
            Decimal("5000000.00"),
            Decimal("5000000.00"),
            "CNY",
        )
        assert extract_bilingual_budget("最高资助200万元") == (None, Decimal("2000000.00"), "CNY")
        assert extract_bilingual_budget("资助额度100-500万元") == (
            Decimal("1000000.00"),
            Decimal("5000000.00"),
            "CNY",
        )
        assert extract_bilingual_budget("项目金额 ¥1,200,000") == (
            Decimal("1200000.00"),
            Decimal("1200000.00"),
            "CNY",
        )
        assert extract_bilingual_budget("Grant award USD 250,000") == (
            Decimal("250000.00"),
            Decimal("250000.00"),
            "USD",
        )
        assert extract_bilingual_budget("Funding ceiling EUR 1.5M") == (
            Decimal("1500000.00"),
            Decimal("1500000.00"),
            "EUR",
        )
        assert extract_bilingual_budget("up to $500K for SMEs") == (
            None,
            Decimal("500000.00"),
            "USD",
        )
        # Non-monetary population count must NOT false-match as CNY budget.
        assert extract_bilingual_budget("覆盖服务人口500万居民") == (None, None, None)

        # Full candidate extraction preserves metadata + bilingual fields.
        cand = RawCandidate(
            external_id="cn-policy-1",
            canonical_url="https://www.ccgp.gov.cn/notice/ai-2026",
            raw_text=(
                "采购人\uff1a北京市科技委员会\n"
                "适用地区: CN-BJ\n"
                "采购预算: 500万元\n"
                "截止时间\uff1a2026-12-31\n"
                "资格要求: 面向中小企业和高新技术企业开放。"
            ),
            content_type="text/html; charset=utf-8",
            title="北京市人工智能算力平台政府采购公告",
        )
        extracted = extract_opportunity_facts(cand, None, profile_version=POLICY_PROFILE_VERSION)
        assert extracted is not None
        assert extracted.facts.currency == "CNY"
        assert extracted.facts.budget_max == Decimal("5000000.00")
        assert extracted.facts.deadline == datetime(2026, 12, 31, 23, 59, 59, tzinfo=UTC)
        assert extracted.client_metadata["issuing_agency"] == "北京市科技委员会"
        assert extracted.client_metadata["region"] == "CN-BJ"
        assert "中小企业" in extracted.client_metadata["eligibility_keywords"]
        assert "高新技术企业" in extracted.client_metadata["eligibility_keywords"]

    @pytest.mark.asyncio
    async def test_opportunity_ingest_admits_policy_sources_with_dynamic_profile_version(
        self,
    ) -> None:
        from sqlalchemy.engine import CursorResult

        from app.services.acquisition_types import RawCandidate
        from app.services.change_tracking import EvidenceResult, EvidenceWrite
        from app.services.opportunity_ingest import (
            profile_version_for_source,
            record_opportunity_items,
        )

        class FakeCursor(CursorResult):  # type: ignore[type-arg]
            def __init__(self, count: int) -> None:
                self._rowcount = count

            @property
            def rowcount(self) -> int:
                return self._rowcount

        class FakeIngestSession:
            def __init__(self) -> None:
                self.inserts: list[dict[str, Any]] = []

            async def get(self, _model: type[Any], _key: Any) -> Any:
                return None

            async def execute(self, stmt: Any) -> Any:
                self.inserts.append(dict(stmt.compile().params))
                return FakeCursor(1)

        uid = uuid4()
        policy_src = Source(
            id=uuid4(),
            user_id=uid,
            name="Gov Policy RSS",
            source_type=SourceType.RSS,
            url="https://gov.example.cn/policy.xml",
            normalized_url="https://gov.example.cn/policy.xml",
            source_family=SourceFamily.POLICY,
            config={},
        )
        policy_opt_out = Source(
            id=uuid4(),
            user_id=uid,
            name="Legacy Policy",
            source_type=SourceType.RSS,
            url="https://gov.example.cn/legacy.xml",
            normalized_url="https://gov.example.cn/legacy.xml",
            source_family=SourceFamily.POLICY,
            config={"policy_profile_enabled": False},
        )
        opp_src = Source(
            id=uuid4(),
            user_id=uid,
            name="Freelance Board",
            source_type=SourceType.URL,
            url="https://jobs.example.com/list",
            normalized_url="https://jobs.example.com/list",
            source_family=SourceFamily.OPPORTUNITY,
            config={},
        )
        generic_src = Source(
            id=uuid4(),
            user_id=uid,
            name="Blog",
            source_type=SourceType.URL,
            url="https://blog.example.com",
            normalized_url="https://blog.example.com",
            source_family=SourceFamily.GENERIC_WEB,
            config={},
        )
        assert profile_version_for_source(policy_src) == POLICY_PROFILE_VERSION
        assert profile_version_for_source(policy_opt_out) == PROFILE_VERSION
        assert profile_version_for_source(opp_src) == PROFILE_VERSION

        candidate = RawCandidate(
            external_id="gov-1",
            canonical_url="https://gov.example.cn/notice/1",
            raw_text=(
                "采购人: 工信部\n预算金额: 300万元\n截止时间: 2026-12-31\n资格要求: 中小企业。"
            ),
            content_type="text/html",
            title="中小企业数字化转型专项补贴公告",
        )
        evidence = EvidenceResult(
            events=1,
            writes=(
                EvidenceWrite(
                    candidate=candidate,
                    artifact_id=uuid4(),
                    snapshot_id=uuid4(),
                    change_type="created",
                ),
            ),
        )

        pol_session = FakeIngestSession()
        pol_count = await record_opportunity_items(
            pol_session,  # type: ignore[arg-type]
            source=policy_src,
            evidence=evidence,
            body=None,
        )
        assert pol_count == 1
        assert pol_session.inserts[0]["profile_version"] == POLICY_PROFILE_VERSION
        assert pol_session.inserts[0]["currency"] == "CNY"
        assert pol_session.inserts[0]["budget_max"] == Decimal("3000000.00")

        opp_session = FakeIngestSession()
        opp_count = await record_opportunity_items(
            opp_session,  # type: ignore[arg-type]
            source=opp_src,
            evidence=evidence,
            body=None,
        )
        assert opp_count == 1
        assert opp_session.inserts[0]["profile_version"] == PROFILE_VERSION

        gen_session = FakeIngestSession()
        assert (
            await record_opportunity_items(
                gen_session,  # type: ignore[arg-type]
                source=generic_src,
                evidence=evidence,
                body=None,
            )
            == 0
        )
        assert gen_session.inserts == []

    @pytest.mark.asyncio
    async def test_openai_opportunity_provider_respects_response_format_and_strips_fences(
        self,
    ) -> None:
        class OneChunk(httpx.AsyncByteStream):
            def __init__(self, data: bytes) -> None:
                self.data = data

            async def __aiter__(self) -> Any:
                yield self.data

            async def aclose(self) -> None:
                return None

        valid = {
            "fit": 88,
            "expected_value": 85,
            "completion_probability": 82,
            "effort_efficiency": 80,
            "time_to_delivery": 84,
            "competition": 25,
            "ambiguity": 18,
            "risk": 15,
            "reason": "Strong bilingual grant match.",
        }
        fenced_json = f"```json\n{json.dumps(valid)}\n```"
        sent_bodies: list[dict[str, Any]] = []

        def handler(req: httpx.Request) -> httpx.Response:
            sent_bodies.append(json.loads(req.content.decode("utf-8")))
            envelope = {
                "choices": [{"message": {"content": fenced_json}}],
                "usage": {"prompt_tokens": 8, "completion_tokens": 12, "total_tokens": 20},
            }
            return httpx.Response(200, stream=OneChunk(json.dumps(envelope).encode("utf-8")))

        req = OpportunityEvaluationRequest(
            title="EU AI Grant",
            description="Funding call for SMEs",
            platform="ec.europa.eu",
            budget_min=Decimal("100000"),
            budget_max=Decimal("500000"),
            currency="EUR",
            skills=("AI",),
            deadline=NOW + timedelta(days=20),
            published_at=NOW,
            estimated_effort_hours=None,
            delivery_type=None,
            radar_name="EU Grants",
            radar_goal="Track Horizon Europe research grants",
            radar_keywords=("grant",),
        )
        for fmt in ("json_schema", "json_object", "text"):
            settings = Settings().model_copy(
                update={
                    "ai_provider": "openai_compatible",
                    "ai_base_url": "https://analysis.example.test/v1",
                    "ai_api_key": SecretStr("top-secret-token"),
                    "ai_response_format": fmt,
                }
            )
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                provider = OpenAICompatibleOpportunityProvider(settings, client)
                resp = await provider.evaluate(req)
                parsed = parse_evaluation(json.loads(resp.content))
                assert parsed.dimensions.fit == 88

        assert sent_bodies[0]["response_format"]["type"] == "json_schema"
        assert sent_bodies[1]["response_format"] == {"type": "json_object"}
        assert "fit (int 0-100)" in sent_bodies[1]["messages"][0]["content"]
        assert "response_format" not in sent_bodies[2]
        assert "fit (int 0-100)" in sent_bodies[2]["messages"][0]["content"]
        for body in sent_bodies:
            raw = json.dumps(body)
            assert "top-secret-token" not in raw
            assert "authorization" not in raw.casefold()
