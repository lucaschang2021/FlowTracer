"""Bilingual (CN/EN) Policy / Tender / Grant deterministic opportunity policy.

Pure domain rules (zero framework/I/O imports; P0 ``domain_to_framework_or_io``
compliant) for ``policy-tender-grant-v1``: policies/subsidies (政策/补贴),
public tenders/procurement (招投标/政府采购), and grants (科研基金/项目资助).
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any
from uuid import UUID

from app.domains import opportunity_policy as op

POLICY_PROFILE_VERSION = op.POLICY_PROFILE_VERSION
POLICY_SCORE_VERSION = "policy-tender-grant-score-v1"
POLICY_PAYLOAD_VERSION = "policy-tender-grant-action-v1"
POLICY_EVALUATION_PROMPT_VERSION = "policy-tender-grant-eval-v1"
NOTICE_TYPES, VALID_LANGUAGES = ("policy", "tender", "grant"), ("zh", "en", "bilingual")
POLICY_SCORE_WEIGHTS = (Decimal("0.35"), Decimal("0.25"), Decimal("0.20"), Decimal("0.20"))
MAX_PAYLOAD_DESCRIPTION, MAX_ELIGIBILITY_ITEMS, MAX_ELIGIBILITY_ITEM_CHARS = 4000, 12, 200
_MAX_BUDGET_CAP = Decimal("1000000000000")
_ASCII_CHAR_RE, _CJK_CHAR_RE = re.compile(r"[A-Za-z]"), re.compile(r"[\u4e00-\u9fff]")


def _t(raw: str) -> tuple[str, ...]:
    return tuple(p.strip() for p in raw.split("|") if p.strip())


POLICY_SCORE_DIMENSIONS = _t(
    "relevance_fit|funding_value|deadline_feasibility|clarity_actionability"
)
POLICY_DISQUALIFIER_CODES = _t(
    "insufficient_data|deadline_expired|notice_closed_or_cancelled|prohibited_content|"
    "currency_unsupported|budget_out_of_profile|region_out_of_profile|"
    "eligibility_mismatch|notice_type_unsupported"
)
_CLOSED_TITLE = _t(
    "cancelled|canceled|withdrawn|closed|terminated|voided|archived|废标|流标|已取消|"
    "取消公告|取消采购|已撤回|撤回公告|已终止|终止公告|终止采购|项目终止|已截止|已关闭|已废止|已失效"
)
_CLOSED_BODY = _t(
    "solicitation cancelled|solicitation canceled|tender cancelled|tender canceled|"
    "grant cancelled|grant canceled|notice cancelled|notice canceled|has been cancelled|"
    "has been canceled|notice withdrawn|solicitation withdrawn|tender withdrawn|"
    "grant withdrawn|call withdrawn|has been withdrawn|grant closed|tender closed|"
    "applications closed|submissions closed|no longer accepting|archived notice|"
    "voided notice|terminated procurement|status: cancelled|status: canceled|"
    "status: withdrawn|status: closed|废标公告|流标公告|终止公告|终止采购|项目终止|"
    "取消公告|取消采购|撤回公告|已截止|报名已结束|申报已结束|停止受理|已废止|已失效|已关闭"
)
POLICY_PROHIBITED_KEYWORDS = (
    *op.PROHIBITED_CONTENT_KEYWORDS,
    *_t(
        "bid rigging|collusive bidding|pay to win|bribe official|guaranteed award|"
        "fake certificate|围标|串标|陪标|挂靠资质|代办中标|包过|买通评委|虚假资质|"
        "刷单|洗钱|非法集资|黑客攻击"
    ),
)
AMENDMENT_KEYWORDS = _t(
    "amendment|addendum|corrigendum|modification notice|erratum|deadline extended|"
    "revised notice|clarification notice|更正公告|变更公告|补充公告|延期公告|"
    "答疑澄清|澄清公告|修改通知|调整通知"
)
_TENDER_SIGNALS = _t(
    "tender|procurement|rfp|rfq|itb|solicitation|contract notice|bidding|"
    "招标|投标|招投标|政府采购|采购公告|询价公告|竞争性磋商|竞争性谈判|单一来源"
)
_GRANT_SIGNALS = _t(
    "grant|funding opportunity|nofo|fellowship|research fund|call for proposals|"
    "sbir|sttr|horizon europe|科研基金|项目资助|课题申报|申报指南|自然科学基金|"
    "研发计划|揭榜挂帅|经费资助"
)
_POLICY_SIGNALS = _t(
    "policy|subsidy|incentive|tax credit|rebate|regulation|guideline|"
    "政策|补贴|扶持|奖励办法|管理办法|指导意见|财政资助|专项资金|实施方案"
)
_RADAR_CUES = (
    POLICY_PROFILE_VERSION,
    *_t(
        "policy|subsidy|tender|procurement|grant|funding|rfp|solicitation|"
        "政策|补贴|招标|招投标|政府采购|科研基金|项目资助|课题申报|申报指南"
    ),
)
_ELIG_CUES = _t(
    "eligibility|eligible applicants|who may apply|qualification|requirements|"
    "申报条件|资格要求|申请人条件|申报主体|投标人资格|资助对象|支持对象"
)
_REGION_RAW = (
    "cn|china|prc|中国|中华人民共和国|国内;us|usa|united states|u.s.|u.s.a.|美国;"
    "eu|european union|europe|eea|欧盟|欧洲;un|united nations|ungm|联合国;"
    "uk|united kingdom|britain|英国;global|international|worldwide|全球|国际"
)
_REGION_GROUPS = tuple(_t(g) for g in _REGION_RAW.split(";"))
_FX = "USD:1|EUR:1.08|GBP:1.25|CNY:0.14|RMB:0.14|HKD:0.13|JPY:0.0067|SGD:0.74|CAD:0.73|AUD:0.66"
_USD_RATES = tuple((c, Decimal(r)) for c, r in (p.split(":") for p in f"{_FX}|CHF:1.12".split("|")))


@dataclass(frozen=True, slots=True)
class PolicyTenderGrantFacts:
    title: str | None = None
    description: str | None = None
    source_url: str | None = None
    platform: str | None = None
    issuing_agency: str | None = None
    region: str | None = None
    notice_type: str | None = None
    budget_min: Decimal | None = None
    budget_max: Decimal | None = None
    currency: str | None = None
    deadline: datetime | None = None
    published_at: datetime | None = None
    eligibility_requirements: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()
    is_amendment: bool | None = None
    language: str | None = None


@dataclass(frozen=True, slots=True)
class PolicyTenderGrantProfile:
    currency_allowlist: tuple[str, ...] = ()
    budget_min: Decimal | None = None
    budget_max: Decimal | None = None
    require_budget: bool = False
    region_allowlist: tuple[str, ...] = ()
    required_eligibility_keywords: tuple[str, ...] = ()
    require_all_eligibility_keywords: bool = False
    require_deadline: bool = False
    min_days_to_deadline: int = 0
    allowed_notice_types: tuple[str, ...] = ()
    default_language: str = "bilingual"


DEFAULT_POLICY_PROFILE = PolicyTenderGrantProfile()


@dataclass(frozen=True, slots=True)
class PolicyScoreDimensions:
    relevance_fit: int
    funding_value: int
    deadline_feasibility: int
    clarity_actionability: int


@dataclass(frozen=True, slots=True)
class PolicyDeterministicScore:
    hard_filter: op.HardFilterOutcome
    policy_dimensions: PolicyScoreDimensions | None
    dimensions: op.Dimensions | None
    overall_score: Decimal | None
    recommendation: str
    notice_type: str
    is_amendment: bool
    language: str


def resolve_opportunity_profile(
    *,
    item_profile_version: str | None = None,
    source_family: str | None = None,
    source_config: Mapping[str, Any] | None = None,
    radar_type: str | None = None,
    radar_categories: Sequence[str] = (),
    policy_profile_enabled: bool = False,
) -> str:
    """Select active opportunity profile while preserving freelance-v1 as default."""
    cfg = source_config if isinstance(source_config, Mapping) else {}
    exp = cfg.get("opportunity_profile") or cfg.get("profile_version")
    if isinstance(exp, str) and (n := exp.strip().casefold()) in op.SUPPORTED_PROFILE_VERSIONS:
        return n
    if item_profile_version and item_profile_version.strip().casefold() == POLICY_PROFILE_VERSION:
        return POLICY_PROFILE_VERSION
    for cat in radar_categories:
        tag = str(cat).strip().casefold().removeprefix("profile:")
        if tag in op.SUPPORTED_PROFILE_VERSIONS:
            return tag
    on = cfg.get("policy_profile_enabled")
    fam, rt = (source_family or "").strip().casefold(), (radar_type or "").strip().casefold()
    enabled = policy_profile_enabled or on is True or rt == "policy"
    if on is not False and fam == "policy" and enabled:
        return POLICY_PROFILE_VERSION
    return op.PROFILE_VERSION


def policy_profile_from_config(cfg: Mapping[str, Any] | None) -> PolicyTenderGrantProfile:
    """Build a bounded PolicyTenderGrantProfile from optional source config JSON."""
    if not isinstance(cfg, Mapping):
        return DEFAULT_POLICY_PROFILE
    raw = cfg.get("policy_profile") or cfg.get("opportunity_profile_options")
    if not isinstance(raw, Mapping):
        return DEFAULT_POLICY_PROFILE
    g = raw.get
    raw_c, raw_t = _str_seq(g("currency_allowlist")), _str_seq(g("allowed_notice_types"))
    ccy = tuple(c.upper() for c in raw_c if len(c) == 3 and c.isascii() and c.isalpha())
    types = tuple(x.casefold() for x in raw_t if x.casefold() in NOTICE_TYPES)
    d, rl = g("min_days_to_deadline"), g("default_language")
    lang = rl.strip().casefold() if isinstance(rl, str) else ""
    return PolicyTenderGrantProfile(
        ccy,
        _parse_decimal(g("budget_min")),
        _parse_decimal(g("budget_max")),
        g("require_budget") is True,
        _str_seq(g("region_allowlist")),
        _str_seq(g("required_eligibility_keywords")),
        g("require_all_eligibility_keywords") is True,
        g("require_deadline") is True,
        d if type(d) is int and 0 <= d <= 365 else 0,
        types,
        lang if lang in VALID_LANGUAGES else "bilingual",
    )


def policy_facts_from_opportunity(
    facts: op.OpportunityFacts, metadata: Mapping[str, Any] | None = None
) -> PolicyTenderGrantFacts:
    """Adapt persisted OpportunityFacts + client_metadata without guessing."""
    m = metadata if isinstance(metadata, Mapping) else {}
    nt, lang = _first_str(m, "notice_type", "category"), _first_str(m, "language")
    raw_a = m.get("is_amendment") if "is_amendment" in m else m.get("amendment_flag")
    amend = raw_a if isinstance(raw_a, bool) else None
    elig = _str_seq(m.get("eligibility_requirements") or m.get("eligibility"))
    f = facts
    return PolicyTenderGrantFacts(
        f.title,
        f.description,
        f.source_url,
        f.platform,
        _first_str(m, "issuing_agency", "agency", "client_name"),
        _first_str(m, "region", "jurisdiction"),
        nt.casefold() if nt and nt.casefold() in NOTICE_TYPES else None,
        f.budget_min,
        f.budget_max,
        f.currency,
        f.deadline,
        f.published_at,
        elig,
        f.skills,
        amend,
        lang.casefold() if lang and lang.casefold() in VALID_LANGUAGES else None,
    )


def is_policy_evaluation_request(
    *, radar_name: str, radar_goal: str, radar_keywords: Sequence[str] = ()
) -> bool:
    hay = " ".join((radar_name, radar_goal, *radar_keywords)).casefold()
    return any(_kw_in(cue, hay) for cue in _RADAR_CUES)


def detect_language(title: str | None, description: str | None) -> str:
    text = f"{title or ''} {description or ''}"
    cjk = len(_CJK_CHAR_RE.findall(text))
    if cjk >= 4 and len(_ASCII_CHAR_RE.findall(text)) >= 20:
        return "bilingual"
    return "zh" if cjk >= 4 else "en"


def classify_notice_type(facts: PolicyTenderGrantFacts) -> str:
    if facts.notice_type and facts.notice_type.strip().casefold() in NOTICE_TYPES:
        return facts.notice_type.strip().casefold()
    hay = f"{facts.title or ''}\n{facts.description or ''}\n{' '.join(facts.tags)}".casefold()
    scores = (
        ("tender", sum(_kw_in(c, hay) for c in _TENDER_SIGNALS)),
        ("grant", sum(_kw_in(c, hay) for c in _GRANT_SIGNALS)),
        ("policy", sum(_kw_in(c, hay) for c in _POLICY_SIGNALS)),
    )
    best, hits = max(scores, key=lambda p: p[1])
    return best if hits > 0 else "general"


def detect_amendment_signals(facts: PolicyTenderGrantFacts) -> tuple[bool, tuple[str, ...]]:
    if facts.is_amendment is False:
        return False, ()
    hay = f"{facts.title or ''}\n{facts.description or ''}".casefold()
    matched = tuple(cue for cue in AMENDMENT_KEYWORDS if _kw_in(cue, hay))
    return bool(facts.is_amendment or matched), matched


def extract_eligibility_requirements(facts: PolicyTenderGrantFacts) -> tuple[str, ...]:
    if facts.eligibility_requirements:
        raw = [i for i in facts.eligibility_requirements if i.strip()][:MAX_ELIGIBILITY_ITEMS]
        return tuple(" ".join(i.split())[:MAX_ELIGIBILITY_ITEM_CHARS] for i in raw)
    out: list[str] = []
    seen: set[str] = set()
    for seg in re.split(r"[\r\n;\uff1b\u3002]+", facts.description or ""):
        txt = " ".join(seg.split())[:MAX_ELIGIBILITY_ITEM_CHARS]
        if txt and (k := txt.casefold()) not in seen and any(_kw_in(c, k) for c in _ELIG_CUES):
            seen.add(k)
            out.append(txt)
            if len(out) >= 5:
                break
    return tuple(out)


def policy_hard_filter(
    facts: PolicyTenderGrantFacts,
    *,
    now: datetime,
    profile: PolicyTenderGrantProfile = DEFAULT_POLICY_PROFILE,
) -> op.HardFilterOutcome:
    """Closed deterministic policy/tender/grant hard filter; fixed code ordering."""
    t, d, u = facts.title, facts.description, facts.source_url
    if not (t and t.strip() and d and d.strip() and u and u.strip()):
        return op.HardFilterOutcome(passed=False, disqualifiers=("insufficient_data",))
    hay, tl = f"{t}\n{d}".casefold(), t.casefold()
    closed = any(_kw_in(m, tl) for m in _CLOSED_TITLE) or any(_kw_in(p, hay) for p in _CLOSED_BODY)
    allowed = tuple(x.strip().casefold() for x in profile.allowed_notice_types)
    cutoff = _as_utc(now) + timedelta(days=max(0, profile.min_days_to_deadline))
    exp = profile.require_deadline if facts.deadline is None else _as_utc(facts.deadline) <= cutoff
    reg_bad = bool(profile.region_allowlist) and not _region_ok(facts, profile.region_allowlist)
    elg_bad = bool(profile.required_eligibility_keywords) and not _elig_ok(facts, profile)
    checks = (
        ("deadline_expired", exp),
        ("notice_closed_or_cancelled", closed),
        ("prohibited_content", any(_kw_in(k, hay) for k in POLICY_PROHIBITED_KEYWORDS)),
        ("currency_unsupported", _currency_bad(facts, profile)),
        ("budget_out_of_profile", _budget_bad(facts, profile)),
        ("region_out_of_profile", reg_bad),
        ("eligibility_mismatch", elg_bad),
        ("notice_type_unsupported", bool(allowed) and classify_notice_type(facts) not in allowed),
    )
    disq = tuple(code for code, failed in checks if failed)
    return op.HardFilterOutcome(passed=not disq, disqualifiers=disq)


def policy_overall_score(dimensions: PolicyScoreDimensions) -> Decimal:
    """Deterministic weighted Decimal score (0.00-100.00, ROUND_HALF_UP)."""
    d = dimensions
    vals = (d.relevance_fit, d.funding_value, d.deadline_feasibility, d.clarity_actionability)
    if any(type(v) is not int or not 0 <= v <= 100 for v in vals):
        raise ValueError("policy score dimensions must be integers between 0 and 100")
    total = sum(
        (Decimal(v) * w for v, w in zip(vals, POLICY_SCORE_WEIGHTS, strict=True)), Decimal(0)
    )
    q = total.quantize(op.SCORE_QUANTUM, rounding=ROUND_HALF_UP)
    return max(op.MIN_OVERALL, min(op.MAX_OVERALL, q))


def policy_dimensions_from_evaluation(dimensions: op.Dimensions) -> PolicyScoreDimensions:
    raw = (Decimal(dimensions.completion_probability) + Decimal(100 - dimensions.ambiguity)) / 2
    clarity = max(0, min(100, int(raw.quantize(Decimal("1"), rounding=ROUND_HALF_UP))))
    return PolicyScoreDimensions(
        dimensions.fit, dimensions.expected_value, dimensions.time_to_delivery, clarity
    )


def policy_overall_from_evaluation(dimensions: op.Dimensions) -> Decimal:
    return policy_overall_score(policy_dimensions_from_evaluation(dimensions))


policy_recommendation_for = op.recommendation_for


def score_policy_facts(
    facts: PolicyTenderGrantFacts,
    *,
    now: datetime,
    radar_keywords: Sequence[str] = (),
    profile: PolicyTenderGrantProfile = DEFAULT_POLICY_PROFILE,
) -> PolicyDeterministicScore:
    """Run hard filter + deterministic rule-based scoring without any AI call."""
    nt, (amend, _) = classify_notice_type(facts), detect_amendment_signals(facts)
    lang = facts.language or detect_language(facts.title, facts.description)
    out = policy_hard_filter(facts, now=now, profile=profile)
    if not out.passed:
        return PolicyDeterministicScore(out, None, None, None, "dismiss", nt, amend, lang)
    p = _compute_policy_dims(facts, nt, now, radar_keywords, profile)
    score, c = policy_overall_score(p), p.clarity_actionability
    risk = max(0, min(100, 100 - ((p.deadline_feasibility + c) // 2)))
    dims = op.Dimensions(
        p.relevance_fit, p.funding_value, c, c, p.deadline_feasibility, 50, 100 - c, risk
    )
    rec = op.recommendation_for(score)
    return PolicyDeterministicScore(out, p, dims, score, rec, nt, amend, lang)


def build_policy_action_payload(
    *,
    facts: PolicyTenderGrantFacts,
    evaluation: op.EvaluationOutput,
    overall: Decimal,
    recommendation: str,
    opportunity_id: UUID,
    radar_id: UUID,
    now: datetime,
) -> dict[str, Any]:
    """Build deterministic, strictly read-only bilingual action checklist payload."""
    dims = evaluation.dimensions
    p = policy_dimensions_from_evaluation(dims)
    agency, elig = facts.issuing_agency or facts.platform, extract_eligibility_requirements(facts)
    amend, signals = detect_amendment_signals(facts)
    b_txt = _format_budget(facts.budget_min, facts.budget_max, facts.currency)
    dl_iso = None if facts.deadline is None else facts.deadline.isoformat()
    pub_iso = None if facts.published_at is None else facts.published_at.isoformat()
    b_min = None if facts.budget_min is None else str(facts.budget_min)
    b_max = None if facts.budget_max is None else str(facts.budget_max)
    flag = {
        "en": "Amendment / Change Notice" if amend else "Original Notice",
        "zh": "变更/更正公告" if amend else "原始公告",
    }
    return {
        "payload_version": POLICY_PAYLOAD_VERSION,
        "read_only": True,
        "execution_mode": "read_only_checklist",
        "requires_human_approval": True,
        "opportunity_id": str(opportunity_id),
        "notice_type": classify_notice_type(facts),
        "language": facts.language or detect_language(facts.title, facts.description),
        "title": facts.title,
        "description": (facts.description or "")[:MAX_PAYLOAD_DESCRIPTION],
        "issuing_agency": agency,
        "region": facts.region,
        "deadline": dl_iso,
        "published_at": pub_iso,
        "budget": {"min": b_min, "max": b_max, "currency": facts.currency, "display": b_txt},
        "key_eligibility_requirements": list(elig),
        "amendment": {"is_amendment": amend, "flag_label": flag, "matched_signals": list(signals)},
        "source": {"platform": facts.platform, "url": facts.source_url},
        "source_url": facts.source_url,
        "score": {
            "overall": str(overall),
            "policy_dimensions": asdict(p),
            "dimensions": {name: getattr(dims, name) for name in op.ALL_DIMENSIONS},
            "recommendation": recommendation,
            "reason": evaluation.reason[: op.MAX_REASON_CHARS],
        },
        "risk": dims.risk,
        "recommended_action": recommendation,
        "checklist": _checklist(facts, agency, b_txt, len(elig), amend),
        "context": {
            "profile_version": POLICY_PROFILE_VERSION,
            "score_version": POLICY_SCORE_VERSION,
            "radar_id": str(radar_id),
        },
        "generated_at": now.isoformat(),
    }


def _checklist(
    facts: PolicyTenderGrantFacts, agency: str | None, budget: str | None, n: int, amend: bool
) -> list[dict[str, Any]]:
    ag, rg = agency or "unspecified / 未注明", facts.region or "unspecified / 未注明"
    dl_iso = None if facts.deadline is None else facts.deadline.isoformat()
    dl = dl_iso or "rolling / 未注明截止时间"
    bg, u = budget or "unspecified / 未注明金额", facts.source_url or ""
    a_en = "Amendment detected: diff prior notice." if amend else "Check portal for addenda."
    a_zh = "检测到变更公告: 比对原公告差异。" if amend else "当前为原始公告: 复核官网补充通知。"
    el_en, el_zh = f"Region ({rg}), {n} item(s).", f"地区({rg})及{n}条条件。"
    hm_en, hm_zh = "Read-only: human approval required.", "只读清单: 须人工审批。"
    ap, dp = ("high" if amend else "normal"), ("high" if dl_iso else "normal")
    rows = (
        ("verify_official_notice", "high", f"Verify ({ag}): {u}", f"核验发布机构({ag}): {u}"),
        ("check_amendment_status", ap, a_en, a_zh),
        ("confirm_deadline", dp, f"Confirm deadline: {dl}", f"核对截止时间: {dl}"),
        ("validate_eligibility_and_region", "high", el_en, el_zh),
        ("review_budget_terms", "normal", f"Verify budget: {bg}", f"核实预算/资助: {bg}"),
        ("human_approval_gate", "high", hm_en, hm_zh),
    )
    return [{"id": i, "priority": p, "read_only": True, "en": e, "zh": z} for i, p, e, z in rows]


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _currency_bad(facts: PolicyTenderGrantFacts, profile: PolicyTenderGrantProfile) -> bool:
    allow = tuple(c.strip().upper() for c in profile.currency_allowlist if c.strip())
    if facts.currency is not None:
        n = facts.currency.strip().upper()
        return len(n) != 3 or not n.isascii() or not n.isalpha() or (bool(allow) and n not in allow)
    has_b = facts.budget_min is not None or facts.budget_max is not None
    return bool(allow) and (profile.require_budget or has_b)


def _budget_bad(facts: PolicyTenderGrantFacts, profile: PolicyTenderGrantProfile) -> bool:
    lo, hi = facts.budget_min, facts.budget_max
    if lo is not None and hi is not None and lo > hi:
        return True
    if lo is None and hi is None:
        return profile.require_budget
    too_low = profile.budget_min is not None and hi is not None and hi < profile.budget_min
    return too_low or (
        profile.budget_max is not None and lo is not None and lo > profile.budget_max
    )


def _region_ok(facts: PolicyTenderGrantFacts, allowlist: tuple[str, ...]) -> bool:
    allowed = tuple(i.strip().casefold() for i in allowlist if i.strip())
    if not allowed:
        return True
    if facts.region and facts.region.strip():
        act = facts.region.strip().casefold()
        root = re.split(r"[-/:]", act, maxsplit=1)[0]
        for tgt in allowed:
            grp = next((g for g in _REGION_GROUPS if tgt in g), None)
            hit = act == tgt or act.startswith((f"{tgt}-", f"{tgt}/", f"{tgt}:"))
            in_g = grp is not None and (act in grp or root in grp)
            if hit or in_g or (len(tgt) >= 3 and _kw_in(tgt, act)):
                return True
        return False
    hay = f"{facts.title or ''}\n{facts.description or ''}\n{facts.issuing_agency or ''}".casefold()
    toks = [t for tgt in allowed for t in next((g for g in _REGION_GROUPS if tgt in g), (tgt,))]
    return any(_kw_in(t, hay) for t in toks if not (t.isascii() and len(t) <= 2))


def _elig_ok(f: PolicyTenderGrantFacts, profile: PolicyTenderGrantProfile) -> bool:
    kws = tuple(k.strip().casefold() for k in profile.required_eligibility_keywords if k.strip())
    hay = "\n".join((f.title or "", f.description or "", *f.eligibility_requirements, *f.tags))
    low = hay.casefold()
    check = all if profile.require_all_eligibility_keywords else any
    return not kws or check(_kw_in(k, low) for k in kws)


def _kw_in(keyword: str, folded_text: str) -> bool:
    if not keyword:
        return False
    if keyword.isascii() and keyword.replace(" ", "").replace("-", "").isalnum():
        sfx = "s?" if len(keyword) >= 3 and not keyword.endswith("s") else ""
        pat = rf"(?<![a-z0-9]){re.escape(keyword)}{sfx}(?![a-z0-9])"
        return re.search(pat, folded_text) is not None
    return keyword in folded_text


def _compute_policy_dims(
    f: PolicyTenderGrantFacts,
    n_type: str,
    now: datetime,
    radar_keywords: Sequence[str],
    profile: PolicyTenderGrantProfile,
) -> PolicyScoreDimensions:
    rel = 50 if n_type in NOTICE_TYPES else 35
    kws = tuple(k.strip().casefold() for k in radar_keywords if k and k.strip())
    if kws:
        hay = "\n".join((f.title or "", f.description or "", *f.tags)).casefold()
        rel += round(40 * sum(_kw_in(k, hay) for k in kws) / len(kws))
    elif n_type in NOTICE_TYPES:
        rel += 20
    rel += 10 if (f.region or f.eligibility_requirements) else 0
    amt, fund = (f.budget_max if f.budget_max is not None else f.budget_min), 50
    if amt is not None:
        ccy = (f.currency or "").strip().upper()
        equiv = amt * next((r for c, r in _USD_RATES if c == ccy), Decimal("1.00"))
        tiers = ((1_000_000, 95), (250_000, 85), (50_000, 75), (10_000, 65), (Decimal("0.01"), 55))
        fund = next((pts for flr, pts in tiers if equiv >= Decimal(flr)), 30)
        fund += 5 if (profile.budget_min is not None or profile.budget_max is not None) else 0
    dl = 60
    if f.deadline is not None:
        days = (_as_utc(f.deadline) - _as_utc(now)).total_seconds() / 86400.0
        dl_map = ((2.0, 30), (7.0, 70), (30.000001, 95), (90.000001, 85))
        dl = 0 if days <= 0 else next((pts for cap, pts in dl_map if days < cap), 70)
    has_ag = bool((f.issuing_agency and f.issuing_agency.strip()) or f.platform)
    has_desc = len((f.description or "").strip()) >= 80
    clar = 40 + 15 * has_ag + 15 * has_desc + 10 * bool(f.region and f.region.strip())
    clar += 10 * bool(extract_eligibility_requirements(f)) + 10 * (
        f.deadline is not None or amt is not None
    )
    return PolicyScoreDimensions(min(100, rel), min(100, fund), dl, min(100, clar))


def _format_budget(bmin: Decimal | None, bmax: Decimal | None, currency: str | None) -> str | None:
    if bmin is None and bmax is None:
        return None
    pfx = f"{currency.strip().upper()} " if currency and currency.strip() else ""
    if bmin is not None and bmax is not None:
        return f"{pfx}{bmax}" if bmin == bmax else f"{pfx}{bmin} - {bmax}"
    return f"<= {pfx}{bmax}" if bmax is not None else f">= {pfx}{bmin}"


def _str_seq(value: Any) -> tuple[str, ...]:
    if isinstance(value, str):
        return (value.strip(),) if value.strip() else ()
    if isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        return tuple(i.strip() for i in value if isinstance(i, str) and i.strip())
    return ()


def _first_str(mapping: Mapping[str, Any], *keys: str) -> str | None:
    return next(
        (v.strip() for k in keys if isinstance((v := mapping.get(k)), str) and v.strip()), None
    )


def _parse_decimal(value: Any) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str, Decimal)):
        return None
    try:
        p = Decimal(str(value))
    except InvalidOperation:
        return None
    return (
        p.quantize(op.SCORE_QUANTUM, rounding=ROUND_HALF_UP)
        if p.is_finite() and Decimal(0) <= p <= _MAX_BUDGET_CAP
        else None
    )
