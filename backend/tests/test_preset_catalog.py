from __future__ import annotations

import ast
from dataclasses import FrozenInstanceError, replace
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from app.domains.preset_catalog import (
    RADAR_PRESETS,
    SOURCE_PRESETS,
    RadarPreset,
    SourcePreset,
    get_radar_preset,
    get_source_preset,
    list_radar_presets,
    list_source_presets,
    sources_for_radar_preset,
    validate_catalog,
    validate_preset_url,
    validate_radar_preset,
    validate_source_preset,
)
from app.models.entities import DiscoveryMode
from app.schemas.resources import AcquisitionProfileV1, RadarCreate, SourceCreate
from app.services.discovery_policy import (
    MIN_SCORE_DEFAULT,
    path_allowed,
    scope_allows,
    score_link,
)
from app.services.url_normalization import normalize_source_url

PRESET_CATALOG_PATH = Path(__file__).resolve().parents[1] / "app" / "domains" / "preset_catalog.py"
FORBIDDEN_DOMAIN_IMPORT_PREFIXES = (
    "sqlalchemy",
    "fastapi",
    "starlette",
    "redis",
    "celery",
    "httpx",
    "asyncpg",
    "pgvector",
    "socket",
    "ssl",
    "app.",
)


def test_preset_catalog_is_pure_domain_without_framework_or_io_imports() -> None:
    tree = ast.parse(PRESET_CATALOG_PATH.read_text(encoding="utf-8"))
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.append(node.module)
    for mod in imported:
        assert not any(
            mod == prefix.rstrip(".") or mod.startswith(prefix)
            for prefix in FORBIDDEN_DOMAIN_IMPORT_PREFIXES
        ), f"forbidden domain import found: {mod}"


def test_curated_catalog_coverage_and_integrity() -> None:
    validate_catalog()
    assert 4 <= len(RADAR_PRESETS) <= 5
    assert 12 <= len(SOURCE_PRESETS) <= 15

    regions = {preset.region for preset in SOURCE_PRESETS}
    families = {preset.source_family for preset in SOURCE_PRESETS}
    source_types = {preset.source_type for preset in SOURCE_PRESETS}
    assert regions == {"global", "us", "eu", "un", "cn"}
    assert families == {"policy", "opportunity", "academic"}
    assert source_types == {"rss", "url"}

    for preset in SOURCE_PRESETS:
        assert preset.url.startswith("https://")
        assert preset.poll_interval_minutes >= 15
        assert preset.keywords_zh and preset.keywords_en
        _, normalized = normalize_source_url(preset.url)
        assert normalized.startswith("https://")


def test_presets_are_immutable_frozen_dataclasses() -> None:
    with pytest.raises(FrozenInstanceError):
        SOURCE_PRESETS[0].poll_interval_minutes = 30  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        RADAR_PRESETS[0].notification_threshold = 50  # type: ignore[misc]


@pytest.mark.parametrize("lang", ["zh", "en"])
def test_presets_are_compatible_with_backend_create_schemas(lang: str) -> None:
    assert lang in {"zh", "en"}
    for source in SOURCE_PRESETS:
        payload = source.to_source_payload(lang)  # type: ignore[arg-type]
        created = SourceCreate.model_validate(payload)
        assert created.url == source.url
        assert created.poll_interval_minutes >= 15
        assert created.source_family.value == source.source_family
        assert created.discovery_mode.value == source.discovery_mode
        assert created.acquisition_profile is not None
        profile = AcquisitionProfileV1.model_validate(payload["acquisition_profile"])
        if source.source_type == "rss":
            assert created.discovery_mode == DiscoveryMode.SINGLE_PAGE
            assert profile.content_profile.value == "feed"
            assert profile.resource_budget.max_depth == 0
            assert profile.resource_budget.max_pages == 1
            assert profile.site_policy.allow_paths == []
        else:
            assert created.discovery_mode in {DiscoveryMode.SAME_PATH, DiscoveryMode.SAME_DOMAIN}
            assert profile.content_profile.value == "listing"
            assert profile.resource_budget.max_depth == 1
            assert profile.resource_budget.max_pages == 25
            assert profile.resource_budget.max_requests == 40
            assert profile.resource_budget.max_total_bytes == 20_971_520
            assert "application/pdf" in profile.site_policy.allowed_content_types
            assert "text/html" in profile.site_policy.allowed_content_types
            assert profile.site_policy.allow_paths == list(source.allow_paths)

    for radar in RADAR_PRESETS:
        payload = radar.to_radar_payload(lang)  # type: ignore[arg-type]
        created_radar = RadarCreate.model_validate(payload)
        assert created_radar.radar_type.value == radar.radar_type
        assert 0 <= created_radar.notification_threshold <= 100
        assert created_radar.keywords


def test_url_portal_presets_enable_bounded_detail_and_pdf_discovery() -> None:
    rss_presets = [p for p in SOURCE_PRESETS if p.source_type == "rss"]
    url_presets = [p for p in SOURCE_PRESETS if p.source_type == "url"]
    assert len(rss_presets) == 4
    assert len(url_presets) == 10
    assert all(p.discovery_mode == "single_page" and not p.allow_paths for p in rss_presets)

    sample_targets: dict[str, tuple[str, str, str]] = {
        "us-sam-gov-opportunities": (
            "https://sam.gov/opp/abc12345/view",
            "https://sam.gov/opp/abc12345/rfp-solicitation.pdf",
            "https://sam.gov/about/help",
        ),
        "eu-ted-tenders": (
            "https://ted.europa.eu/en/notice/-/detail/123456-2026",
            "https://ted.europa.eu/en/notice/123456-2026/pdf",
            "https://ted.europa.eu/en/about-ted",
        ),
        "eu-funding-tenders": (
            "https://ec.europa.eu/info/funding-tenders/opportunities/portal/screen/opportunities/topic-details/HORIZON-CL4",
            "https://ec.europa.eu/info/funding-tenders/opportunities/docs/2021-2027/horizon/wp-call/2026/call.pdf",
            "https://ec.europa.eu/info/law/better-regulation",
        ),
        "un-ungm-notices": (
            "https://www.ungm.org/Public/Notice/245678",
            "https://www.ungm.org/Public/Notice/DownloadDocument/245678.pdf",
            "https://www.ungm.org/Account/Login",
        ),
        "global-worldbank-procurement": (
            "https://projects.worldbank.org/en/projects-operations/procurement-detail/OP0023456",
            "https://projects.worldbank.org/en/projects-operations/procurement/notice-2026.pdf",
            "https://projects.worldbank.org/en/about/careers",
        ),
        "cn-gov-policy-library": (
            "https://www.gov.cn/zhengce/content/202604/content_7001234.htm",
            "https://www.gov.cn/zhengce/zhengceku/202604/P020260401.pdf",
            "https://www.gov.cn/lianbo/202604/news.htm",
        ),
        "cn-miit-policy": (
            "https://www.miit.gov.cn/zwgk/zcwj/wjfb/tz/art/2026/art_123.html",
            "https://www.miit.gov.cn/jgsj/kjs/wjfb/2026/guide.pdf",
            "https://www.miit.gov.cn/gywm/index.html",
        ),
        "cn-nsfc-grants": (
            "https://www.nsfc.gov.cn/publish/portal0/tab434/info98765.htm",
            "https://www.nsfc.gov.cn/publish/portal0/tab434/attachment.pdf",
            "https://www.nsfc.gov.cn/english/site_1/index.html",
        ),
        "cn-ccgp-tenders": (
            "https://www.ccgp.gov.cn/cggg/zygg/gkzb/202604/t20260410_12345.htm",
            "https://www.ccgp.gov.cn/cggg/zygg/gkzb/202604/tender_spec.pdf",
            "https://www.ccgp.gov.cn/zcfg/mof/index.htm",
        ),
        "cn-gd-provincial-policy": (
            "https://www.gd.gov.cn/zwgk/wjk/qbwj/yf/content/post_4400123.html",
            "https://www.gd.gov.cn/zwgk/wjk/qbwj/yf/attach/policy.pdf",
            "https://www.gd.gov.cn/gdywdt/index.html",
        ),
    }
    assert set(sample_targets) == {p.preset_id for p in url_presets}

    for preset in url_presets:
        detail_url, pdf_url, out_of_scope_url = sample_targets[preset.preset_id]
        mode = DiscoveryMode(preset.discovery_mode)
        for in_scope_url, anchor in ((detail_url, "Official Notice Detail"), (pdf_url, "")):
            assert scope_allows(
                seed_url=preset.url,
                target_url=in_scope_url,
                scope=mode,
                approved_domains=frozenset(),
            ), f"{preset.preset_id} scope blocked {in_scope_url}"
            assert path_allowed(
                urlsplit(in_scope_url).path, allow_paths=preset.allow_paths, deny_paths=()
            ), f"{preset.preset_id} allow_paths blocked {in_scope_url}"
            link_score = score_link(
                seed_url=preset.url,
                target_url=in_scope_url,
                anchor_text=anchor,
                depth=1,
                allow_paths=preset.allow_paths,
                query="",
            )
            assert link_score >= MIN_SCORE_DEFAULT, f"{preset.preset_id} low score {link_score}"
        # Unrelated section on same host must be blocked by allow_paths or scope.
        out_allowed = scope_allows(
            seed_url=preset.url,
            target_url=out_of_scope_url,
            scope=mode,
            approved_domains=frozenset(),
        ) and path_allowed(
            urlsplit(out_of_scope_url).path, allow_paths=preset.allow_paths, deny_paths=()
        )
        assert not out_allowed, f"{preset.preset_id} unexpectedly allowed {out_of_scope_url}"
        # Foreign domain must always be denied.
        assert not scope_allows(
            seed_url=preset.url,
            target_url="https://evil.example.org/zhengce/notice.pdf",
            scope=mode,
            approved_domains=frozenset(),
        )


def test_localization_helpers_and_keyword_deduplication() -> None:
    source = get_source_preset("us-nsf-upcoming-deadlines")
    assert source is not None
    assert "NSF" in source.localized_name("en")
    assert "资助" in source.localized_name("zh")
    assert source.url == "https://www.nsf.gov/rss/rss_www_funding_upcoming.xml"
    sam = get_source_preset("us-sam-gov-opportunities")
    assert sam is not None
    assert sam.url == "https://sam.gov/opportunities"
    assert "/opportunities" in sam.allow_paths
    assert source.localized_description("zh") != source.localized_description("en")
    assert source.localized_keywords("zh") == source.keywords_zh
    assert source.localized_keywords("en") == source.keywords_en
    bilingual = source.localized_keywords("bilingual")
    assert set(source.keywords_zh).issubset(bilingual)
    assert set(source.keywords_en).issubset(bilingual)

    custom = replace(source, keywords_zh=("RFP", " 招标 "), keywords_en=("rfp", "Tender", ""))
    assert custom.localized_keywords("bilingual") == ("RFP", "招标", "Tender")

    radar = get_radar_preset("global-research-funding-grants")
    assert radar is not None
    assert radar.localized_goal("zh") != radar.localized_goal("en")
    assert radar.localized_keywords("zh") == radar.keywords_zh
    assert radar.localized_keywords("en") == radar.keywords_en


def test_lookup_and_filter_helpers() -> None:
    assert get_source_preset("  cn-ccgp-tenders  ") is not None
    assert get_source_preset("   ") is None
    assert get_source_preset("does-not-exist") is None

    assert get_radar_preset("  us-federal-grants-tenders ") is not None
    assert get_radar_preset("") is None
    assert get_radar_preset("unknown-radar") is None

    cn_policy = list_source_presets(region="CN", source_family="policy", language="zh")
    assert len(cn_policy) >= 3
    assert all(p.region == "cn" and p.source_family == "policy" for p in cn_policy)

    us_rss = list_source_presets(region="us", source_type="rss", tag="RSS")
    assert len(us_rss) == 4
    assert all(p.source_type == "rss" for p in us_rss)

    horizon = list_source_presets(query="Horizon Europe")
    assert [p.preset_id for p in horizon] == ["eu-funding-tenders"]

    zh_query = list_source_presets(query="专精特新")
    assert [p.preset_id for p in zh_query] == ["cn-miit-policy"]

    assert list_source_presets(region="cn", source_type="rss") == ()

    global_radars = list_radar_presets(region="GLOBAL", language="bilingual")
    assert len(global_radars) == 2

    academic_radars = list_radar_presets(radar_type="academic", query="NSFC")
    assert [r.preset_id for r in academic_radars] == ["global-research-funding-grants"]

    for radar in RADAR_PRESETS:
        resolved = sources_for_radar_preset(radar.preset_id)
        assert tuple(item.preset_id for item in resolved) == radar.recommended_source_ids
    assert sources_for_radar_preset("missing-radar") == ()


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "   https://www.grants.gov/rss.xml",
        "http://www.grants.gov/rss.xml",
        "ftp://www.grants.gov/rss.xml",
        "https://user:pass@www.grants.gov/rss.xml",
        "https://user@www.grants.gov/rss.xml",
        "https://www.grants.gov:8443/rss.xml",
        "https://www.grants.gov:notaport/rss.xml",
        "https://localhost/rss.xml",
        "https://metadata.google.internal/computeMetadata/v1/",
        "https://service.internal/feed",
        "https://printer.local/feed",
        "https://redis/feed",
        "https://127.0.0.1/feed",
        "https://10.0.0.1/feed",
        "https://169.254.169.254/latest/meta-data/",
        "https://[::1]/feed",
        "https://[::ffff:127.0.0.1]/feed",
        "https://www.grants.gov/\nfeed",
        "https://www.grants.gov/" + ("a" * 2048),
    ],
)
def test_validate_preset_url_rejects_unsafe_targets(bad_url: str) -> None:
    with pytest.raises(ValueError):
        validate_preset_url(bad_url)


@pytest.mark.parametrize(
    "good_url",
    [
        "https://www.grants.gov/rss/GG_NewOppByAgency.xml",
        "https://www.grants.gov:443/rss/GG_NewOppByAgency.xml",
        "https://93.184.216.34/public-feed.xml",
    ],
)
def test_validate_preset_url_accepts_public_https(good_url: str) -> None:
    validate_preset_url(good_url)


def test_validate_source_and_radar_preset_reject_invalid_fields() -> None:
    base_source: SourcePreset = SOURCE_PRESETS[0]
    url_source = get_source_preset("cn-gov-policy-library")
    assert url_source is not None
    with pytest.raises(ValueError, match="preset_id"):
        validate_source_preset(replace(base_source, preset_id="   "))
    with pytest.raises(ValueError, match="bilingual names"):
        validate_source_preset(replace(base_source, name_en="x" * 161))
    with pytest.raises(ValueError, match="bilingual descriptions"):
        validate_source_preset(replace(base_source, description_zh=" "))
    with pytest.raises(ValueError, match="invalid"):
        validate_source_preset(replace(base_source, source_family="finance"))  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="poll_interval_minutes"):
        validate_source_preset(replace(base_source, poll_interval_minutes=14))
    with pytest.raises(ValueError, match="keywords"):
        validate_source_preset(replace(base_source, keywords_zh=()))
    with pytest.raises(ValueError, match="single_page"):
        validate_source_preset(replace(base_source, discovery_mode="same_path"))
    with pytest.raises(ValueError, match="bounded"):
        validate_source_preset(replace(url_source, discovery_mode="single_page"))
    with pytest.raises(ValueError, match="explicit allow_paths"):
        validate_source_preset(replace(url_source, allow_paths=()))
    with pytest.raises(ValueError, match="invalid allow_paths"):
        validate_source_preset(replace(url_source, allow_paths=("zhengce/",)))
    with pytest.raises(ValueError, match="invalid allow_paths"):
        validate_source_preset(replace(url_source, allow_paths=("/zhengce/*",)))
    with pytest.raises(ValueError, match="seed URL path"):
        validate_source_preset(replace(url_source, allow_paths=("/other/",)))

    base_radar: RadarPreset = RADAR_PRESETS[0]
    known = frozenset(p.preset_id for p in SOURCE_PRESETS)
    with pytest.raises(ValueError, match="preset_id"):
        validate_radar_preset(replace(base_radar, preset_id=""))
    with pytest.raises(ValueError, match="bilingual names"):
        validate_radar_preset(replace(base_radar, name_zh="x" * 121))
    with pytest.raises(ValueError, match="bilingual goals"):
        validate_radar_preset(replace(base_radar, goal_en=""))
    with pytest.raises(ValueError, match="bilingual descriptions"):
        validate_radar_preset(replace(base_radar, description_en=""))
    with pytest.raises(ValueError, match="unsupported"):
        validate_radar_preset(replace(base_radar, region="jp"))  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="notification_threshold"):
        validate_radar_preset(replace(base_radar, notification_threshold=101))
    with pytest.raises(ValueError, match="keywords"):
        validate_radar_preset(replace(base_radar, keywords_en=()))
    with pytest.raises(ValueError, match="exceed limit"):
        validate_radar_preset(replace(base_radar, keywords_en=tuple(f"kw-{i}" for i in range(55))))
    with pytest.raises(ValueError, match="recommended_source_ids"):
        validate_radar_preset(replace(base_radar, recommended_source_ids=()))
    with pytest.raises(ValueError, match="unknown recommended_source_ids"):
        validate_radar_preset(
            replace(base_radar, recommended_source_ids=("non-existent",)),
            known_source_ids=known,
        )
