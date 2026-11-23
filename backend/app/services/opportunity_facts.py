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
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urlsplit

from app.domains.opportunity_policy import PROFILE_VERSION, OpportunityFacts
from app.services.acquisition_parsers import _decode_html, _published
from app.services.acquisition_types import RawCandidate

MAX_TITLE = 300
MAX_DESCRIPTION = 20_000
MAX_SKILLS = 50
MAX_SKILL_CHARS = 80
MAX_PLATFORM = 120
MAX_DELIVERY_TYPE = 24
MAX_CLIENT_NAME = 120
MAX_JSONLD_NODES = 500
MAX_ELIGIBILITY_KEYWORDS = 20
_MAX_POLICY_BUDGET = Decimal("1000000000000")

_JSONLD_PATTERN = re.compile(
    r"<script[^>]*type\s*=\s*[\"']application/ld\+json[\"'][^>]*>(.*?)</script>",
    re.IGNORECASE | re.DOTALL,
)
_MONTH_MAP = (
    ("jan", 1),
    ("feb", 2),
    ("mar", 3),
    ("apr", 4),
    ("may", 5),
    ("jun", 6),
    ("jul", 7),
    ("aug", 8),
    ("sep", 9),
    ("oct", 10),
    ("nov", 11),
    ("dec", 12),
)
_CN_DEADLINE_RE = re.compile(
    r"(?:截止时间|截止日期|投标截止|申报截止|报名截止|提交截止|递交截止|截标时间|受理截止)"
    r"[\s:\uff1a]*"
    r"(?:(?P<y1>\d{4})\s*年\s*(?P<m1>\d{1,2})\s*月\s*(?P<d1>\d{1,2})\s*日"
    r"|(?P<y2>\d{4})[-/.](?P<m2>\d{1,2})[-/.](?P<d2>\d{1,2}))"
    r"(?:[\sT]+(?P<hh>\d{1,2})[:\uff1a时](?P<mm>\d{1,2})(?:[:\uff1a分](?P<ss>\d{1,2}))?)?"
)
_CN_BEFORE_DATE_RE = re.compile(
    r"(?P<y>\d{4})\s*年\s*(?P<m>\d{1,2})\s*月\s*(?P<d>\d{1,2})\s*日"
    r"(?:[\s]*(?P<hh>\d{1,2})[:\uff1a时](?P<mm>\d{1,2}))?"
    r"\s*(?:前(?:提交|申报|递交|报名|截止)|截止)"
)
_EN_DEADLINE_ISO_RE = re.compile(
    r"(?:deadline|closing\s+date|submission\s+deadline|applications?\s+close|"
    r"due\s+date|valid\s+through|closes?\s+on)\s*[:\-]?\s*"
    r"(?P<y>\d{4})-(?P<m>\d{1,2})-(?P<d>\d{1,2})"
    r"(?:[T\s]+(?P<hh>\d{1,2}):(?P<mm>\d{2})(?::(?P<ss>\d{2}))?)?",
    re.IGNORECASE,
)
_EN_MONTH_PAT = (
    r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
    r"jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
)
_EN_DEADLINE_MDY_RE = re.compile(
    r"(?:deadline|closing\s+date|submission\s+deadline|applications?\s+close|"
    r"due\s+date|valid\s+through|closes?\s+on)\s*[:\-]?\s*"
    rf"(?P<mon>{_EN_MONTH_PAT})\.?\s+(?P<d>\d{{1,2}}),?\s+(?P<y>\d{{4}})",
    re.IGNORECASE,
)
_EN_DEADLINE_DMY_RE = re.compile(
    r"(?:deadline|closing\s+date|submission\s+deadline|applications?\s+close|"
    r"due\s+date|valid\s+through|closes?\s+on)\s*[:\-]?\s*"
    rf"(?P<d>\d{{1,2}})\s+(?P<mon>{_EN_MONTH_PAT})\.?,?\s+(?P<y>\d{{4}})",
    re.IGNORECASE,
)
_CN_UNIT_BUDGET_RE = re.compile(
    r"(?P<prefix>最高资助|最高限价|不超过|最高|不低于|不少于|预算金额|采购预算|资助金额|"
    r"资助额度|补贴金额|补贴标准|经费额度|项目预算|合同金额|总预算|资金规模|人民币)?"
    r"[\s:\uff1a]*(?P<sym>[¥\uffe5])?\s*"
    r"(?P<lo>\d+(?:,\d{3})*(?:\.\d+)?)"
    r"(?:\s*(?:[-~\uff5e]|至|到)\s*[¥\uffe5]?\s*(?P<hi>\d+(?:,\d{3})*(?:\.\d+)?))?"
    r"\s*(?P<unit>万元|亿元|万|亿)"
    r"(?:\s*(?P<ccy>人民币|美元|欧元|港元|英镑))?"
)
_CN_YUAN_BUDGET_RE = re.compile(
    r"(?P<prefix>最高资助|最高限价|不超过|最高|不低于|不少于|预算金额|采购预算|资助金额|"
    r"资助额度|补贴金额|补贴标准|经费额度|项目预算|合同金额|总预算|资金规模|人民币)"
    r"[\s:\uff1a]*[¥\uffe5]?\s*(?P<lo>\d+(?:,\d{3})*(?:\.\d+)?)"
    r"(?:\s*(?:[-~\uff5e]|至|到)\s*[¥\uffe5]?\s*(?P<hi>\d+(?:,\d{3})*(?:\.\d+)?))?\s*元"
)
_YEN_SYMBOL_BUDGET_RE = re.compile(
    r"(?P<prefix>最高资助|最高限价|不超过|最高|up\s+to)?\s*[¥\uffe5]\s*"
    r"(?P<lo>\d+(?:,\d{3})*(?:\.\d+)?)"
    r"(?:\s*(?:[-~\uff5e]|至|到)\s*[¥\uffe5]?\s*(?P<hi>\d+(?:,\d{3})*(?:\.\d+)?))?"
    r"\s*(?P<unit>万元|亿元|万|亿)?",
    re.IGNORECASE,
)
_EN_CODE_BUDGET_RE = re.compile(
    r"(?P<prefix>up\s+to|maximum\s+of|max\.?|at\s+least|minimum\s+of)?\s*"
    r"(?P<ccy>USD|EUR|GBP|CNY|RMB|HKD|SGD|CAD|AUD|CHF|JPY)\s*"
    r"(?P<lo>\d+(?:,\d{3})*(?:\.\d+)?)\s*(?P<u1>billion|million|thousand|[KMB])?"
    r"(?:\s*(?:-|to)\s*(?:USD|EUR|GBP|CNY|RMB|HKD|SGD|CAD|AUD|CHF|JPY)?\s*"
    r"(?P<hi>\d+(?:,\d{3})*(?:\.\d+)?)\s*(?P<u2>billion|million|thousand|[KMB])?)?"
    r"(?![A-Za-z])",
    re.IGNORECASE,
)
_EN_SYM_BUDGET_RE = re.compile(
    r"(?P<prefix>up\s+to|maximum\s+of|max\.?|at\s+least|minimum\s+of)?\s*"
    r"(?P<sym>[$€£])\s*"
    r"(?P<lo>\d+(?:,\d{3})*(?:\.\d+)?)\s*(?P<u1>billion|million|thousand|[KMB])?"
    r"(?:\s*(?:-|to)\s*[$€£]?\s*(?P<hi>\d+(?:,\d{3})*(?:\.\d+)?)\s*"
    r"(?P<u2>billion|million|thousand|[KMB])?)?(?![A-Za-z])",
    re.IGNORECASE,
)
_AGENCY_CN_RE = re.compile(
    r"(?:发布机构|采购人|招标人|主办单位|主管单位|发布单位|发文机关|资助机构)"
    r"[\s:\uff1a]+([^\r\n;\uff1b\u3002]{2,120})"
)
_AGENCY_EN_RE = re.compile(
    r"(?:issuing\s+agency|contracting\s+authority|funding\s+agency|sponsoring\s+agency|"
    r"published\s+by)\s*:\s*([^\r\n;.]{2,120})",
    re.IGNORECASE,
)
_REGION_RE = re.compile(
    r"(?:适用地区|所属地区|管辖范围|地区|region|jurisdiction)[\s:\uff1a]+([^\r\n;\uff1b\u3002,]{2,60})",
    re.IGNORECASE,
)
_ELIGIBILITY_KEYWORDS = (
    "中小企业",
    "小微企业",
    "高新技术企业",
    "专精特新",
    "独立法人",
    "高校",
    "科研院所",
    "科研机构",
    "科技型中小企业",
    "ISO27001",
    "SME",
    "small business",
    "startup",
    "university",
    "research institution",
    "non-profit",
    "consortium",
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
    queue: list[Any] = [data]
    nodes: list[dict[str, Any]] = []
    seen = 0
    while queue and seen < MAX_JSONLD_NODES:
        current = queue.pop(0)
        seen += 1
        if isinstance(current, dict):
            nodes.append(current)
            for value in current.values():
                if isinstance(value, (dict, list)):
                    queue.append(value)
        elif isinstance(current, list):
            queue.extend(item for item in current if isinstance(item, (dict, list)))
    return nodes


def _is_job_posting(node: dict[str, Any]) -> bool:
    node_type = node.get("@type")
    if isinstance(node_type, str):
        return node_type.casefold() == "jobposting"
    if isinstance(node_type, list):
        return any(isinstance(item, str) and item.casefold() == "jobposting" for item in node_type)
    return False


def _decimal_of(value: Any) -> Decimal | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float, str)):
        try:
            parsed = Decimal(str(value))
        except InvalidOperation:
            return None
        if not parsed.is_finite() or parsed < 0 or parsed > Decimal("10000000"):
            return None
        return parsed.quantize(Decimal("0.01"))
    return None


def _int_of(value: Any, minimum: int, maximum: int) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    parsed = int(value)
    if not minimum <= parsed <= maximum:
        return None
    return parsed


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
    if not posting:
        return ()
    raw = posting.get("skills")
    items: list[str] = []
    if isinstance(raw, str):
        items = [part for part in raw.split(",")]
    elif isinstance(raw, list):
        items = [part for part in raw if isinstance(part, str)]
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
    if not isinstance(value, str):
        return None
    return _published(value)


def _client_metadata(posting: dict[str, Any] | None) -> dict[str, Any]:
    if not posting:
        return {}
    metadata: dict[str, Any] = {}
    organization = posting.get("hiringOrganization")
    if isinstance(organization, dict):
        name = _text(organization.get("name"))
        if name:
            metadata["client_name"] = name[:MAX_CLIENT_NAME]
    rating = posting.get("clientRating")
    if (
        not isinstance(rating, bool)
        and isinstance(rating, (int, float))
        and 0 <= float(rating) <= 5
    ):
        metadata["client_rating"] = round(float(rating), 2)
    count = _int_of(posting.get("clientReviewCount"), 0, 1_000_000_000)
    if count is not None:
        metadata["client_review_count"] = count
    meetings = _int_of(posting.get("requiredMeetings"), 0, 1000)
    if meetings is not None:
        metadata["required_meetings"] = meetings
    maintenance = _bool_of(posting.get("maintenanceRequired"))
    if maintenance is not None:
        metadata["maintenance_required"] = maintenance
    return metadata


def _build_utc(
    year: int, month: int, day: int, hh: int = 23, mm: int = 59, ss: int = 59
) -> datetime | None:
    try:
        return datetime(year, month, day, hh, mm, ss, tzinfo=UTC)
    except ValueError:
        return None


def _month_number(token: str) -> int | None:
    key = token.strip().lower()[:3]
    return next((num for abbr, num in _MONTH_MAP if abbr == key), None)


def extract_bilingual_deadline(text: str) -> datetime | None:
    """Deterministically parse explicitly labeled CN/EN deadline dates into UTC."""
    if match := _CN_DEADLINE_RE.search(text):
        y = int(match.group("y1") or match.group("y2"))
        m = int(match.group("m1") or match.group("m2"))
        d = int(match.group("d1") or match.group("d2"))
        if match.group("hh") is not None:
            return _build_utc(
                y, m, d, int(match.group("hh")), int(match.group("mm")), int(match.group("ss") or 0)
            )
        return _build_utc(y, m, d)
    if match := _EN_DEADLINE_ISO_RE.search(text):
        y, m, d = int(match.group("y")), int(match.group("m")), int(match.group("d"))
        if match.group("hh") is not None:
            return _build_utc(
                y, m, d, int(match.group("hh")), int(match.group("mm")), int(match.group("ss") or 0)
            )
        return _build_utc(y, m, d)
    for pattern in (_EN_DEADLINE_MDY_RE, _EN_DEADLINE_DMY_RE):
        if match := pattern.search(text):
            month = _month_number(match.group("mon"))
            if month is not None:
                return _build_utc(int(match.group("y")), month, int(match.group("d")))
    if match := _CN_BEFORE_DATE_RE.search(text):
        y, m, d = int(match.group("y")), int(match.group("m")), int(match.group("d"))
        if match.group("hh") is not None:
            return _build_utc(y, m, d, int(match.group("hh")), int(match.group("mm")), 0)
        return _build_utc(y, m, d)
    return None


def _unit_multiplier(unit: str | None) -> Decimal:
    if not unit:
        return Decimal(1)
    norm = unit.strip().lower()
    if norm in {"万", "万元"}:
        return Decimal("10000")
    if norm in {"亿", "亿元"}:
        return Decimal("100000000")
    if norm in {"k", "thousand"}:
        return Decimal("1000")
    if norm in {"m", "million"}:
        return Decimal("1000000")
    if norm in {"b", "billion"}:
        return Decimal("1000000000")
    return Decimal(1)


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


def _apply_budget_prefix(
    prefix: str | None, lo: Decimal | None, hi: Decimal | None
) -> tuple[Decimal | None, Decimal | None]:
    if lo is None:
        return None, None
    if hi is not None:
        return (lo, hi) if lo <= hi else (hi, lo)
    p = (prefix or "").strip().lower()
    if p in {"最高资助", "最高限价", "不超过", "最高", "up to", "maximum of", "max", "max."}:
        return None, lo
    if p in {"不低于", "不少于", "at least", "minimum of"}:
        return lo, None
    return lo, lo


def extract_bilingual_budget(text: str) -> tuple[Decimal | None, Decimal | None, str | None]:
    """Deterministically extract CN/EN policy, tender, or grant funding amounts."""
    cn_ccy = (("美元", "USD"), ("欧元", "EUR"), ("港元", "HKD"), ("英镑", "GBP"))
    for unit_match in _CN_UNIT_BUDGET_RE.finditer(text):
        unit = unit_match.group("unit")
        if unit in {"万", "亿"} and not (
            unit_match.group("prefix") or unit_match.group("sym") or unit_match.group("ccy")
        ):
            continue
        lo = _scaled_amount(unit_match.group("lo"), unit)
        hi = _scaled_amount(unit_match.group("hi"), unit)
        bmin, bmax = _apply_budget_prefix(unit_match.group("prefix"), lo, hi)
        raw_c = unit_match.group("ccy") or ""
        ccy = next((code for zh, code in cn_ccy if zh == raw_c), "CNY")
        return bmin, bmax, ccy if (bmin is not None or bmax is not None) else None
    if match := _CN_YUAN_BUDGET_RE.search(text):
        lo, hi = _scaled_amount(match.group("lo"), None), _scaled_amount(match.group("hi"), None)
        bmin, bmax = _apply_budget_prefix(match.group("prefix"), lo, hi)
        return bmin, bmax, "CNY" if (bmin is not None or bmax is not None) else None
    if match := _YEN_SYMBOL_BUDGET_RE.search(text):
        u = match.group("unit")
        lo, hi = _scaled_amount(match.group("lo"), u), _scaled_amount(match.group("hi"), u)
        bmin, bmax = _apply_budget_prefix(match.group("prefix"), lo, hi)
        return bmin, bmax, "CNY" if (bmin is not None or bmax is not None) else None
    if match := _EN_CODE_BUDGET_RE.search(text):
        u1, u2 = match.group("u1"), match.group("u2") or match.group("u1")
        lo, hi = _scaled_amount(match.group("lo"), u1), _scaled_amount(match.group("hi"), u2)
        bmin, bmax = _apply_budget_prefix(match.group("prefix"), lo, hi)
        code = match.group("ccy").upper()
        ccy = "CNY" if code == "RMB" else code
        return bmin, bmax, ccy if (bmin is not None or bmax is not None) else None
    if match := _EN_SYM_BUDGET_RE.search(text):
        u1, u2 = match.group("u1"), match.group("u2") or match.group("u1")
        lo, hi = _scaled_amount(match.group("lo"), u1), _scaled_amount(match.group("hi"), u2)
        bmin, bmax = _apply_budget_prefix(match.group("prefix"), lo, hi)
        sym = match.group("sym")
        ccy = "USD" if sym == "$" else ("EUR" if sym == "€" else "GBP")
        return bmin, bmax, ccy if (bmin is not None or bmax is not None) else None
    return None, None, None


def _extract_agency(text: str) -> str | None:
    for pattern in (_AGENCY_CN_RE, _AGENCY_EN_RE):
        if match := pattern.search(text):
            cleaned = _text(match.group(1))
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
    combined = f"{title}\n{description}"
    if budget_min is None and budget_max is None and currency is None:
        budget_min, budget_max, currency = extract_bilingual_budget(combined)
    delivery = None
    if posting:
        raw_delivery = _text(posting.get("deliveryType"))
        delivery = raw_delivery[:MAX_DELIVERY_TYPE] if raw_delivery else None
    published_at = candidate.published_at
    if published_at is None:
        published_at = _iso_datetime(posting.get("datePosted")) if posting else None
    deadline = _iso_datetime(posting.get("validThrough")) if posting else None
    if deadline is None:
        deadline = extract_bilingual_deadline(combined)
    _augment_policy_metadata(
        metadata, combined, allow_region=(profile_version != PROFILE_VERSION or posting is None)
    )
    effort = _decimal_of(posting.get("estimatedEffortHours")) if posting else None
    facts = OpportunityFacts(
        title=title[:MAX_TITLE],
        description=description,
        source_url=canonical,
        platform=_host(canonical),
        budget_min=budget_min,
        budget_max=budget_max,
        currency=currency,
        skills=_skills(posting),
        deadline=deadline,
        published_at=published_at,
        estimated_effort_hours=effort,
        delivery_type=delivery,
        required_meetings=metadata.get("required_meetings"),
        maintenance_required=metadata.get("maintenance_required"),
    )
    return ExtractedOpportunity(facts=facts, client_metadata=metadata)
