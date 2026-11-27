"""Bilingual (CN/EN) Policy, Tender & Grant preset catalog (pure domain, zero I/O)."""

from __future__ import annotations

import ipaddress
from dataclasses import dataclass
from typing import Literal
from urllib.parse import urlsplit

PresetLanguage = Literal["zh", "en", "bilingual"]
DisplayLanguage = Literal["zh", "en"]
PresetSourceType = Literal["rss", "url"]
PresetSourceFamily = Literal["policy", "opportunity", "academic"]
PresetRadarType = Literal["policy", "opportunity", "academic", "business", "market"]
PresetRegion = Literal["global", "us", "eu", "un", "cn"]
PresetDiscoveryMode = Literal["single_page", "same_path", "same_domain"]

ALLOWED_SOURCE_TYPES: frozenset[str] = frozenset({"rss", "url"})
ALLOWED_SOURCE_FAMILIES: frozenset[str] = frozenset({"policy", "opportunity", "academic"})
ALLOWED_RADAR_TYPES: frozenset[str] = frozenset(
    {"policy", "opportunity", "academic", "business", "market"}
)
ALLOWED_REGIONS: frozenset[str] = frozenset({"global", "us", "eu", "un", "cn"})
ALLOWED_LANGUAGES: frozenset[str] = frozenset({"zh", "en", "bilingual"})
ALLOWED_DISCOVERY_MODES: frozenset[str] = frozenset({"single_page", "same_path", "same_domain"})
ALLOWED_HTTPS_PORTS: frozenset[int] = frozenset({80, 443})
MIN_POLL_INTERVAL_MINUTES, MAX_POLL_INTERVAL_MINUTES = 15, 10_080
MAX_RADAR_KEYWORDS = 50
_RSS_MIMES = ("application/rss+xml", "application/atom+xml", "application/xml", "text/xml")
_URL_MIMES = ("text/html", "application/pdf", *_RSS_MIMES)
_FORBIDDEN_HOSTS: frozenset[str] = frozenset(
    "localhost localhost.localdomain metadata.google.internal metadata.google "
    "instance-data instance-data.ec2.internal metadata.azure.internal metadata.aws.internal".split()
)


def _norm(value: str | None) -> str | None:
    return value.strip().lower() if value else None


def _dedupe_terms(terms: tuple[str, ...]) -> tuple[str, ...]:
    seen: set[str] = set()
    ordered: list[str] = []
    for raw in terms:
        item = raw.strip()
        if item and item.casefold() not in seen:
            seen.add(item.casefold())
            ordered.append(item)
    return tuple(ordered)


@dataclass(frozen=True, slots=True)
class SourcePreset:
    """Immutable public source preset compatible with SourceCreate invariants."""

    preset_id: str
    name_zh: str
    name_en: str
    description_zh: str
    description_en: str
    url: str
    source_type: PresetSourceType
    source_family: PresetSourceFamily
    region: PresetRegion
    language: PresetLanguage
    poll_interval_minutes: int
    keywords_zh: tuple[str, ...]
    keywords_en: tuple[str, ...]
    official_agency: str
    tags: tuple[str, ...] = ()
    discovery_mode: PresetDiscoveryMode = "single_page"
    allow_paths: tuple[str, ...] = ()

    def localized_name(self, lang: DisplayLanguage = "zh") -> str:
        return self.name_zh if lang == "zh" else self.name_en

    def localized_description(self, lang: DisplayLanguage = "zh") -> str:
        return self.description_zh if lang == "zh" else self.description_en

    def localized_keywords(self, lang: PresetLanguage = "bilingual") -> tuple[str, ...]:
        if lang != "bilingual":
            return self.keywords_zh if lang == "zh" else self.keywords_en
        return _dedupe_terms((*self.keywords_zh, *self.keywords_en))

    def searchable_text(self) -> str:
        parts = (self.preset_id, self.name_zh, self.name_en, self.description_zh)
        extra = (self.description_en, self.official_agency, *self.keywords_zh, *self.keywords_en)
        return " ".join((*parts, *extra, *self.tags)).casefold()

    def default_acquisition_profile(self) -> dict[str, object]:
        """Return a bounded AcquisitionProfileV1-compatible dict for this preset."""
        rss = self.source_type == "rss"
        return {
            "content_profile": "feed" if rss else "listing",
            "resource_budget": {
                "max_requests": 10 if rss else 40,
                "max_pages": 1 if rss else 25,
                "max_depth": 0 if rss else 1,
                "max_duration_seconds": 120 if rss else 180,
                "max_concurrency": 1 if rss else 2,
                "max_browser_pages": 0,
                "max_retries_per_target": 2,
                "max_total_bytes": 5_242_880 if rss else 20_971_520,
            },
            "site_policy": {
                "allowed_content_types": list(_RSS_MIMES if rss else _URL_MIMES),
                "allow_paths": [] if rss else list(self.allow_paths),
            },
        }

    def to_source_payload(self, lang: DisplayLanguage = "zh") -> dict[str, object]:
        return {
            "name": self.localized_name(lang),
            "source_type": self.source_type,
            "url": self.url,
            "poll_interval_minutes": self.poll_interval_minutes,
            "source_family": self.source_family,
            "discovery_mode": self.discovery_mode,
            "acquisition_profile": self.default_acquisition_profile(),
        }


@dataclass(frozen=True, slots=True)
class RadarPreset:
    """Immutable bilingual radar template compatible with RadarCreate invariants."""

    preset_id: str
    name_zh: str
    name_en: str
    description_zh: str
    description_en: str
    goal_zh: str
    goal_en: str
    radar_type: PresetRadarType
    region: PresetRegion
    language: PresetLanguage
    categories: tuple[str, ...]
    keywords_zh: tuple[str, ...]
    keywords_en: tuple[str, ...]
    notification_threshold: int
    recommended_source_ids: tuple[str, ...]
    evaluation_profile: str = "policy-tender-grant-v1"

    def localized_name(self, lang: DisplayLanguage = "zh") -> str:
        return self.name_zh if lang == "zh" else self.name_en

    def localized_description(self, lang: DisplayLanguage = "zh") -> str:
        return self.description_zh if lang == "zh" else self.description_en

    def localized_goal(self, lang: DisplayLanguage = "zh") -> str:
        return self.goal_zh if lang == "zh" else self.goal_en

    def localized_keywords(self, lang: PresetLanguage = "bilingual") -> tuple[str, ...]:
        if lang == "zh":
            return self.keywords_zh
        if lang == "en":
            return self.keywords_en
        return _dedupe_terms((*self.keywords_zh, *self.keywords_en))[:MAX_RADAR_KEYWORDS]

    def searchable_text(self) -> str:
        text = f"{self.preset_id} {self.name_zh} {self.name_en} {self.description_zh}"
        extra = f"{self.description_en} {self.goal_zh} {self.goal_en}"
        terms = " ".join((*self.categories, *self.keywords_zh, *self.keywords_en))
        return f"{text} {extra} {terms}".casefold()

    def to_radar_payload(
        self, lang: DisplayLanguage = "zh", *, keyword_language: PresetLanguage = "bilingual"
    ) -> dict[str, object]:
        return {
            "name": self.localized_name(lang),
            "description": self.localized_description(lang),
            "goal": self.localized_goal(lang),
            "radar_type": self.radar_type,
            "categories": list(self.categories),
            "keywords": list(self.localized_keywords(keyword_language)),
            "notification_threshold": self.notification_threshold,
        }


def _is_global_ip(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    a: ipaddress.IPv4Address | ipaddress.IPv6Address = (
        address.ipv4_mapped
        if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None
        else address
    )
    bad = not a.is_global or a.is_loopback or a.is_private or a.is_link_local
    bad = bad or a.is_multicast or a.is_reserved or a.is_unspecified
    return not (bad or getattr(a, "is_site_local", False))


def validate_preset_url(url: str) -> None:
    """Validate that a preset URL is a safe public HTTPS target (ports 80/443, no userinfo)."""
    bad_chars = any(ord(ch) < 32 or 127 <= ord(ch) <= 159 for ch in url)
    if not url or url != url.strip() or len(url) > 2048 or bad_chars:
        raise ValueError("Preset URL must be bounded and free of control characters")
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        raise ValueError("Preset URL has an invalid port") from None
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        raise ValueError("Preset URL must use https with a valid hostname")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise ValueError("Preset URL must not contain userinfo")
    if (port if port is not None else 443) not in ALLOWED_HTTPS_PORTS:
        raise ValueError("Preset URL port must be 80 or 443")
    hostname = parsed.hostname.rstrip(".").lower()
    if hostname in _FORBIDDEN_HOSTS or hostname.endswith((".internal", ".local", ".localhost")):
        raise ValueError("Preset URL host is forbidden")
    try:
        address = ipaddress.ip_address(hostname)
    except ValueError:
        if "." not in hostname:
            raise ValueError("Preset URL must use a public domain name") from None
        return
    if not _is_global_ip(address):
        raise ValueError("Preset URL IP address must be globally routable")


def _validate_allow_paths(url: str, allow_paths: tuple[str, ...]) -> None:
    seed_path = urlsplit(url).path or "/"
    for prefix in allow_paths:
        bad = any(ord(ch) < 32 or ord(ch) == 127 for ch in prefix)
        if not prefix.startswith("/") or bad or any(ch in prefix for ch in "*?#\\"):
            raise ValueError(f"invalid allow_paths prefix: {prefix!r}")
    if allow_paths and not any(seed_path.startswith(prefix) for prefix in allow_paths):
        raise ValueError("seed URL path must match at least one allow_paths prefix")


def validate_source_preset(preset: SourcePreset) -> None:
    """Validate every invariant of a single ``SourcePreset``."""
    if not preset.preset_id.strip() or not preset.official_agency.strip():
        raise ValueError("preset_id and official_agency must not be blank")
    if not (1 <= len(preset.name_zh.strip()) <= 160 and 1 <= len(preset.name_en.strip()) <= 160):
        raise ValueError("bilingual names must be 1..160 characters")
    if not preset.description_zh.strip() or not preset.description_en.strip():
        raise ValueError("bilingual descriptions are required")
    validate_preset_url(preset.url)
    bad_enum = (
        preset.source_type not in ALLOWED_SOURCE_TYPES
        or preset.source_family not in ALLOWED_SOURCE_FAMILIES
        or preset.region not in ALLOWED_REGIONS
        or preset.language not in ALLOWED_LANGUAGES
        or preset.discovery_mode not in ALLOWED_DISCOVERY_MODES
    )
    if bad_enum:
        raise ValueError("source_type, source_family, region, language, or discovery_mode invalid")
    if not MIN_POLL_INTERVAL_MINUTES <= preset.poll_interval_minutes <= MAX_POLL_INTERVAL_MINUTES:
        raise ValueError("poll_interval_minutes must be between 15 and 10080")
    if not preset.keywords_zh or not preset.keywords_en:
        raise ValueError("bilingual keywords are required")
    if preset.source_type == "rss" and preset.discovery_mode != "single_page":
        raise ValueError("RSS presets must use single_page discovery_mode")
    if preset.source_type == "url" and preset.discovery_mode == "single_page":
        raise ValueError("URL list portal presets must use bounded same_path or same_domain")
    if preset.source_type == "url" and not preset.allow_paths:
        raise ValueError("URL list portal presets must declare explicit allow_paths")
    _validate_allow_paths(preset.url, preset.allow_paths)


def validate_radar_preset(
    preset: RadarPreset, *, known_source_ids: frozenset[str] | None = None
) -> None:
    """Validate every invariant of a single ``RadarPreset``."""
    if not preset.preset_id.strip():
        raise ValueError("preset_id must not be blank")
    if not (1 <= len(preset.name_zh.strip()) <= 120 and 1 <= len(preset.name_en.strip()) <= 120):
        raise ValueError("bilingual names must be 1..120 characters")
    if not (1 <= len(preset.goal_zh.strip()) <= 4000 and 1 <= len(preset.goal_en.strip()) <= 4000):
        raise ValueError("bilingual goals must be 1..4000 characters")
    if not preset.description_zh.strip() or not preset.description_en.strip():
        raise ValueError("bilingual descriptions are required")
    bad_enum = (
        preset.radar_type not in ALLOWED_RADAR_TYPES
        or preset.region not in ALLOWED_REGIONS
        or preset.language not in ALLOWED_LANGUAGES
    )
    if bad_enum:
        raise ValueError("radar_type, region, or language is unsupported")
    if not 0 <= preset.notification_threshold <= 100 or not 1 <= len(preset.categories) <= 20:
        raise ValueError("notification_threshold or categories count is invalid")
    if not preset.keywords_zh or not preset.keywords_en:
        raise ValueError("bilingual keywords are required")
    if len(_dedupe_terms((*preset.keywords_zh, *preset.keywords_en))) > MAX_RADAR_KEYWORDS:
        raise ValueError("combined keywords exceed limit")
    if not preset.recommended_source_ids:
        raise ValueError("recommended_source_ids must not be empty")
    if known_source_ids is not None:
        unknown = [sid for sid in preset.recommended_source_ids if sid not in known_source_ids]
        if unknown:
            raise ValueError(f"unknown recommended_source_ids: {', '.join(unknown)}")


def _split(raw: str) -> tuple[str, ...]:
    return tuple(item for item in raw.split("|") if item)


_SMeta = tuple[
    PresetSourceType, PresetSourceFamily, PresetRegion, PresetLanguage, int, PresetDiscoveryMode
]
_RMeta = tuple[PresetRadarType, PresetRegion, PresetLanguage, int]


def _s(
    id_url: str,
    names: tuple[str, str],
    descs: tuple[str, str],
    meta: _SMeta,
    kws: tuple[str, str],
    tail: str,
) -> SourcePreset:
    pid, url = id_url.split("::", 1)
    nz, ne = names
    dz, de = descs
    kz, ke = _split(kws[0]), _split(kws[1])
    ag, tg, ap = tail.split("::", 2)
    return SourcePreset(
        pid, nz, ne, dz, de, url, *meta[:5], kz, ke, ag, _split(tg), meta[5], _split(ap)
    )


def _r(
    pid: str,
    names: tuple[str, str],
    descs: tuple[str, str],
    goals: tuple[str, str],
    meta: _RMeta,
    cats: str,
    kws: tuple[str, str],
    sources: str,
) -> RadarPreset:
    nz, ne = names
    dz, de = descs
    gz, ge = goals
    kz, ke = _split(kws[0]), _split(kws[1])
    return RadarPreset(
        pid, nz, ne, dz, de, gz, ge, *meta[:3], _split(cats), kz, ke, meta[3], _split(sources)
    )


SOURCE_PRESETS: tuple[SourcePreset, ...] = (
    _s(
        "us-nsf-upcoming-deadlines::https://www.nsf.gov/rss/rss_www_funding_upcoming.xml",
        ("美国 NSF 即将截止资助项目 (RSS)", "NSF Upcoming Funding Deadlines (RSS)"),
        ("NSF 即将截止的联邦资助项目 RSS。", "Official NSF upcoming grant deadlines RSS."),
        ("rss", "opportunity", "us", "en", 60, "single_page"),
        ("联邦拨款|资助机会|申报截止", "federal grant|funding opportunity|deadline"),
        "National Science Foundation::grant|federal|deadline|rss::",
    ),
    _s(
        "us-sam-gov-opportunities::https://sam.gov/opportunities",
        ("美国 SAM.gov 联邦采购招标平台", "SAM.gov Federal Contract Opportunities"),
        ("美国联邦总务署官方合同采购门户。", "Official U.S. GSA federal RFP portal."),
        ("url", "opportunity", "us", "en", 120, "same_domain"),
        ("美国政府采购|联邦招标|RFP", "federal procurement|solicitation|RFP"),
        "U.S. GSA (SAM.gov)::tender|procurement|federal::/opportunities|/opp/",
    ),
    _s(
        "us-nih-grants-guide::https://grants.nih.gov/grants/guide/newsfeed/fundingopps.xml",
        ("美国 NIH 医学基金指南 (RSS)", "NIH Guide for Grants & Contracts (RSS)"),
        ("美国国立卫生研究院官方科研基金 RSS。", "Official NIH biomedical grants RSS."),
        ("rss", "academic", "us", "en", 120, "single_page"),
        ("NIH基金|生物医药资助|科研经费", "NIH grant|biomedical funding|R01"),
        "National Institutes of Health::grant|research|rss::",
    ),
    _s(
        "us-nsf-funding::https://www.nsf.gov/rss/rss_www_funding.xml",
        ("美国 NSF 科学基金资助 (RSS)", "NSF Funding Opportunities (RSS)"),
        ("美国国家科学基金会 STEM 与 SBIR RSS。", "Official NSF STEM & SBIR grants RSS."),
        ("rss", "academic", "us", "en", 120, "single_page"),
        ("NSF基金|基础研究资助|SBIR", "NSF funding|research grant|SBIR"),
        "National Science Foundation::grant|research|rss::",
    ),
    _s(
        "us-federal-register::https://www.federalregister.gov/api/v1/documents.rss",
        ("美国联邦公报每日政策 (RSS)", "U.S. Federal Register Policy (RSS)"),
        ("美国联邦公报每日行政法规与政策 RSS。", "Official daily U.S. rules & policy RSS."),
        ("rss", "policy", "us", "en", 60, "single_page"),
        ("联邦公报|合规法规|产业监管", "federal register|regulation|compliance"),
        "Office of the Federal Register::policy|regulation|rss::",
    ),
    _s(
        "eu-ted-tenders::https://ted.europa.eu/en/search/result",
        ("欧盟 TED 公共采购招标平台", "EU Tenders Electronic Daily (TED)"),
        ("欧盟官方公共采购期刊与欧洲招标公告。", "Official EU public procurement journal."),
        ("url", "opportunity", "eu", "en", 120, "same_domain"),
        ("欧盟招标|欧洲政府采购|TED", "EU tender|public procurement|TED"),
        "EU Publications Office::tender|procurement|eu::/en/search/result|/en/notice/",
    ),
    _s(
        "eu-funding-tenders::https://ec.europa.eu/info/funding-tenders/opportunities/portal/screen/opportunities/calls-for-proposals",
        ("欧盟委员会 Funding & Tenders 门户", "EC Funding & Tenders Portal"),
        ("欧盟 Horizon Europe 科研创新资助门户。", "Official Horizon Europe grant portal."),
        ("url", "academic", "eu", "en", 180, "same_domain"),
        ("地平线欧洲|欧盟科研资助|项目征集", "Horizon Europe|EU grant|call for proposals"),
        "European Commission::grant|research|eu::/info/funding-tenders/opportunities/",
    ),
    _s(
        "un-ungm-notices::https://www.ungm.org/Public/Notice",
        ("联合国全球采购市场 (UNGM)", "UN Global Marketplace (UNGM) Notices"),
        ("联合国各机构统一招标采购公告门户。", "Unified procurement portal for UN."),
        ("url", "opportunity", "un", "en", 120, "same_path"),
        ("联合国采购|国际招标|UNGM", "UN procurement|UNGM|international tender"),
        "United Nations (UNGM)::tender|procurement|un::/Public/Notice",
    ),
    _s(
        "global-worldbank-procurement::https://projects.worldbank.org/en/projects-operations/procurement",
        ("世界银行全球项目采购招标", "World Bank Global Procurement Notices"),
        ("世界银行资助基础设施与咨询采购公告。", "World Bank funded project tenders."),
        ("url", "opportunity", "global", "en", 180, "same_path"),
        ("世界银行招标|国际咨询采购|多边项目", "World Bank procurement|consulting tender|IFB"),
        "The World Bank Group::tender|procurement|global::/en/projects-operations/procurement",
    ),
    _s(
        "cn-gov-policy-library::https://www.gov.cn/zhengce/zuixin/",
        ("中国政府网中央最新政策库", "State Council Central Policy Library"),
        ("国务院及部委公开发布的产业与财政政策。", "Official State Council policy portal."),
        ("url", "policy", "cn", "zh", 60, "same_path"),
        ("国务院政策|中央文件|财政补贴", "State Council policy|China policy|subsidy"),
        "中华人民共和国中央人民政府::policy|central|cn::/zhengce/",
    ),
    _s(
        "cn-miit-policy::https://www.miit.gov.cn/zwgk/zcwj/",
        ("工信部产业政策与专精特新", "MIIT Industrial Policy & SME Grants"),
        ("工信部智能制造、AI 与专精特新申报文件。", "MIIT industrial & SME grant notices."),
        ("url", "policy", "cn", "zh", 120, "same_domain"),
        ("工信部|专精特新|专项申报", "MIIT|industrial grant|SME subsidy"),
        "工业和信息化部 (MIIT)::policy|grant|cn::/zwgk/|/jgsj/",
    ),
    _s(
        "cn-nsfc-grants::https://www.nsfc.gov.cn/publish/portal0/tab434/",
        ("国家自然科学基金委项目指南", "NSFC National Research Grant Calls"),
        ("国家自然科学基金委申报指南与资助公告。", "Official NSFC research grant calls."),
        ("url", "academic", "cn", "zh", 180, "same_path"),
        ("国家自然科学基金|科研项目指南|重点专项", "NSFC|China research grant|funding call"),
        "国家自然科学基金委员会::grant|research|cn::/publish/portal0/",
    ),
    _s(
        "cn-ccgp-tenders::https://www.ccgp.gov.cn/cggg/zygg/",
        ("中国政府采购网中央招标公告", "China Government Procurement (CCGP)"),
        ("财政部指定中国政府采购网公开招标与更正。", "Official MOF public tenders portal."),
        ("url", "opportunity", "cn", "zh", 60, "same_path"),
        ("政府采购|公开招标|更正公告", "China procurement|CCGP|public tender"),
        "中国政府采购网 (财政部)::tender|procurement|cn::/cggg/",
    ),
    _s(
        "cn-gd-provincial-policy::https://www.gd.gov.cn/zwgk/wjk/qbwj/",
        ("广东省人民政府省级政策库", "Guangdong Provincial Policy Portal"),
        ("广东省官方政策库与大湾区科创补贴。", "Guangdong Greater Bay Area subsidies."),
        ("url", "policy", "cn", "zh", 180, "same_path"),
        ("广东政策|大湾区补贴|科技创新券", "Guangdong policy|GBA subsidy|provincial grant"),
        "广东省人民政府::policy|provincial|cn::/zwgk/wjk/",
    ),
)

RADAR_PRESETS: tuple[RadarPreset, ...] = (
    _r(
        "cn-central-provincial-policy",
        ("中国中央与省级产业政策雷达", "China Central & Provincial Policy Radar"),
        ("监控国务院、工信部与重点省份补贴政策。", "Monitor Chinese central/provincial subsidies."),
        ("捕捉产业补贴、专精特新资质与监管变动。", "Detect Chinese subsidy calls and deadlines."),
        ("policy", "cn", "zh", 78),
        "industrial_policy|subsidy|compliance|regional_incentive",
        ("产业补贴|专精特新|专项申报|财政扶持", "China subsidy|industrial policy|grant"),
        "cn-gov-policy-library|cn-miit-policy|cn-gd-provincial-policy",
    ),
    _r(
        "cn-public-procurement-tender",
        ("中国政府采购与招投标雷达", "China Public Procurement & Tender Radar"),
        ("追踪中国政府采购网公开招标与更正公告。", "Track Chinese public tenders & amendments."),
        ("筛选高预算、资质匹配的公开招标与变更项。", "Identify active high-fit Chinese tenders."),
        ("opportunity", "cn", "zh", 80),
        "public_tender|amendment|digital_gov|consulting",
        ("公开招标|政府采购|预算金额|更正公告", "public tender|procurement|RFP|amendment"),
        "cn-ccgp-tenders|cn-miit-policy",
    ),
    _r(
        "us-federal-grants-tenders",
        ("美国联邦基金与政府采购雷达", "US Federal Grants & Procurement Radar"),
        ("聚合 NSF、SAM.gov、NIH 与联邦公报。", "Aggregate NSF, SAM.gov, NIH & Federal Register."),
        ("识别联邦基金、SBIR、采购 RFP 及监管法规。", "Surface U.S. grants, SBIR calls, and RFPs."),
        ("opportunity", "us", "en", 80),
        "federal_grant|contract_tender|research_funding|regulation",
        ("联邦基金|联邦采购|SBIR|美国法规", "federal grant|NOFO|SAM.gov|RFP|SBIR"),
        "us-nsf-upcoming-deadlines|us-sam-gov-opportunities|us-nih-grants-guide|us-nsf-funding|us-federal-register",
    ),
    _r(
        "eu-un-global-tenders-grants",
        ("欧盟与联合国国际招标雷达", "EU & UN International Tenders Radar"),
        ("覆盖欧盟 TED、EC 资助、UNGM 与世界银行。", "Cover EU TED, EC Grants, UNGM & World Bank."),
        ("挖掘跨境政府采购、国际咨询与欧盟基金。", "Track cross-border EU, UN & World Bank calls."),
        ("opportunity", "global", "bilingual", 80),
        "international_tender|eu_grant|un_procurement|development_aid",
        ("欧盟招标|联合国采购|世界银行|地平线欧洲", "EU TED|Horizon Europe|UNGM|World Bank"),
        "eu-ted-tenders|eu-funding-tenders|un-ungm-notices|global-worldbank-procurement",
    ),
    _r(
        "global-research-funding-grants",
        ("全球科研资助与学术基金雷达", "Global Research & Academic Grant Radar"),
        ("整合中美欧核心科研基金源并服务研发团队。", "Unify CN/US/EU research grant portals."),
        ("跟踪自然科学基金与国际联合研发截止期。", "Monitor domestic & global R&D grant calls."),
        ("academic", "global", "bilingual", 75),
        "academic_grant|rd_funding|international_collab|fellowship",
        (
            "国家自然科学基金|科研资助|国际合作|基金指南",
            "research grant|NSFC|NIH|NSF|Horizon Europe",
        ),
        "cn-nsfc-grants|us-nih-grants-guide|us-nsf-funding|us-nsf-upcoming-deadlines|eu-funding-tenders",
    ),
)


def get_source_preset(preset_id: str) -> SourcePreset | None:
    needle = preset_id.strip()
    return next((p for p in SOURCE_PRESETS if p.preset_id == needle), None) if needle else None


def get_radar_preset(preset_id: str) -> RadarPreset | None:
    needle = preset_id.strip()
    return next((p for p in RADAR_PRESETS if p.preset_id == needle), None) if needle else None


def list_source_presets(
    *,
    region: str | None = None,
    source_family: str | None = None,
    source_type: str | None = None,
    language: str | None = None,
    tag: str | None = None,
    query: str | None = None,
) -> tuple[SourcePreset, ...]:
    """Filter curated source presets purely by optional criteria."""
    r, f, t, lang, tg = map(_norm, (region, source_family, source_type, language, tag))
    q = query.strip().casefold() if query else None
    return tuple(
        p
        for p in SOURCE_PRESETS
        if (not r or p.region == r)
        and (not f or p.source_family == f)
        and (not t or p.source_type == t)
        and (not lang or p.language == lang)
        and (not tg or tg in {item.lower() for item in p.tags})
        and (not q or q in p.searchable_text())
    )


def list_radar_presets(
    *,
    region: str | None = None,
    radar_type: str | None = None,
    language: str | None = None,
    query: str | None = None,
) -> tuple[RadarPreset, ...]:
    """Filter curated radar presets purely by optional criteria."""
    r, rt, lang = map(_norm, (region, radar_type, language))
    q = query.strip().casefold() if query else None
    return tuple(
        p
        for p in RADAR_PRESETS
        if (not r or p.region == r)
        and (not rt or p.radar_type == rt)
        and (not lang or p.language == lang)
        and (not q or q in p.searchable_text())
    )


def sources_for_radar_preset(radar_preset_id: str) -> tuple[SourcePreset, ...]:
    """Resolve the ordered recommended ``SourcePreset`` items for a radar template."""
    radar = get_radar_preset(radar_preset_id)
    if radar is None:
        return ()
    return tuple(
        p for sid in radar.recommended_source_ids if (p := get_source_preset(sid)) is not None
    )


def validate_catalog() -> None:
    """Validate every curated source and radar preset plus cross-reference integrity."""
    source_ids: set[str] = set()
    source_urls: set[str] = set()
    for source in SOURCE_PRESETS:
        validate_source_preset(source)
        if source.preset_id in source_ids or source.url in source_urls:
            raise ValueError(f"Duplicate source preset or URL: {source.preset_id}")
        source_ids.add(source.preset_id)
        source_urls.add(source.url)
    known = frozenset(source_ids)
    radar_ids: set[str] = set()
    for radar in RADAR_PRESETS:
        validate_radar_preset(radar, known_source_ids=known)
        if radar.preset_id in radar_ids:
            raise ValueError(f"Duplicate radar preset_id: {radar.preset_id}")
        radar_ids.add(radar.preset_id)
