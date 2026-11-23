from __future__ import annotations

import ssl
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.core.config import Settings

_TLS_SSLMODES: frozenset[str] = frozenset({"require", "verify-ca", "verify-full"})
_STRIPPED_ASYNCPG_PARAMS: frozenset[str] = frozenset({"sslmode", "channel_binding"})


def prepare_asyncpg_engine_args(database_url: str) -> tuple[str, dict[str, Any]]:
    """Translate libpq-style query params (Neon/Supabase) into asyncpg-safe URL + connect_args."""
    parsed = urlsplit(database_url)
    if not parsed.query:
        return database_url, {}

    raw_params = parse_qsl(parsed.query, keep_blank_values=True)
    sslmode_value: str | None = None
    stripped_any = False
    kept_params: list[tuple[str, str]] = []
    for key, value in raw_params:
        lowered = key.lower()
        if lowered == "sslmode":
            candidate = value.strip().lower()
            if sslmode_value is not None and sslmode_value != candidate:
                raise ValueError("Conflicting DATABASE_URL sslmode parameters")
            sslmode_value = candidate
            stripped_any = True
        elif lowered in _STRIPPED_ASYNCPG_PARAMS:
            stripped_any = True
        else:
            kept_params.append((key, value))

    if not stripped_any:
        return database_url, {}

    connect_args: dict[str, Any] = {}
    if sslmode_value is not None:
        if sslmode_value in _TLS_SSLMODES:
            connect_args["ssl"] = ssl.create_default_context()
        elif sslmode_value != "disable":
            raise ValueError("Unsupported DATABASE_URL sslmode parameter")

    cleaned_query = urlencode(kept_params, doseq=True)
    cleaned_url = urlunsplit(
        (parsed.scheme, parsed.netloc, parsed.path, cleaned_query, parsed.fragment)
    )
    return cleaned_url, connect_args


def create_database_engine(settings: Settings) -> AsyncEngine:
    cleaned_url, connect_args = prepare_asyncpg_engine_args(
        settings.database_url.get_secret_value()
    )
    return create_async_engine(
        cleaned_url,
        pool_pre_ping=True,
        connect_args=connect_args,
    )


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)
