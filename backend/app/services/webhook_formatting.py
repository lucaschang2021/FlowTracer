"""Provider-specific payload formatting and response validation for free webhooks."""

from __future__ import annotations

import json
from decimal import Decimal
from typing import Any
from urllib.parse import parse_qsl, urlencode


def cut_text(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: max(1, limit - 3)].rstrip() + "..."


def wrap_provider_payload(
    provider_value: str,
    heading: str,
    body: str,
    score: Decimal,
    generic: dict[str, Any],
    *,
    embed_url: str = "",
    max_alert_text_chars: int = 1800,
    max_discord_embed_chars: int = 1800,
) -> dict[str, Any]:
    hi, mid = score >= Decimal("85"), score >= Decimal("70")
    if provider_value == "feishu":
        tpl = "red" if hi else ("orange" if mid else "blue")
        hdr = {"title": {"tag": "plain_text", "content": heading}, "template": tpl}
        card = {"header": hdr, "elements": [{"tag": "markdown", "content": body}]}
        return {"msg_type": "interactive", "card": card}
    if provider_value == "dingtalk":
        return {
            "msgtype": "markdown",
            "markdown": {"title": heading, "text": f"### {heading}\n\n{body}"},
        }
    if provider_value == "wecom":
        return {
            "msgtype": "markdown",
            "markdown": {"content": cut_text(f"### {heading}\n{body}", 3600)},
        }
    if provider_value == "serverchan":
        return {"title": cut_text(heading, 32), "desp": body}
    if provider_value == "pushplus":
        return {"title": cut_text(heading, 100), "content": body, "template": "markdown"}
    if provider_value == "slack":
        hblk = {"type": "header", "text": {"type": "plain_text", "text": heading[:150]}}
        sblk = {"type": "section", "text": {"type": "mrkdwn", "text": cut_text(body, 2900)}}
        return {
            "text": cut_text(f"{heading}\n{body}", max_alert_text_chars),
            "blocks": [hblk, sblk],
        }
    if provider_value == "discord":
        clr = 0xDC2626 if hi else (0xD97706 if mid else 0x2563EB)
        emb: dict[str, Any] = {
            "title": heading[:256],
            "description": cut_text(body, max_discord_embed_chars),
            "color": clr,
        }
        if embed_url:
            emb["url"] = embed_url
        return {"content": heading[:200], "embeds": [emb]}
    return generic


def prepare_pushplus_request(
    path_and_query: str, payload: dict[str, Any]
) -> tuple[str, dict[str, Any]]:
    path, _, query = path_and_query.partition("?")
    if not query:
        return path_and_query, payload
    updated, kept = dict(payload), []
    for key, val in parse_qsl(query, keep_blank_values=False):
        if key in {"token", "topic", "channel"} and val:
            updated.setdefault(key, val)
        else:
            kept.append((key, val))
    return (f"{path}?{urlencode(kept)}" if kept else path), updated


def provider_rejected_body(provider_value: str, body: bytes) -> bool:
    if provider_value not in {"feishu", "dingtalk", "wecom", "serverchan", "pushplus"} or not body:
        return False
    try:
        parsed = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return False
    if not isinstance(parsed, dict):
        return False
    if provider_value == "pushplus":
        val, ok = parsed.get("code"), 200
    elif provider_value in {"feishu", "serverchan"}:
        val, ok = parsed.get("code" if "code" in parsed else "StatusCode"), 0
    else:
        val, ok = parsed.get("errcode"), 0
    return type(val) is int and val != ok
