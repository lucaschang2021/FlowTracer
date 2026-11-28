"""ACQ-1G deterministic opportunity fact extraction (docs/24 §7, ADR-037).

Facts come only from explicit page structure: a JSON-LD ``JobPosting`` block,
explicitly labeled bilingual (CN/EN) policy/tender/grant fields, and the
already-parsed candidate. Nothing is guessed: absent fields stay None and the hard
filter decides. ``client_metadata`` is a closed allowlist of publicly posted,
non-sensitive values.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urlsplit

from app.domains.opportunity_policy import PROFILE_VERSION, OpportunityFacts
from app.services.acquisition_parsers import _decode_html, _published
from app.services.acquisition_types import RawCandidate

MAX_TITLE, MAX_DESCRIPTION, MAX_SKILLS, MAX_SKILL_CHARS = 300, 20_000, 50, 80
MAX_PLATFORM, MAX_DELIVERY_TYPE, MAX_CLIENT_NAME = 120, 24, 120
MAX_JSONLD_NODES, MAX_ELIGIBILITY_KEYWORDS = 500, 20
_MAX_POLICY_BUDGET = Decimal("1000000000000")

_JSONLD_PATTERN = re.compile(
    r"<script[^>]*type\s*=\s*[\"']application/ld\+json[\"'][^>]*>(.*?)</script>",
    re.IGNORECASE | re.DOTALL,
)
_MONTH_MAP = tuple(
    (name, idx)
    for idx, name in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split(), 1)
)
_TZ_SUFFIX = (
    r"(?:[ \t]*(?P<tz>"
    r"(?:UTC|GMT)[ \t]*[+-][ \t]*\d{1,2}(?::?\d{2})?"
    r"|[+-]\d{2}:?\d{2}"
    r"|(?:Z|UTC|GMT)(?![A-Za-z])"
    r"))?"
)
_DATE_TZ_SUFFIX = r"(?:[ \t]*(?P<dtz>(?:UTC|GMT)[ \t]*[+-][ \t]*\d{1,2}(?::?\d{2})?))?"
_TIME_TZ_PAT = (
    r"(?P<hh>\d{1,2})(?:[:\uff1a](?P<mm>\d{2})(?:[:\uff1a](?P<ss>\d{2})(?:\.\d{1,6})?)?(?![:\uff1a\d])"
    r"|时(?P<mm2>\d{1,2})(?:分(?:(?P<ss2>\d{1,2})秒?)?)?)"
    rf"{_TZ_SUFFIX}(?![+-]\d)"
)
_NO_TRUNC_TIME = r"(?!T\d|[ \t]+\d{1,2}[:\uff1a]\d(?!\d))"
_TZ_PARSE_RE = re.compile(
    r"^(?:(?:UTC|GMT)[ \t]*)?(?P<sign>[+-])[ \t]*(?P<h>\d{1,2})(?::?(?P<m>\d{2}))?$",
    re.IGNORECASE,
)
_EN_DL_PREFIX = (
    r"(?:deadline|closing\s+date|submission\s+deadline|applications?\s+close|"
    r"due\s+date|valid\s+through|closes?\s+on)\s*[:\-]?\s*"
)
_EN_MONTH_PAT = (
    r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
    r"jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
)
_CN_BUDGET_PREFIX = (
    r"(?P<prefix>最高资助|最高限价|不超过|最高|不低于|不少于|预算金额|采购预算|资助金额|"
    r"资助额度|补贴金额|补贴标准|经费额度|项目预算|合同金额|总预算|资金规模|人民币)"
)
_EN_BUDGET_PREFIX = r"(?P<prefix>up\s+to|maximum\s+of|max\.?|at\s+least|minimum\s+of)?\s*"
_EN_CCY_PAT = r"USD|EUR|GBP|CNY|RMB|HKD|SGD|CAD|AUD|CHF|JPY"
_EN_UNIT_PAT = r"billion|million|thousand|[KMB]"
_NUM_PAT = r"\d+(?:,\d{3})*(?:\.\d+)?"
_CN_DEADLINE_RE = re.compile(
    r"(?:截止时间|截止日期|投标截止|申报截止|报名截止|提交截止|递交截止|截标时间|受理截止)"
    r"[\s:\uff1a]*(?:(?P<y1>\d{4})\s*年\s*(?P<m1>\d{1,2})\s*月\s*(?P<d1>\d{1,2})\s*日"
    r"|(?P<y2>\d{4})[-/.](?P<m2>\d{1,2})[-/.](?P<d2>\d{1,2})(?!\d))"
    rf"(?:(?:(?<=日)[ \t]*|[ \tT]+){_TIME_TZ_PAT}|{_NO_TRUNC_TIME}){_DATE_TZ_SUFFIX}",
    re.IGNORECASE,
)
_CN_BEFORE_DATE_RE = re.compile(
    r"(?P<y>\d{4})\s*年\s*(?P<m>\d{1,2})\s*月\s*(?P<d>\d{1,2})\s*日"
    rf"(?:[ \t]*{_TIME_TZ_PAT}|{_NO_TRUNC_TIME}){_DATE_TZ_SUFFIX}"
    r"\s*(?:前(?:提交|申报|递交|报名|截止)|截止)",
    re.IGNORECASE,
)
_EN_DEADLINE_ISO_RE = re.compile(
    rf"{_EN_DL_PREFIX}(?P<y>\d{{4}})-(?P<m>\d{{1,2}})-(?P<d>\d{{1,2}})(?!\d)"
    rf"(?:[T \t]+{_TIME_TZ_PAT}|{_NO_TRUNC_TIME}){_DATE_TZ_SUFFIX}",
    re.IGNORECASE,
)
_EN_DEADLINE_MDY_RE = re.compile(
    rf"{_EN_DL_PREFIX}(?P<mon>{_EN_MONTH_PAT})\.?\s+(?P<d>\d{{1,2}}),?\s+(?P<y>\d{{4}})"
    rf"(?:[ \t]+(?:at[ \t]+)?{_TIME_TZ_PAT}|{_NO_TRUNC_TIME}){_DATE_TZ_SUFFIX}",
    re.IGNORECASE,
)
_EN_DEADLINE_DMY_RE = re.compile(
    rf"{_EN_DL_PREFIX}(?P<d>\d{{1,2}})\s+(?P<mon>{_EN_MONTH_PAT})\.?,?\s+(?P<y>\d{{4}})"
    rf"(?:[ \t]+(?:at[ \t]+)?{_TIME_TZ_PAT}|{_NO_TRUNC_TIME}){_DATE_TZ_SUFFIX}",
    re.IGNORECASE,
)
_CN_UNIT_BUDGET_RE = re.compile(
    rf"{_CN_BUDGET_PREFIX}?[\s:\uff1a]*(?P<sym>[¥\uffe5])?\s*(?P<lo>{_NUM_PAT})"
    rf"(?:\s*(?:[-\u2013\u2014~\uff5e]|至|到)\s*[¥\uffe5]?\s*(?P<hi>{_NUM_PAT}))?"
    r"\s*(?P<unit>万元|亿元|万|亿)(?:\s*(?P<ccy>人民币|美元|欧元|港元|英镑))?"
)
_CN_YUAN_BUDGET_RE = re.compile(
    rf"{_CN_BUDGET_PREFIX}[\s:\uff1a]*[¥\uffe5]?\s*(?P<lo>{_NUM_PAT})"
    rf"(?:\s*(?:[-\u2013\u2014~\uff5e]|至|到)\s*[¥\uffe5]?\s*(?P<hi>{_NUM_PAT}))?\s*元"
)
_YEN_SYMBOL_BUDGET_RE = re.compile(
    rf"(?P<prefix>最高资助|最高限价|不超过|最高|up\s+to)?\s*[¥\uffe5]\s*(?P<lo>{_NUM_PAT})"
    rf"(?:\s*(?:[-\u2013\u2014~\uff5e]|至|到)\s*[¥\uffe5]?\s*(?P<hi>{_NUM_PAT}))?"
    r"\s*(?P<unit>万元|亿元|万|亿)?",
    re.IGNORECASE,
)
_EN_CODE_BUDGET_RE = re.compile(
    rf"{_EN_BUDGET_PREFIX}(?P<ccy>{_EN_CCY_PAT})\s*(?P<lo>{_NUM_PAT})\s*(?P<u1>{_EN_UNIT_PAT})?"
    rf"(?:\s*(?:[-\u2013\u2014~]|to)\s*(?:{_EN_CCY_PAT})?\s*(?P<hi>{_NUM_PAT})\s*"
    rf"(?P<u2>{_EN_UNIT_PAT})?)?(?![A-Za-z])",
    re.IGNORECASE,
)
_EN_SYM_BUDGET_RE = re.compile(
    rf"{_EN_BUDGET_PREFIX}(?P<sym>[$€£])\s*(?P<lo>{_NUM_PAT})\s*(?P<u1>{_EN_UNIT_PAT})?"
    rf"(?:\s*(?:[-\u2013\u2014~]|to)\s*[$€£]?\s*(?P<hi>{_NUM_PAT})\s*"
    rf"(?P<u2>{_EN_UNIT_PAT})?)?(?![A-Za-z])",
    re.IGNORECASE,
)
_AGENCY_CN_RE = re.compile(
    r"(?:发布机构|采购人|招标人|主办单位|主管单位|发布单位|发文机关|资助机构)"
    r"[\s:\uff1a]+([^\r\n;\uff1b\u3002]{2,120})"
)
_AGENCY_EN_RE = re.compile(
    r"(?:issuing\s+agency|contracting\s+authority|funding\s+agency|sponsoring\s+agency|"
    r"published\s+by)\s*:\s*([^\r\n;]{2,120})",
    re.IGNORECASE,
)
_REGION_RE = re.compile(
    r"(?:适用地区|所属地区|管辖范围|地区|region|jurisdiction)[\s:\uff1a]+([^\r\n;\uff1b\u3002,]{2,60})",
    re.IGNORECASE,
)
_ELIGIBILITY_KEYWORDS = tuple(
    "中小企业|小微企业|高新技术企业|专精特新|独立法人|高校|科研院所|科研机构|"
    "科技型中小企业|ISO27001|SME|small business|startup|university|"
    "research institution|non-profit|consortium".split("|")
)


@dataclass(frozen=True, slots=True)
class ExtractedOpportunity:
    """Bounded facts plus the allowlisted client metadata for one candidate."""

    facts: OpportunityFacts
    client_metadata: dict[str, Any]


class _TextCollector(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        value = data.strip()
        if value:
            self.parts.append(value)


def _html_text(value: str) -> str:
    collector = _TextCollector()
    try:
        collector.feed(value)
        collector.close()
    except Exception:
        return ""
    return " ".join(collector.parts).strip()


def _text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = " ".join(value.split())
    return normalized or None


def _job_posting(body: bytes | None, content_type: str | None) -> dict[str, Any] | None:
    if body is None or "html" not in (content_type or "").lower():
        return None
    try:
        html = _decode_html(body, content_type or "text/html")
    except Exception:
        return None
    for match in _JSONLD_PATTERN.finditer(html):
        raw = match.group(1).strip()
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            continue
        for node in _iter_nodes(data):
            if _is_job_posting(node):
                return node
    return None


def _iter_nodes(data: Any) -> list[dict[str, Any]]:
    queue, nodes, seen = [data], [], 0
    while queue and seen < MAX_JSONLD_NODES:
        cur = queue.pop(0)
        seen += 1
        if isinstance(cur, dict):
            nodes.append(cur)
            queue.extend(v for v in cur.values() if isinstance(v, (dict, list)))
        elif isinstance(cur, list):
            queue.extend(x for x in cur if isinstance(x, (dict, list)))
    return nodes


def _is_job_posting(node: dict[str, Any]) -> bool:
    t = node.get("@type")
    if isinstance(t, str):
        return t.casefold() == "jobposting"
    return isinstance(t, list) and any(
        isinstance(x, str) and x.casefold() == "jobposting" for x in t
    )


def _decimal_of(value: Any) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        parsed = Decimal(str(value))
    except InvalidOperation:
        return None
    if not parsed.is_finite() or parsed < 0 or parsed > Decimal("10000000"):
        return None
    return parsed.quantize(Decimal("0.01"))


def _int_of(value: Any, minimum: int, maximum: int) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if minimum <= value <= maximum else None


def _bool_of(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


def _currency(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.strip().upper()
    return normalized if len(normalized) == 3 and normalized.isalpha() else None


def _salary(posting: dict[str, Any] | None) -> tuple[Decimal | None, Decimal | None, str | None]:
    if not posting:
        return None, None, None
    base = posting.get("baseSalary")
    if isinstance(base, (int, float, str)):
        return None, _decimal_of(base), None
    if not isinstance(base, dict):
        return None, None, None
    currency = _currency(base.get("currency"))
    value = base.get("value")
    if isinstance(value, dict):
        return _decimal_of(value.get("minValue")), _decimal_of(value.get("maxValue")), currency
    return _decimal_of(base.get("minValue")), _decimal_of(base.get("maxValue")), currency


def _skills(posting: dict[str, Any] | None) -> tuple[str, ...]:
    raw = posting.get("skills") if posting else None
    items = (
        raw.split(",")
        if isinstance(raw, str)
        else ([p for p in raw if isinstance(p, str)] if isinstance(raw, list) else [])
    )
    normalized: list[str] = []
    seen: set[str] = set()
    for item in items:
        value = " ".join(item.split())[:MAX_SKILL_CHARS]
        if value and value.casefold() not in seen:
            seen.add(value.casefold())
            normalized.append(value)
        if len(normalized) >= MAX_SKILLS:
            break
    return tuple(normalized)


def _host(url: str) -> str | None:
    try:
        host = urlsplit(url).hostname
    except ValueError:
        return None
    return host.lower()[:MAX_PLATFORM] if host else None


def _iso_datetime(value: Any) -> datetime | None:
    return _published(value) if isinstance(value, str) else None


def _client_metadata(posting: dict[str, Any] | None) -> dict[str, Any]:
    if not posting:
        return {}
    meta: dict[str, Any] = {}
    org = posting.get("hiringOrganization")
    if isinstance(org, dict) and (name := _text(org.get("name"))):
        meta["client_name"] = name[:MAX_CLIENT_NAME]
    rating = posting.get("clientRating")
    if (
        not isinstance(rating, bool)
        and isinstance(rating, (int, float))
        and 0 <= float(rating) <= 5
    ):
        meta["client_rating"] = round(float(rating), 2)
    if (count := _int_of(posting.get("clientReviewCount"), 0, 1_000_000_000)) is not None:
        meta["client_review_count"] = count
    if (meetings := _int_of(posting.get("requiredMeetings"), 0, 1000)) is not None:
        meta["required_meetings"] = meetings
    if (maint := _bool_of(posting.get("maintenanceRequired"))) is not None:
        meta["maintenance_required"] = maint
    return meta


def _parse_tz(raw: str | None) -> timezone | None:
    if not raw:
        return UTC
    token = raw.strip().upper()
    if token in {"Z", "UTC", "GMT"}:
        return UTC
    match = _TZ_PARSE_RE.match(token)
    if not match:
        return None
    hours, mins = int(match.group("h")), int(match.group("m") or 0)
    if hours > 14 or mins > 59 or (hours == 14 and mins > 0):
        return None
    delta = timedelta(hours=hours, minutes=mins)
    return timezone(-delta if match.group("sign") == "-" else delta)


def _build_utc(
    year: int, month: int, day: int, hh: int = 23, mm: int = 59, ss: int = 59, tz: str | None = None
) -> datetime | None:
    parsed_tz = _parse_tz(tz)
    if parsed_tz is None:
        return None
    try:
        return datetime(year, month, day, hh, mm, ss, tzinfo=parsed_tz).astimezone(UTC)
    except ValueError:
        return None


def _month_number(token: str) -> int | None:
    key = token.strip().lower()[:3]
    return next((num for abbr, num in _MONTH_MAP if abbr == key), None)


def _deadline_from_match(match: re.Match[str], y: int, m: int, d: int) -> datetime | None:
    tz = match.group("tz") or match.group("dtz")
    if match.group("hh") is not None:
        mm = int(match.group("mm") or match.group("mm2"))
        ss = int(match.group("ss") or match.group("ss2") or 0)
        return _build_utc(y, m, d, int(match.group("hh")), mm, ss, tz)
    return _build_utc(y, m, d, tz=tz)


def extract_bilingual_deadline(text: str) -> datetime | None:
    """Deterministically parse explicitly labeled CN/EN deadline dates into UTC."""
    if match := _CN_DEADLINE_RE.search(text):
        return _deadline_from_match(
            match,
            int(match.group("y1") or match.group("y2")),
            int(match.group("m1") or match.group("m2")),
            int(match.group("d1") or match.group("d2")),
        )
    if match := _EN_DEADLINE_ISO_RE.search(text):
        return _deadline_from_match(
            match, int(match.group("y")), int(match.group("m")), int(match.group("d"))
        )
    for pattern in (_EN_DEADLINE_MDY_RE, _EN_DEADLINE_DMY_RE):
        if match := pattern.search(text):
            month = _month_number(match.group("mon"))
            if month is not None:
                return _deadline_from_match(
                    match, int(match.group("y")), month, int(match.group("d"))
                )
    if match := _CN_BEFORE_DATE_RE.search(text):
        return _deadline_from_match(
            match, int(match.group("y")), int(match.group("m")), int(match.group("d"))
        )
    return None


def _unit_multiplier(unit: str | None) -> Decimal:
    if not unit:
        return Decimal(1)
    norm = unit.strip().lower()
    table = (
        (("万", "万元"), Decimal("10000")),
        (("亿", "亿元"), Decimal("100000000")),
        (("k", "thousand"), Decimal("1000")),
        (("m", "million"), Decimal("1000000")),
        (("b", "billion"), Decimal("1000000000")),
    )
    return next((mult for keys, mult in table if norm in keys), Decimal(1))


def _scaled_amount(raw: str | None, unit: str | None) -> Decimal | None:
    if not raw:
        return None
    try:
        value = Decimal(raw.replace(",", "")) * _unit_multiplier(unit)
    except InvalidOperation:
        return None
    if not value.is_finite() or value < 0 or value > _MAX_POLICY_BUDGET:
        return None
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _budget_result(
    prefix: str | None, lo: Decimal | None, hi: Decimal | None, ccy: str
) -> tuple[Decimal | None, Decimal | None, str | None]:
    if lo is None:
        return None, None, None
    if hi is not None:
        bmin, bmax = (lo, hi) if lo <= hi else (hi, lo)
    else:
        p = (prefix or "").strip().lower()
        if p in {"最高资助", "最高限价", "不超过", "最高", "up to", "maximum of", "max", "max."}:
            bmin, bmax = None, lo
        elif p in {"不低于", "不少于", "at least", "minimum of"}:
            bmin, bmax = lo, None
        else:
            bmin, bmax = lo, lo
    return bmin, bmax, ccy


def _scale_en_range(
    lo_raw: str, u1_raw: str | None, hi_raw: str | None, u2_raw: str | None
) -> tuple[Decimal | None, Decimal | None]:
    u1, u2 = u1_raw, u2_raw or u1_raw
    if hi_raw and u1 is None and u2_raw is not None:
        raw_lo, raw_hi = _scaled_amount(lo_raw, None), _scaled_amount(hi_raw, None)
        if raw_lo is not None and raw_hi is not None and raw_lo <= raw_hi:
            u1 = u2_raw
    return _scaled_amount(lo_raw, u1), _scaled_amount(hi_raw, u2)


def extract_bilingual_budget(text: str) -> tuple[Decimal | None, Decimal | None, str | None]:
    """Deterministically extract CN/EN policy, tender, or grant funding amounts."""
    cn_ccy = (("美元", "USD"), ("欧元", "EUR"), ("港元", "HKD"), ("英镑", "GBP"))
    for unit_match in _CN_UNIT_BUDGET_RE.finditer(text):
        u = unit_match.group("unit")
        if u in {"万", "亿"} and not (
            unit_match.group("prefix") or unit_match.group("sym") or unit_match.group("ccy")
        ):
            continue
        raw_c = unit_match.group("ccy") or ""
        ccy = next((code for zh, code in cn_ccy if zh == raw_c), "CNY")
        return _budget_result(
            unit_match.group("prefix"),
            _scaled_amount(unit_match.group("lo"), u),
            _scaled_amount(unit_match.group("hi"), u),
            ccy,
        )
    if m := _CN_YUAN_BUDGET_RE.search(text):
        return _budget_result(
            m.group("prefix"),
            _scaled_amount(m.group("lo"), None),
            _scaled_amount(m.group("hi"), None),
            "CNY",
        )
    if m := _YEN_SYMBOL_BUDGET_RE.search(text):
        u = m.group("unit")
        return _budget_result(
            m.group("prefix"),
            _scaled_amount(m.group("lo"), u),
            _scaled_amount(m.group("hi"), u),
            "CNY",
        )
    if m := _EN_CODE_BUDGET_RE.search(text):
        lo, hi = _scale_en_range(m.group("lo"), m.group("u1"), m.group("hi"), m.group("u2"))
        code = m.group("ccy").upper()
        return _budget_result(m.group("prefix"), lo, hi, "CNY" if code == "RMB" else code)
    if m := _EN_SYM_BUDGET_RE.search(text):
        lo, hi = _scale_en_range(m.group("lo"), m.group("u1"), m.group("hi"), m.group("u2"))
        sym = m.group("sym")
        return _budget_result(
            m.group("prefix"), lo, hi, "USD" if sym == "$" else ("EUR" if sym == "€" else "GBP")
        )
    return None, None, None


def _extract_agency(text: str) -> str | None:
    for pattern in (_AGENCY_CN_RE, _AGENCY_EN_RE):
        if match := pattern.search(text):
            cleaned = _text(match.group(1).rstrip(" ."))
            if cleaned:
                return cleaned[:MAX_CLIENT_NAME]
    return None


def _extract_eligibility_keywords(text: str) -> list[str]:
    folded = text.casefold()
    found: list[str] = []
    for kw in _ELIGIBILITY_KEYWORDS:
        target = kw.casefold()
        if target.isascii() and target.replace(" ", "").replace("-", "").isalnum():
            sfx = "s?" if len(target) >= 3 and not target.endswith("s") else ""
            if re.search(rf"(?<![a-z0-9]){re.escape(target)}{sfx}(?![a-z0-9])", folded):
                found.append(kw)
        elif target in folded:
            found.append(kw)
        if len(found) >= MAX_ELIGIBILITY_KEYWORDS:
            break
    return found


def _augment_policy_metadata(
    metadata: dict[str, Any], combined_text: str, *, allow_region: bool
) -> None:
    if "issuing_agency" not in metadata and "client_name" not in metadata:
        agency = _extract_agency(combined_text)
        if agency:
            metadata["issuing_agency"] = agency
    if allow_region and "region" not in metadata:
        if match := _REGION_RE.search(combined_text):
            region = _text(match.group(1))
            if region:
                metadata["region"] = region[:60]
    elig = _extract_eligibility_keywords(combined_text)
    if elig:
        metadata["eligibility_keywords"] = elig
        if "eligibility_requirements" not in metadata:
            metadata["eligibility_requirements"] = elig


def extract_opportunity_facts(
    candidate: RawCandidate,
    body: bytes | None,
    *,
    profile_version: str = PROFILE_VERSION,
) -> ExtractedOpportunity | None:
    """Build bounded facts for one candidate; requires an explicit title."""
    raw_text = candidate.raw_text or ""
    canonical = candidate.canonical_url or ""
    content_type = candidate.content_type or ""
    if not canonical:
        return None
    posting = _job_posting(body, content_type)
    title = _text(posting.get("title")) if posting else None
    title = title or _text(candidate.title)
    if not title:
        return None
    description = None
    if posting:
        posted_description = posting.get("description")
        if isinstance(posted_description, str):
            description = _html_text(posted_description) or posted_description.strip()
    description = (description or raw_text).strip()[:MAX_DESCRIPTION]
    if not description:
        return None
    budget_min, budget_max, currency = _salary(posting)
    metadata = _client_metadata(posting)
    if budget_min is None and budget_max is None and currency is None:
        budget_min, budget_max, currency = extract_bilingual_budget(description)
        if budget_min is None and budget_max is None and currency is None:
            budget_min, budget_max, currency = extract_bilingual_budget(title)
    raw_delivery = _text(posting.get("deliveryType")) if posting else None
    delivery = raw_delivery[:MAX_DELIVERY_TYPE] if raw_delivery else None
    published_at = candidate.published_at
    if published_at is None:
        published_at = _iso_datetime(posting.get("datePosted")) if posting else None
    deadline = _iso_datetime(posting.get("validThrough")) if posting else None
    if deadline is None:
        deadline = extract_bilingual_deadline(description) or extract_bilingual_deadline(title)
    _augment_policy_metadata(
        metadata,
        f"{description}\n{title}",
        allow_region=(profile_version != PROFILE_VERSION or posting is None),
    )
    effort = _decimal_of(posting.get("estimatedEffortHours")) if posting else None
    facts = OpportunityFacts(
        title[:MAX_TITLE],
        description,
        canonical,
        _host(canonical),
        budget_min,
        budget_max,
        currency,
        _skills(posting),
        deadline,
        published_at,
        effort,
        delivery,
        metadata.get("required_meetings"),
        metadata.get("maintenance_required"),
    )
    return ExtractedOpportunity(facts=facts, client_metadata=metadata)
