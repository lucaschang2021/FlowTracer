"""SSRF-safe free Webhook push engine for bilingual Policy/Tender/Grant alerts."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import socket
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from enum import StrEnum
from typing import Any, Literal, Protocol
from urllib.parse import urlsplit

import httpx
import structlog

USER_AGENT = "FlowTracer-Webhook/0.1"
DEFAULT_TIMEOUT_SECONDS, CONNECT_TIMEOUT_SECONDS = 10.0, 5.0
MAX_RESPONSE_BYTES, MAX_PAYLOAD_BYTES = 64 * 1024, 32 * 1024
MAX_WEBHOOK_URL_LENGTH = 2048
MAX_ALERT_TEXT_CHARS, MAX_DIGEST_TEXT_CHARS = 1800, 3200
MAX_DISCORD_EMBED_CHARS, MAX_DIGEST_ITEMS = 1800, 10
SCORE_QUANTUM = Decimal("0.01")
_JSON_HEADERS: tuple[tuple[str, str], ...] = (
    ("Content-Type", "application/json; charset=utf-8"),
    ("User-Agent", USER_AGENT),
)
_FORBIDDEN_SUFFIXES: tuple[str, ...] = (".internal", ".local", ".localhost")
_METADATA_HOSTS: frozenset[str] = frozenset(
    "localhost localhost.localdomain metadata.google.internal metadata.google "
    "instance-data instance-data.ec2.internal metadata.azure.internal metadata.aws.internal".split()
)
_REC_LABELS: tuple[tuple[str, str, str], ...] = (
    ("act_now", "立即行动", "ACT NOW"),
    ("must_read", "必读", "MUST READ"),
    ("review", "重点评估", "REVIEW"),
    ("read", "推荐阅读", "READ"),
    ("watch", "持续关注", "WATCH"),
    ("monitor", "跟踪观察", "MONITOR"),
    ("dismiss", "忽略", "DISMISS"),
    ("archive", "归档", "ARCHIVE"),
)
_CHG_LABELS: tuple[tuple[str, str, str], ...] = (
    ("new", "新增公告", "New"),
    ("amended", "更正/变更", "Amended"),
    ("deadline_extended", "截止延期", "Deadline Extended"),
    ("material_change", "重大变更", "Material Change"),
    ("closed", "已截止/取消", "Closed"),
)

WebhookLanguage = Literal["zh", "en", "bilingual"]


class WebhookProvider(StrEnum):
    FEISHU = "feishu"
    DINGTALK = "dingtalk"
    WECOM = "wecom"
    SLACK = "slack"
    DISCORD = "discord"
    GENERIC = "generic"


class WebhookError(Exception):
    """Safe webhook failure; never exposes target URLs, tokens, or raw bodies."""

    def __init__(
        self, code: str, message: str, *, retryable: bool, status_code: int | None = None
    ) -> None:
        super().__init__(message[:300])
        self.code, self.safe_message = code, message[:300]
        self.retryable, self.status_code = retryable, status_code


@dataclass(frozen=True, slots=True)
class WebhookTarget:
    provider: WebhookProvider
    url: str
    language: WebhookLanguage = "bilingual"

    def __repr__(self) -> str:
        return f"WebhookTarget(provider={self.provider.value!r}, url='[REDACTED]')"


@dataclass(frozen=True, slots=True)
class ValidatedWebhookTarget:
    hostname: str
    port: int
    path_and_query: str
    resolved_ips: tuple[str, ...]

    def __repr__(self) -> str:
        return f"ValidatedWebhookTarget(port={self.port}, ip_count={len(self.resolved_ips)})"


@dataclass(frozen=True, slots=True)
class AlertItem:
    title: str
    source_url: str
    score: Decimal
    recommendation: str
    agency_or_source: str = ""
    category: str = ""
    region: str = ""
    deadline: datetime | date | str | None = None
    budget_min: Decimal | None = None
    budget_max: Decimal | None = None
    currency: str | None = None
    change_indicator: str | None = None
    summary: str | None = None


@dataclass(frozen=True, slots=True)
class DailyDigest:
    digest_date: date | str
    radar_name: str
    items: tuple[AlertItem, ...]
    total_evaluated: int = 0
    high_priority_count: int = 0
    changed_count: int = 0


@dataclass(frozen=True, slots=True)
class WebhookHttpRequest:
    connect_ip: str
    hostname: str
    port: int
    path_and_query: str
    body: bytes
    headers: tuple[tuple[str, str], ...]
    timeout_seconds: float
    max_response_bytes: int

    def __repr__(self) -> str:
        return f"WebhookHttpRequest(port={self.port}, body_bytes={len(self.body)})"


@dataclass(frozen=True, slots=True)
class WebhookHttpResponse:
    status_code: int
    body: bytes = b""


@dataclass(frozen=True, slots=True)
class WebhookDeliveryResult:
    delivered: bool
    provider: WebhookProvider
    status_code: int
    payload_bytes: int
    error_code: str | None = None


class DnsResolver(Protocol):
    async def __call__(self, hostname: str) -> Sequence[str]: ...


class WebhookTransport(Protocol):
    async def __call__(self, request: WebhookHttpRequest) -> WebhookHttpResponse: ...


async def system_dns_resolver(hostname: str) -> tuple[str, ...]:
    """Resolve a webhook hostname asynchronously without blocking the event loop."""
    loop = asyncio.get_running_loop()
    try:
        records = await loop.getaddrinfo(hostname, 443, type=socket.SOCK_STREAM)
    except OSError:
        raise WebhookError("dns_resolution_failed", "DNS lookup failed", retryable=True) from None
    return tuple(sorted({str(record[4][0]) for record in records}))


def _parse_ip(value: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(value)
    except ValueError:
        return None


def _validate_global_ip(value: str) -> str:
    address = _parse_ip(value)
    if address is None:
        raise WebhookError("dns_resolution_failed", "Invalid DNS IP address", retryable=False)
    a: ipaddress.IPv4Address | ipaddress.IPv6Address = (
        address.ipv4_mapped
        if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None
        else address
    )
    bad = not a.is_global or a.is_loopback or a.is_private or a.is_link_local
    bad = bad or a.is_multicast or a.is_reserved or a.is_unspecified
    if bad or getattr(a, "is_site_local", False):
        raise WebhookError("ssrf_blocked", "Target IP is not globally routable", retryable=False)
    return address.compressed


def validate_webhook_url(url: str) -> tuple[str, int, str]:
    """Validate strict HTTPS/443 webhook target syntax, host, and literal IP rules."""
    has_bad_char = not isinstance(url, str) or any(ord(ch) <= 32 or ord(ch) == 127 for ch in url)
    if has_bad_char or not url or len(url) > MAX_WEBHOOK_URL_LENGTH:
        raise WebhookError("invalid_webhook_url", "Webhook URL is invalid", retryable=False)
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        raise WebhookError("unsupported_port", "Target port is invalid", retryable=False) from None
    if parsed.scheme.lower() != "https" or parsed.hostname is None:
        raise WebhookError("ssrf_blocked", "Webhook target must use HTTPS", retryable=False)
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise WebhookError("ssrf_blocked", "Webhook userinfo is forbidden", retryable=False)
    if (port if port is not None else 443) != 443:
        raise WebhookError("unsupported_port", "Webhook must use port 443", retryable=False)
    hostname = parsed.hostname.rstrip(".").lower()
    if not hostname or hostname in _METADATA_HOSTS or hostname.endswith(_FORBIDDEN_SUFFIXES):
        raise WebhookError("ssrf_blocked", "Webhook target host is forbidden", retryable=False)
    if _parse_ip(hostname) is not None:
        _validate_global_ip(hostname)
    elif "." not in hostname:
        raise WebhookError("ssrf_blocked", "Webhook host must be public", retryable=False)
    path = parsed.path or "/"
    return hostname, 443, (f"{path}?{parsed.query}" if parsed.query else path)


async def resolve_and_validate_webhook_target(
    url: str, resolver: DnsResolver = system_dns_resolver
) -> ValidatedWebhookTarget:
    """Validate URL syntax, resolve DNS, and reject if any resolved IP is non-global."""
    hostname, port, path_and_query = validate_webhook_url(url)
    if _parse_ip(hostname) is not None:
        ips: tuple[str, ...] = (_validate_global_ip(hostname),)
    else:
        raw = await resolver(hostname)
        if not raw:
            raise WebhookError("dns_resolution_failed", "DNS returned no IPs", retryable=True)
        ips = tuple(dict.fromkeys(_validate_global_ip(item) for item in raw))
    return ValidatedWebhookTarget(hostname, port, path_and_query, ips)


async def _post_pinned(
    client: httpx.AsyncClient, req: WebhookHttpRequest, timeout_cfg: httpx.Timeout, max_bytes: int
) -> WebhookHttpResponse:
    host = f"[{req.connect_ip}]" if ":" in req.connect_ip else req.connect_ip
    pinned = f"https://{host}:{req.port}{req.path_and_query}"
    kw: dict[str, Any] = {
        "content": req.body,
        "headers": {**dict(req.headers), "Host": req.hostname},
        "follow_redirects": False,
        "timeout": timeout_cfg,
        "extensions": {"sni_hostname": req.hostname},
    }
    try:
        async with client.stream("POST", pinned, **kw) as resp:
            buf = bytearray()
            async for chunk in resp.aiter_bytes():
                buf.extend(chunk)
                if len(buf) > max_bytes:
                    sc = resp.status_code
                    raise WebhookError(
                        "response_too_large", "Oversize", retryable=False, status_code=sc
                    )
            return WebhookHttpResponse(resp.status_code, bytes(buf))
    except WebhookError:
        raise
    except httpx.TimeoutException:
        raise WebhookError("request_timeout", "Webhook timed out", retryable=True) from None
    except httpx.HTTPError:
        raise WebhookError("transport_error", "Webhook transport failed", retryable=True) from None


def create_httpx_webhook_transport(
    client: httpx.AsyncClient | None = None,
    *,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    max_response_bytes: int = MAX_RESPONSE_BYTES,
) -> WebhookTransport:
    """Build an async httpx WebhookTransport with IP pinning, SNI, no redirects, and caps."""

    async def _transport(request: WebhookHttpRequest) -> WebhookHttpResponse:
        t = min(timeout_seconds, request.timeout_seconds)
        cap = min(max_response_bytes, request.max_response_bytes)
        c = min(CONNECT_TIMEOUT_SECONDS, t)
        tcfg = httpx.Timeout(connect=c, read=t, write=t, pool=c)
        if client is not None:
            return await _post_pinned(client, request, tcfg, cap)
        async with httpx.AsyncClient(follow_redirects=False, trust_env=False, timeout=tcfg) as cli:
            return await _post_pinned(cli, request, tcfg, cap)

    return _transport


def _clean(value: str | None, limit: int) -> str:
    if not value:
        return ""
    text = " ".join("".join(c if ord(c) >= 32 and ord(c) != 127 else " " for c in value).split())
    return text if len(text) <= limit else text[: max(1, limit - 3)].rstrip() + "..."


def _safe_url(url: str | None) -> str:
    cand = (url or "").strip()
    if not cand or len(cand) > 512 or any(ord(c) <= 32 or ord(c) == 127 for c in cand):
        return ""
    try:
        p = urlsplit(cand)
    except ValueError:
        return ""
    if p.scheme.lower() not in {"http", "https"} or not p.hostname or "@" in p.netloc:
        return ""
    return "" if p.username is not None or p.password is not None else cand


def _lbl(zh: str, en: str, lang: WebhookLanguage) -> str:
    return zh if lang == "zh" else (en if lang == "en" else f"{zh} / {en}")


def _code(
    val: str | None,
    table: tuple[tuple[str, str, str], ...],
    lang: WebhookLanguage,
    default: str = "",
) -> str:
    if not val:
        return default
    key = val.strip().lower()
    for code, zh, en in table:
        if key == code:
            return _lbl(zh, en, lang)
    return _clean(val, 48) or default


def _score_str(score: Decimal) -> str:
    if not score.is_finite():
        raise WebhookError("invalid_payload", "Score must be finite", retryable=False)
    clamped = max(Decimal("0"), min(Decimal("100"), score))
    return str(clamped.quantize(SCORE_QUANTUM, rounding=ROUND_HALF_UP))


def _budget_str(item: AlertItem, lang: WebhookLanguage) -> str:
    ccy = _clean(item.currency, 12).upper()
    lo = item.budget_min if item.budget_min is not None and item.budget_min.is_finite() else None
    hi = item.budget_max if item.budget_max is not None and item.budget_max.is_finite() else None
    if lo is None and hi is None:
        return _lbl("未注明", "Not specified", lang)
    pfx = f"{ccy} " if ccy else ""
    if lo is not None and hi is not None:
        return f"{pfx}{lo:,.2f}" if lo == hi else f"{pfx}{lo:,.2f} - {hi:,.2f}"
    return f"{pfx}>= {lo:,.2f}" if lo is not None else f"{pfx}<= {hi:,.2f}"


def _due_str(val: datetime | date | str | None, lang: WebhookLanguage) -> str:
    if val is None:
        return _lbl("未注明", "Not specified", lang)
    if isinstance(val, datetime):
        return val.isoformat(timespec="minutes")
    return val.isoformat() if isinstance(val, date) else (_clean(val, 40) or "N/A")


def _cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: max(1, limit - 3)].rstrip() + "..."


def _alert_lines(item: AlertItem, lang: WebhookLanguage) -> tuple[str, str]:
    title = _clean(item.title, 160) or "Untitled Opportunity"
    rec = _code(item.recommendation, _REC_LABELS, lang, "N/A")
    score = _score_str(item.score)
    lines = [f"**{title}**"]
    if agency := _clean(item.agency_or_source, 100):
        lines.append(f"- {_lbl('机构/来源', 'Agency/Source', lang)}: {agency}")
    lines.append(f"- {_lbl('评分/建议', 'Score/Action', lang)}: {score}/100 ({rec})")
    lines.append(f"- {_lbl('截止日期', 'Deadline', lang)}: {_due_str(item.deadline, lang)}")
    lines.append(f"- {_lbl('预算/资助', 'Budget', lang)}: {_budget_str(item, lang)}")
    if chg := _code(item.change_indicator, _CHG_LABELS, lang):
        lines.append(f"- {_lbl('变更状态', 'Change', lang)}: {chg}")
    if summary := _clean(item.summary, 280):
        lines.append(f"- {_lbl('摘要', 'Summary', lang)}: {summary}")
    if url := _safe_url(item.source_url):
        lines.append(f"- {_lbl('原文链接', 'Source URL', lang)}: {url}")
    return _cut(f"[FlowTracer] {title}", 150), _cut("\n".join(lines), MAX_ALERT_TEXT_CHARS)


def _digest_lines(digest: DailyDigest, lang: WebhookLanguage) -> tuple[str, str]:
    d = digest.digest_date
    dstr = d.isoformat() if isinstance(d, date) else _clean(d, 32)
    radar = _clean(digest.radar_name, 100) or "FlowTracer Radar"
    heading = _cut(f"[FlowTracer] {_lbl('每日政策与商机简报', 'Daily Digest', lang)} ({dstr})", 150)
    ev, hi = _lbl("已评估", "Evaluated", lang), _lbl("高优先", "High-Priority", lang)
    ch, sm = _lbl("有变更", "Changed", lang), _lbl("统计", "Summary", lang)
    stats = (
        f"{sm}: {ev}={digest.total_evaluated} | {hi}={digest.high_priority_count}"
        f" | {ch}={digest.changed_count}"
    )
    lines = [f"**{radar}** ({dstr})", stats]
    shown = digest.items[:MAX_DIGEST_ITEMS]
    if not shown:
        lines.append(_lbl("今日暂无高优先级推送条目。", "No high-priority items today.", lang))
    for idx, item in enumerate(shown, start=1):
        t = _clean(item.title, 100) or "Untitled"
        rec = _code(item.recommendation, _REC_LABELS, lang, "N/A")
        chg = _code(item.change_indicator, _CHG_LABELS, lang)
        due = f"{_lbl('截止', 'Due', lang)}: {_due_str(item.deadline, lang)}"
        bgt = f"{_lbl('预算', 'Budget', lang)}: {_budget_str(item, lang)}"
        tag = f"[{chg}]" if chg else ""
        meta = " | ".join(p for p in (_clean(item.agency_or_source, 60), due, bgt, tag) if p)
        row = [f"{idx}. **{t}** ({_score_str(item.score)} | {rec})", f"   {meta}"]
        if url := _safe_url(item.source_url):
            row.append(f"   {url}")
        lines.append("\n".join(row))
    if len(digest.items) > MAX_DIGEST_ITEMS:
        rem = len(digest.items) - MAX_DIGEST_ITEMS
        lines.append(_lbl(f"...其余 {rem} 条已省略", f"...{rem} more omitted", lang))
    return heading, _cut("\n\n".join(lines), MAX_DIGEST_TEXT_CHARS)


def _wrap_payload(
    provider: WebhookProvider,
    heading: str,
    body: str,
    score: Decimal,
    generic: dict[str, Any],
    embed_url: str = "",
) -> dict[str, Any]:
    hi, mid = score >= Decimal("85"), score >= Decimal("70")
    if provider == WebhookProvider.FEISHU:
        tpl = "red" if hi else ("orange" if mid else "blue")
        hdr = {"title": {"tag": "plain_text", "content": heading}, "template": tpl}
        card = {"header": hdr, "elements": [{"tag": "markdown", "content": body}]}
        return {"msg_type": "interactive", "card": card}
    if provider == WebhookProvider.DINGTALK:
        md = {"title": heading, "text": f"### {heading}\n\n{body}"}
        return {"msgtype": "markdown", "markdown": md}
    if provider == WebhookProvider.WECOM:
        md = {"content": _cut(f"### {heading}\n{body}", 3600)}
        return {"msgtype": "markdown", "markdown": md}
    if provider == WebhookProvider.SLACK:
        hblk = {"type": "header", "text": {"type": "plain_text", "text": heading[:150]}}
        sblk = {"type": "section", "text": {"type": "mrkdwn", "text": _cut(body, 2900)}}
        txt = _cut(f"{heading}\n{body}", MAX_ALERT_TEXT_CHARS)
        return {"text": txt, "blocks": [hblk, sblk]}
    if provider == WebhookProvider.DISCORD:
        clr = 0xDC2626 if hi else (0xD97706 if mid else 0x2563EB)
        desc = _cut(body, MAX_DISCORD_EMBED_CHARS)
        emb: dict[str, Any] = {"title": heading[:256], "description": desc, "color": clr}
        if embed_url:
            emb["url"] = embed_url
        return {"content": heading[:200], "embeds": [emb]}
    return generic


def _item_dict(item: AlertItem, lang: WebhookLanguage) -> dict[str, Any]:
    return {
        "title": _clean(item.title, 160),
        "agency_or_source": _clean(item.agency_or_source, 100),
        "category": _clean(item.category, 64),
        "region": _clean(item.region, 32),
        "score": _score_str(item.score),
        "recommendation": _clean(item.recommendation, 32),
        "deadline": _due_str(item.deadline, lang),
        "budget": _budget_str(item, lang),
        "currency": _clean(item.currency, 12).upper() or None,
        "change_indicator": _code(item.change_indicator, _CHG_LABELS, lang) or None,
        "summary": _clean(item.summary, 280) or None,
        "source_url": _safe_url(item.source_url) or None,
    }


def format_alert_payload(
    provider: WebhookProvider, item: AlertItem, *, language: WebhookLanguage = "bilingual"
) -> dict[str, Any]:
    """Format a bounded bilingual single-item alert for any supported webhook provider."""
    heading, body = _alert_lines(item, language)
    generic: dict[str, Any] = {
        "schema_version": "flowtracer-webhook-v1",
        "event_type": "opportunity.alert",
        "language": language,
        "heading": heading,
        "text": body,
        "item": _item_dict(item, language),
    }
    return _wrap_payload(provider, heading, body, item.score, generic, _safe_url(item.source_url))


def format_digest_payload(
    provider: WebhookProvider, digest: DailyDigest, *, language: WebhookLanguage = "bilingual"
) -> dict[str, Any]:
    """Format a bounded bilingual daily digest summary for any supported webhook provider."""
    heading, body = _digest_lines(digest, language)
    top = max((item.score for item in digest.items), default=Decimal("0"))
    d = digest.digest_date
    dstr = d.isoformat() if isinstance(d, date) else _clean(d, 32)
    generic: dict[str, Any] = {
        "schema_version": "flowtracer-webhook-v1",
        "event_type": "opportunity.daily_digest",
        "language": language,
        "digest_date": dstr,
        "radar_name": _clean(digest.radar_name, 100),
        "heading": heading,
        "text": body,
        "totals": {
            "evaluated": digest.total_evaluated,
            "high_priority": digest.high_priority_count,
            "changed": digest.changed_count,
        },
        "items": [_item_dict(item, language) for item in digest.items[:MAX_DIGEST_ITEMS]],
    }
    return _wrap_payload(provider, heading, body, top, generic)


def _check_response(provider: WebhookProvider, resp: WebhookHttpResponse) -> None:
    sc = resp.status_code
    if 300 <= sc < 400:
        raise WebhookError("webhook_redirect_blocked", "Blocked", retryable=False, status_code=sc)
    if sc < 200 or sc >= 300:
        r = sc in {408, 429} or sc >= 500
        raise WebhookError("http_error", "Webhook HTTP error", retryable=r, status_code=sc)
    cn_bot = provider in {WebhookProvider.FEISHU, WebhookProvider.DINGTALK, WebhookProvider.WECOM}
    if not cn_bot or not resp.body:
        return
    try:
        parsed = json.loads(resp.body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return
    if not isinstance(parsed, dict):
        return
    fkey = "code" if "code" in parsed else "StatusCode"
    val = parsed.get(fkey if provider == WebhookProvider.FEISHU else "errcode")
    if type(val) is int and val != 0:
        raise WebhookError("provider_rejected", "Rejected", retryable=False, status_code=sc)


class WebhookPushService:
    """Application service for SSRF-safe webhook alerts and daily digest delivery."""

    def __init__(
        self,
        *,
        resolver: DnsResolver = system_dns_resolver,
        transport: WebhookTransport | None = None,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        max_response_bytes: int = MAX_RESPONSE_BYTES,
    ) -> None:
        self._resolver = resolver
        self._transport = transport or create_httpx_webhook_transport(
            timeout_seconds=timeout_seconds, max_response_bytes=max_response_bytes
        )
        self._timeout, self._max_bytes = timeout_seconds, max_response_bytes
        self._log = structlog.get_logger("app.services.webhook_push")

    async def send_alert(self, target: WebhookTarget, item: AlertItem) -> WebhookDeliveryResult:
        return await self._deliver(
            target, format_alert_payload(target.provider, item, language=target.language), "alert"
        )

    async def send_daily_digest(
        self, target: WebhookTarget, digest: DailyDigest
    ) -> WebhookDeliveryResult:
        payload = format_digest_payload(target.provider, digest, language=target.language)
        return await self._deliver(target, payload, "daily_digest")

    async def _deliver(
        self, target: WebhookTarget, payload: dict[str, Any], event_type: str
    ) -> WebhookDeliveryResult:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(body) > MAX_PAYLOAD_BYTES:
            raise WebhookError("invalid_payload", "Payload exceeds size limit", retryable=False)
        prov = target.provider.value
        try:
            v = await resolve_and_validate_webhook_target(target.url, self._resolver)
            req = WebhookHttpRequest(
                v.resolved_ips[0],
                v.hostname,
                v.port,
                v.path_and_query,
                body,
                _JSON_HEADERS,
                self._timeout,
                self._max_bytes,
            )
            resp = await self._transport(req)
            _check_response(target.provider, resp)
        except WebhookError as exc:
            self._log.warning(
                "webhook_delivery_failed",
                provider=prov,
                event_type=event_type,
                error_code=exc.code,
                status_code=exc.status_code,
                retryable=exc.retryable,
            )
            raise
        self._log.info(
            "webhook_delivery_succeeded",
            provider=prov,
            event_type=event_type,
            status_code=resp.status_code,
            payload_bytes=len(body),
        )
        return WebhookDeliveryResult(True, target.provider, resp.status_code, len(body))
