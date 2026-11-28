from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
import textwrap
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
import structlog.testing

from app.services.webhook_push import (
    MAX_ALERT_TEXT_CHARS,
    MAX_DIGEST_ITEMS,
    MAX_DIGEST_TEXT_CHARS,
    MAX_DISCORD_EMBED_CHARS,
    MAX_PAYLOAD_BYTES,
    AlertItem,
    DailyDigest,
    WebhookError,
    WebhookHttpRequest,
    WebhookHttpResponse,
    WebhookProvider,
    WebhookPushService,
    WebhookTarget,
    create_httpx_webhook_transport,
    format_alert_payload,
    format_digest_payload,
    resolve_and_validate_webhook_target,
    system_dns_resolver,
    validate_webhook_url,
)

BACKEND_ROOT = Path(__file__).resolve().parents[1]
FEISHU_HOOK_ID = "feishu-hook-99887766"
DINGTALK_HOOK_KEY = "dingtalk-key-55443322"
FEISHU_WEBHOOK_URL = f"https://open.feishu.cn/open-apis/bot/v2/hook/{FEISHU_HOOK_ID}"
DINGTALK_WEBHOOK_URL = f"https://oapi.dingtalk.com/robot/send?access_token={DINGTALK_HOOK_KEY}"


def _sample_item(**overrides: Any) -> AlertItem:
    defaults: dict[str, Any] = {
        "title": "2026年工信部人工智能专项扶持申报指南 / MIIT AI Grant",
        "source_url": "https://www.miit.gov.cn/zwgk/zcwj/art/2026/grant-001.html",
        "score": Decimal("91.25"),
        "recommendation": "act_now",
        "agency_or_source": "工业和信息化部 (MIIT)",
        "category": "grant",
        "region": "cn",
        "deadline": datetime(2026, 12, 15, 17, 0, tzinfo=UTC),
        "budget_min": Decimal("500000"),
        "budget_max": Decimal("2000000"),
        "currency": "CNY",
        "change_indicator": "amended",
        "summary": "面向专精特新企业的工业大模型研发补贴并支持联合体申报。",
    }
    defaults.update(overrides)
    return AlertItem(**defaults)


def _sample_digest(item_count: int = 2) -> DailyDigest:
    items = tuple(
        _sample_item(
            title=f"Opportunity #{idx} — Horizon Europe & 政府采购",
            score=Decimal(str(92 - idx)),
            recommendation="act_now" if idx == 1 else "review",
            change_indicator="deadline_extended" if idx == 1 else "new",
            currency="EUR" if idx % 2 == 0 else "CNY",
        )
        for idx in range(1, item_count + 1)
    )
    return DailyDigest(
        digest_date=date(2026, 11, 23),
        radar_name="中欧政策与招标双语雷达",
        items=items,
        total_evaluated=42,
        high_priority_count=item_count,
        changed_count=1,
    )


@pytest.mark.parametrize(
    ("bad_url", "expected_code"),
    [
        ("", "invalid_webhook_url"),
        ("https://hooks.slack.com/services/a b", "invalid_webhook_url"),
        ("https://hooks.slack.com/services/a\r\nb", "invalid_webhook_url"),
        ("https://hooks.slack.com/" + ("x" * 2050), "invalid_webhook_url"),
        ("http://hooks.slack.com/services/T/B/X", "ssrf_blocked"),
        ("ftp://hooks.slack.com/services/T/B/X", "ssrf_blocked"),
        ("file:///etc/passwd", "ssrf_blocked"),
        ("https://user:pass@hooks.slack.com/services/T/B/X", "ssrf_blocked"),
        ("https://token@hooks.slack.com/services/T/B/X", "ssrf_blocked"),
        ("https://hooks.slack.com:80/services/T/B/X", "unsupported_port"),
        ("https://hooks.slack.com:8443/services/T/B/X", "unsupported_port"),
        ("https://hooks.slack.com:badport/services/T/B/X", "unsupported_port"),
        ("https://localhost/hook", "ssrf_blocked"),
        ("https://metadata.google.internal/computeMetadata/v1/", "ssrf_blocked"),
        ("https://metadata.google/computeMetadata/v1/", "ssrf_blocked"),
        ("https://instance-data/latest/meta-data/", "ssrf_blocked"),
        ("https://metadata.azure.internal/metadata", "ssrf_blocked"),
        ("https://api.internal/hook", "ssrf_blocked"),
        ("https://printer.local/hook", "ssrf_blocked"),
        ("https://foo.localhost/hook", "ssrf_blocked"),
        ("https://redis/hook", "ssrf_blocked"),
        ("https://127.0.0.1/hook", "ssrf_blocked"),
        ("https://10.0.0.5/hook", "ssrf_blocked"),
        ("https://172.16.0.1/hook", "ssrf_blocked"),
        ("https://192.168.1.10/hook", "ssrf_blocked"),
        ("https://169.254.169.254/latest/meta-data/", "ssrf_blocked"),
        ("https://0.0.0.0/hook", "ssrf_blocked"),
        ("https://[::1]/hook", "ssrf_blocked"),
        ("https://[fe80::1]/hook", "ssrf_blocked"),
        ("https://[fc00::1]/hook", "ssrf_blocked"),
        ("https://[::ffff:127.0.0.1]/hook", "ssrf_blocked"),
        ("https://[::ffff:169.254.169.254]/hook", "ssrf_blocked"),
    ],
)
def test_validate_webhook_url_blocks_ssrf_and_invalid_targets(
    bad_url: str, expected_code: str
) -> None:
    with pytest.raises(WebhookError) as exc_info:
        validate_webhook_url(bad_url)
    assert exc_info.value.code == expected_code
    assert exc_info.value.retryable is False
    assert bad_url not in str(exc_info.value) or not bad_url


async def test_resolve_and_validate_webhook_target_dns_checks() -> None:
    # Public literal IP succeeds without touching resolver.
    async def never_called(_hostname: str) -> list[str]:
        raise AssertionError("resolver should not be called for literal IP")

    literal = await resolve_and_validate_webhook_target(
        "https://93.184.216.34:443/hook?k=secret", resolver=never_called
    )
    assert literal.resolved_ips == ("93.184.216.34",)
    assert literal.port == 443
    assert "secret" not in repr(literal)

    # Multi-IP DNS containing even one private/metadata IP must be rejected!
    async def mixed_resolver(_hostname: str) -> list[str]:
        return ["93.184.216.34", "169.254.169.254"]

    with pytest.raises(WebhookError) as exc_info:
        await resolve_and_validate_webhook_target(FEISHU_WEBHOOK_URL, resolver=mixed_resolver)
    assert exc_info.value.code == "ssrf_blocked"
    assert FEISHU_HOOK_ID not in str(exc_info.value)

    # DNS returning IPv4-mapped loopback must be rejected!
    async def v4_mapped_resolver(_hostname: str) -> list[str]:
        return ["::ffff:127.0.0.1"]

    with pytest.raises(WebhookError) as exc_mapped:
        await resolve_and_validate_webhook_target(FEISHU_WEBHOOK_URL, resolver=v4_mapped_resolver)
    assert exc_mapped.value.code == "ssrf_blocked"

    # Empty DNS result is retryable.
    async def empty_resolver(_hostname: str) -> list[str]:
        return []

    with pytest.raises(WebhookError) as exc_empty:
        await resolve_and_validate_webhook_target(FEISHU_WEBHOOK_URL, resolver=empty_resolver)
    assert exc_empty.value.code == "dns_resolution_failed"
    assert exc_empty.value.retryable is True

    # Malformed DNS IP fails closed.
    async def bad_ip_resolver(_hostname: str) -> list[str]:
        return ["not-an-ip"]

    with pytest.raises(WebhookError) as exc_bad:
        await resolve_and_validate_webhook_target(FEISHU_WEBHOOK_URL, resolver=bad_ip_resolver)
    assert exc_bad.value.code == "dns_resolution_failed"
    assert exc_bad.value.retryable is False

    # Valid multi-record DNS deduplicates cleanly.
    async def good_resolver(_hostname: str) -> list[str]:
        return ["93.184.216.34", "2606:2800:220:1:248:1893:25c8:1946", "93.184.216.34"]

    resolved = await resolve_and_validate_webhook_target(FEISHU_WEBHOOK_URL, resolver=good_resolver)
    assert resolved.hostname == "open.feishu.cn"
    assert resolved.resolved_ips == ("93.184.216.34", "2606:2800:220:1:248:1893:25c8:1946")


async def test_system_dns_resolver_offline(monkeypatch: pytest.MonkeyPatch) -> None:
    loop = asyncio.get_running_loop()

    async def fake_getaddrinfo(host: str, port: int, *, type: int = 0) -> list[tuple[Any, ...]]:
        assert host == "hooks.slack.com"
        assert port == 443
        assert type == socket.SOCK_STREAM
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443)),
        ]

    monkeypatch.setattr(loop, "getaddrinfo", fake_getaddrinfo)
    assert await system_dns_resolver("hooks.slack.com") == ("93.184.216.34",)

    async def failing_getaddrinfo(*_args: Any, **_kwargs: Any) -> list[tuple[Any, ...]]:
        raise OSError("temporary failure")

    monkeypatch.setattr(loop, "getaddrinfo", failing_getaddrinfo)
    with pytest.raises(WebhookError) as exc_info:
        await system_dns_resolver("hooks.slack.com")
    assert exc_info.value.code == "dns_resolution_failed"
    assert exc_info.value.retryable is True


@pytest.mark.parametrize("provider", list(WebhookProvider))
@pytest.mark.parametrize("language", ["bilingual", "zh", "en"])
def test_format_alert_and_digest_for_all_providers(
    provider: WebhookProvider, language: str
) -> None:
    item = _sample_item()
    alert = format_alert_payload(provider, item, language=language)  # type: ignore[arg-type]
    digest = format_digest_payload(
        provider,
        _sample_digest(12),
        language=language,  # type: ignore[arg-type]
    )

    alert_json = json.dumps(alert, ensure_ascii=False)
    digest_json = json.dumps(digest, ensure_ascii=False)
    assert "91.25" in alert_json
    assert "CNY 500,000.00 - 2,000,000.00" in alert_json
    assert "2026-12-15T17:00+00:00" in alert_json
    assert "https://www.miit.gov.cn/zwgk/zcwj/art/2026/grant-001.html" in alert_json
    assert len(alert_json.encode("utf-8")) <= MAX_PAYLOAD_BYTES
    assert len(digest_json.encode("utf-8")) <= MAX_PAYLOAD_BYTES

    if provider == WebhookProvider.FEISHU:
        assert alert["msg_type"] == "interactive"
        assert alert["card"]["header"]["template"] == "red"
        assert digest["msg_type"] == "interactive"
    elif provider == WebhookProvider.DINGTALK:
        assert alert["msgtype"] == "markdown"
        assert "title" in alert["markdown"] and "text" in alert["markdown"]
    elif provider == WebhookProvider.WECOM:
        assert alert["msgtype"] == "markdown"
        assert "content" in alert["markdown"]
    elif provider == WebhookProvider.SLACK:
        assert len(alert["blocks"]) == 2
        assert alert["blocks"][0]["type"] == "header"
    elif provider == WebhookProvider.DISCORD:
        embed = alert["embeds"][0]
        assert embed["color"] == 0xDC2626
        assert embed["url"] == item.source_url
        assert len(embed["description"]) <= MAX_DISCORD_EMBED_CHARS
    elif provider == WebhookProvider.GENERIC:
        assert alert["schema_version"] == "flowtracer-webhook-v1"
        assert alert["event_type"] == "opportunity.alert"
        assert alert["item"]["currency"] == "CNY"
        assert digest["event_type"] == "opportunity.daily_digest"
        assert len(digest["items"]) == MAX_DIGEST_ITEMS
        assert digest["totals"] == {"evaluated": 42, "high_priority": 12, "changed": 1}


def test_formatting_bounds_sanitization_and_edge_cases() -> None:
    long_item = _sample_item(
        title="Policy\r\nAlert\x00 " + ("A" * 300),
        source_url="javascript:alert(1)",
        score=Decimal("74.555"),
        recommendation="custom_band",
        deadline=date(2026, 12, 31),
        budget_min=Decimal("10000"),
        budget_max=Decimal("10000"),
        currency="usd",
        change_indicator="budget_updated",
        summary="Line1\nLine2\t" + ("B" * 500),
    )
    payload = format_alert_payload(WebhookProvider.GENERIC, long_item, language="en")
    assert "\r" not in payload["text"] and "\x00" not in payload["text"]
    assert len(payload["text"]) <= MAX_ALERT_TEXT_CHARS
    assert payload["item"]["source_url"] is None
    assert payload["item"]["score"] == "74.56"
    assert payload["item"]["budget"] == "USD 10,000.00"
    assert payload["item"]["deadline"] == "2026-12-31"
    assert payload["item"]["change_indicator"] == "budget_updated"

    # Orange/blue color branches + min-only / max-only / unspecified budgets
    orange_discord = format_alert_payload(
        WebhookProvider.DISCORD,
        _sample_item(score=Decimal("75"), budget_min=Decimal("100"), budget_max=None),
    )
    assert orange_discord["embeds"][0]["color"] == 0xD97706
    assert ">= 100.00" in orange_discord["embeds"][0]["description"]

    blue_feishu = format_alert_payload(
        WebhookProvider.FEISHU,
        _sample_item(
            score=Decimal("55"),
            budget_min=None,
            budget_max=Decimal("500"),
            deadline=None,
            change_indicator=None,
            summary=None,
            agency_or_source="",
        ),
        language="zh",
    )
    assert blue_feishu["card"]["header"]["template"] == "blue"
    assert "<= 500.00" in blue_feishu["card"]["elements"][0]["content"]

    unspecified = format_alert_payload(
        WebhookProvider.GENERIC,
        _sample_item(budget_min=None, budget_max=None, currency=None, deadline="2026-Q4"),
        language="zh",
    )
    assert unspecified["item"]["budget"] == "未注明"
    assert unspecified["item"]["deadline"] == "2026-Q4"

    # Empty digest renders cleanly and long digest is bounded.
    empty_digest = format_digest_payload(
        WebhookProvider.GENERIC,
        DailyDigest(digest_date="2026-11-23", radar_name="Radar", items=()),
        language="en",
    )
    assert "No high-priority items today." in empty_digest["text"]
    assert len(empty_digest["text"]) <= MAX_DIGEST_TEXT_CHARS

    # Non-finite score is rejected.
    with pytest.raises(WebhookError) as exc_nan:
        format_alert_payload(WebhookProvider.GENERIC, _sample_item(score=Decimal("NaN")))
    assert exc_nan.value.code == "invalid_payload"


async def test_httpx_webhook_transport_ip_pinning_sni_and_error_guards() -> None:
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        if request.url.path == "/redirect":
            return httpx.Response(302, headers={"Location": "https://127.0.0.1/admin"})
        if request.url.path == "/oversize":
            return httpx.Response(200, content=b"x" * 2048)
        if request.url.path == "/timeout":
            raise httpx.ReadTimeout(f"timeout reaching {FEISHU_WEBHOOK_URL}")
        if request.url.path == "/connect-err":
            raise httpx.ConnectError(f"failed connecting to {FEISHU_WEBHOOK_URL}")
        return httpx.Response(204)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as mock_client:
        transport = create_httpx_webhook_transport(
            client=mock_client, timeout_seconds=3.0, max_response_bytes=512
        )

        # IPv4 pinned URL + SNI + Host header
        async def resolver_v4(_host: str) -> list[str]:
            return ["93.184.216.34"]

        service = WebhookPushService(resolver=resolver_v4, transport=transport)
        result = await service.send_alert(
            WebhookTarget(WebhookProvider.DISCORD, FEISHU_WEBHOOK_URL), _sample_item()
        )
        assert result.delivered is True
        assert result.status_code == 204
        assert captured[-1].url.scheme == "https"
        assert captured[-1].url.host == "93.184.216.34"
        assert captured[-1].url.port is None  # httpx normalizes default HTTPS port 443
        assert captured[-1].headers["host"] == "open.feishu.cn"
        assert captured[-1].extensions["sni_hostname"] == "open.feishu.cn"

        # IPv6 pinned URL bracket formatting
        async def resolver_v6(_host: str) -> list[str]:
            return ["2606:2800:220:1:248:1893:25c8:1946"]

        service_v6 = WebhookPushService(resolver=resolver_v6, transport=transport)
        result_v6 = await service_v6.send_daily_digest(
            WebhookTarget(WebhookProvider.SLACK, "https://hooks.slack.com/services/T/B/DEMO"),
            _sample_digest(2),
        )
        assert result_v6.delivered is True
        assert captured[-1].url.host == "2606:2800:220:1:248:1893:25c8:1946"
        assert captured[-1].extensions["sni_hostname"] == "hooks.slack.com"

        # Redirect is blocked and NOT followed
        with pytest.raises(WebhookError) as exc_redir:
            await service.send_alert(
                WebhookTarget(WebhookProvider.GENERIC, "https://hooks.example.com/redirect"),
                _sample_item(),
            )
        assert exc_redir.value.code == "webhook_redirect_blocked"
        assert exc_redir.value.status_code == 302

        # Oversized response is rejected while streaming
        with pytest.raises(WebhookError) as exc_size:
            await service.send_alert(
                WebhookTarget(WebhookProvider.GENERIC, "https://hooks.example.com/oversize"),
                _sample_item(),
            )
        assert exc_size.value.code == "response_too_large"

        # Timeout hides webhook URL and suppresses __cause__
        with pytest.raises(WebhookError) as exc_timeout:
            await service.send_alert(
                WebhookTarget(WebhookProvider.GENERIC, "https://hooks.example.com/timeout"),
                _sample_item(),
            )
        assert exc_timeout.value.code == "request_timeout"
        assert exc_timeout.value.retryable is True
        assert exc_timeout.value.__cause__ is None
        assert FEISHU_HOOK_ID not in str(exc_timeout.value)

        # Transport error hides webhook URL and suppresses __cause__
        with pytest.raises(WebhookError) as exc_conn:
            await service.send_alert(
                WebhookTarget(WebhookProvider.GENERIC, "https://hooks.example.com/connect-err"),
                _sample_item(),
            )
        assert exc_conn.value.code == "transport_error"
        assert exc_conn.value.retryable is True
        assert exc_conn.value.__cause__ is None
        assert FEISHU_HOOK_ID not in str(exc_conn.value)


async def test_provider_status_checks_and_zero_secret_logging() -> None:
    async def ok_resolver(_host: str) -> list[str]:
        return ["93.184.216.34"]

    # 1. Verify repr redaction
    target = WebhookTarget(WebhookProvider.DINGTALK, DINGTALK_WEBHOOK_URL)
    assert DINGTALK_HOOK_KEY not in repr(target)
    dummy_req = WebhookHttpRequest(
        "93.184.216.34",
        "oapi.dingtalk.com",
        443,
        f"/robot/send?access_token={DINGTALK_HOOK_KEY}",
        b"{}",
        (),
        5.0,
        1024,
    )
    assert DINGTALK_HOOK_KEY not in repr(dummy_req)

    # 2. Feishu/DingTalk/WeCom logical success & rejection without leaking raw body
    responses: list[WebhookHttpResponse] = [
        WebhookHttpResponse(200, b'{"errcode":0,"errmsg":"ok"}'),
        WebhookHttpResponse(200, b'{"errcode":310000,"errmsg":"RAW_KEYWORD_MISMATCH"}'),
        WebhookHttpResponse(200, b'{"errcode":93000,"errmsg":"RAW_WECOM_BAD_KEY"}'),
        WebhookHttpResponse(200, b"not-json"),
        WebhookHttpResponse(200, b'["not-an-object"]'),
        WebhookHttpResponse(200, b'{"code":19024,"msg":"RAW_FEISHU_SIGN_ERROR"}'),
        WebhookHttpResponse(200, b'{"StatusCode":1,"StatusMessage":"RAW_STATUS_ERR"}'),
        WebhookHttpResponse(429, b"rate limited"),
        WebhookHttpResponse(400, b"bad request"),
    ]
    calls = iter(responses)

    async def fake_transport(_request: WebhookHttpRequest) -> WebhookHttpResponse:
        return next(calls)

    service = WebhookPushService(resolver=ok_resolver, transport=fake_transport)

    with structlog.testing.capture_logs() as cap_logs:
        ok = await service.send_alert(target, _sample_item())
        assert ok.delivered is True

        with pytest.raises(WebhookError) as exc_ding:
            await service.send_alert(target, _sample_item())
        assert exc_ding.value.code == "provider_rejected"
        assert "RAW_KEYWORD_MISMATCH" not in str(exc_ding.value)

        wecom_target = WebhookTarget(
            WebhookProvider.WECOM, "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=wecom-k"
        )
        with pytest.raises(WebhookError) as exc_wecom:
            await service.send_alert(wecom_target, _sample_item())
        assert exc_wecom.value.code == "provider_rejected"
        assert "RAW_WECOM_BAD_KEY" not in str(exc_wecom.value)

        # Non-JSON / non-dict 200 bodies do not crash provider check
        assert (await service.send_alert(wecom_target, _sample_item())).delivered is True
        assert (await service.send_alert(wecom_target, _sample_item())).delivered is True

        feishu_target = WebhookTarget(WebhookProvider.FEISHU, FEISHU_WEBHOOK_URL)
        with pytest.raises(WebhookError) as exc_feishu1:
            await service.send_alert(feishu_target, _sample_item())
        assert exc_feishu1.value.code == "provider_rejected"
        assert "RAW_FEISHU_SIGN_ERROR" not in str(exc_feishu1.value)

        with pytest.raises(WebhookError) as exc_feishu2:
            await service.send_alert(feishu_target, _sample_item())
        assert exc_feishu2.value.code == "provider_rejected"

        with pytest.raises(WebhookError) as exc_429:
            await service.send_alert(feishu_target, _sample_item())
        assert exc_429.value.code == "http_error" and exc_429.value.retryable is True

        with pytest.raises(WebhookError) as exc_400:
            await service.send_alert(feishu_target, _sample_item())
        assert exc_400.value.code == "http_error" and exc_400.value.retryable is False

    serialized_logs = json.dumps(cap_logs, ensure_ascii=False)
    for forbidden in (
        FEISHU_HOOK_ID,
        DINGTALK_HOOK_KEY,
        "wecom-k",
        "RAW_KEYWORD_MISMATCH",
        "RAW_WECOM_BAD_KEY",
        "RAW_FEISHU_SIGN_ERROR",
        "open.feishu.cn",
        "oapi.dingtalk.com",
    ):
        assert forbidden not in serialized_logs


def test_new_modules_import_without_external_side_effects() -> None:
    script = textwrap.dedent(
        """
        import builtins
        import importlib
        import pathlib
        import socket
        import sys
        import httpx

        sys.dont_write_bytecode = True

        def blocked(*args, **kwargs):
            raise AssertionError("external operation attempted during import")

        async def blocked_async(*args, **kwargs):
            blocked()

        original_open = builtins.open
        def guarded_open(file, mode="r", *args, **kwargs):
            if any(flag in mode for flag in ("w", "a", "x", "+")):
                blocked()
            return original_open(file, mode, *args, **kwargs)

        builtins.open = guarded_open
        pathlib.Path.write_bytes = blocked
        pathlib.Path.write_text = blocked
        socket.create_connection = blocked
        socket.socket.connect = blocked
        httpx.AsyncClient.request = blocked_async
        httpx.AsyncClient.send = blocked_async
        httpx.AsyncClient.stream = blocked

        importlib.import_module("app.domains.preset_catalog")
        mod = importlib.import_module("app.services.webhook_push")
        # Constructing default service must also perform zero I/O.
        mod.WebhookPushService()
        """
    )
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    res = subprocess.run(  # noqa: S603
        [sys.executable, "-c", script],
        cwd=BACKEND_ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=30,
    )
    assert res.returncode == 0, res.stderr


@pytest.mark.asyncio
async def test_personal_wechat_serverchan_and_pushplus_formatting_and_ipv4_order() -> None:
    async def dual_stack_resolver(_hostname: str) -> list[str]:
        return ["2402:4e00::1", "110.242.68.66"]

    validated = await resolve_and_validate_webhook_target(
        "https://sctapi.ftqq.com/SCTsecretkey1234.send", resolver=dual_stack_resolver
    )
    assert validated.resolved_ips == ("110.242.68.66", "2402:4e00::1")

    seen: list[WebhookHttpRequest] = []
    responses = iter(
        [
            WebhookHttpResponse(200, b'{"code":0,"message":"success"}'),
            WebhookHttpResponse(200, b'{"code":40001,"message":"invalid sendkey"}'),
            WebhookHttpResponse(200, b'{"code":200,"msg":"ok"}'),
            WebhookHttpResponse(200, b'{"code":900,"msg":"invalid token"}'),
        ]
    )

    async def fake_transport(req: WebhookHttpRequest) -> WebhookHttpResponse:
        seen.append(req)
        return next(responses)

    svc = WebhookPushService(resolver=dual_stack_resolver, transport=fake_transport)
    sc_target = WebhookTarget(
        WebhookProvider.SERVERCHAN,
        "https://sctapi.ftqq.com/SCTsecretkey1234.send",
        language="zh",
    )
    sc_ok = await svc.send_alert(sc_target, _sample_item())
    assert sc_ok.delivered is True
    sc_body = json.loads(seen[0].body.decode("utf-8"))
    assert len(sc_body["title"]) <= 32
    assert "MIIT" in sc_body["desp"] or "人工智能" in sc_body["desp"]
    assert seen[0].connect_ip == "110.242.68.66"

    with pytest.raises(WebhookError) as sc_err:
        await svc.send_alert(sc_target, _sample_item())
    assert sc_err.value.code == "provider_rejected"

    pp_target = WebhookTarget(
        WebhookProvider.PUSHPLUS,
        "https://www.pushplus.plus/send?token=pp-secret-9988&topic=grp1",
        language="zh",
    )
    pp_ok = await svc.send_daily_digest(pp_target, _sample_digest(2))
    assert pp_ok.delivered is True
    assert seen[2].path_and_query == "/send"
    pp_body = json.loads(seen[2].body.decode("utf-8"))
    assert pp_body["token"] == "pp-secret-9988"  # noqa: S105
    assert pp_body["topic"] == "grp1"
    assert pp_body["template"] == "markdown"
    assert "每日政策与商机简报" in pp_body["title"]

    with pytest.raises(WebhookError) as pp_err:
        await svc.send_alert(pp_target, _sample_item())
    assert pp_err.value.code == "provider_rejected"
