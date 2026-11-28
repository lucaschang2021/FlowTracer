from __future__ import annotations

import ipaddress
import re
from decimal import Decimal
from functools import lru_cache
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, ValidationError, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

TEST_LOOPBACK_HTTP_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
LOCAL_LLM_HTTP_HOSTS = frozenset({"127.0.0.1", "::1", "localhost", "host.docker.internal"})
KNOWN_EXAMPLE_JWT_SECRETS = frozenset(
    {
        "local-example-only-change-before-any-shared-deployment",
        "unit-test-jwt-secret-at-least-32-bytes-long",
        "openapi-export-placeholder-at-least-32-bytes",
    }
)
_CORS_HOSTNAME_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_MODEL_ERROR_VARIABLES = (
    "AI_BASE_URL",
    "AI_API_KEY",
    "AI_RESPONSE_FORMAT",
    "ALLOW_LOCAL_LLM_HTTP",
    "CORS_ALLOW_ORIGINS",
    "EMBEDDING_BASE_URL",
    "EMBEDDING_API_KEY",
    "EMBEDDING_CHUNK_OVERLAP",
    "EMBEDDING_CHUNK_SIZE",
    "JWT_SECRET",
)


class ConfigurationError(RuntimeError):
    """A safe startup error that names invalid variables without exposing values."""


def _is_valid_origin_host(host: str) -> bool:
    if not host or len(host) > 253:
        return False
    try:
        ipaddress.IPv4Address(host)
        return True
    except ValueError:
        pass
    labels = host.split(".")
    if labels[-1].isdigit():
        return False
    return all(_CORS_HOSTNAME_LABEL_RE.fullmatch(label) is not None for label in labels)


def _validate_cors_origin(raw: str) -> str:
    origin = raw.strip()
    if not origin or "*" in origin:
        raise ValueError("CORS_ALLOW_ORIGINS must not contain empty values or wildcards")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in origin):
        raise ValueError("CORS_ALLOW_ORIGINS contains invalid characters")
    if "?" in origin or "#" in origin:
        raise ValueError("CORS_ALLOW_ORIGINS must not contain query or fragment")
    parsed = urlsplit(origin)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or "@" in parsed.netloc
        or parsed.path
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("CORS_ALLOW_ORIGINS must contain strict http(s) origins")
    try:
        port = parsed.port
    except ValueError:
        raise ValueError("CORS_ALLOW_ORIGINS contains an invalid port") from None
    if port is not None and not 1 <= port <= 65535:
        raise ValueError("CORS_ALLOW_ORIGINS contains an out-of-range port")
    host = parsed.hostname
    if parsed.netloc.startswith("["):
        try:
            ipaddress.IPv6Address(host)
        except ValueError:
            raise ValueError("CORS_ALLOW_ORIGINS contains an invalid IPv6 host") from None
        canonical_host = f"[{host}]"
    else:
        if not _is_valid_origin_host(host):
            raise ValueError("CORS_ALLOW_ORIGINS contains an invalid hostname")
        canonical_host = host
    canonical = f"{parsed.scheme}://{canonical_host}" + (f":{port}" if port is not None else "")
    if origin.lower() != canonical:
        raise ValueError("CORS_ALLOW_ORIGINS must contain canonical http(s) origins")
    return canonical


def _validate_provider_base_url(
    var_name: str,
    base_url: str,
    *,
    environment: Literal["development", "test", "production"],
    allow_local_llm_http: bool,
) -> None:
    parsed = urlsplit(base_url)
    hostname = parsed.hostname
    allow_http = hostname is not None and (
        (environment == "test" and hostname in TEST_LOOPBACK_HTTP_HOSTS)
        or (allow_local_llm_http and hostname in LOCAL_LLM_HTTP_HOSTS)
    )
    allowed_schemes = {"https", "http"} if allow_http else {"https"}
    if (
        parsed.scheme not in allowed_schemes
        or not hostname
        or parsed.username is not None
        or parsed.password is not None
        or "@" in parsed.netloc
        or parsed.query
        or parsed.fragment
        or "?" in base_url
        or "#" in base_url
    ):
        raise ValueError(f"{var_name} must be a safe HTTPS URL")
    try:
        port = parsed.port
    except ValueError:
        raise ValueError(f"{var_name} contains an invalid port") from None
    if port is not None and not 1 <= port <= 65535:
        raise ValueError(f"{var_name} contains an invalid port")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(case_sensitive=True, env_file=None, extra="ignore")

    environment: Literal["development", "test", "production"] = Field(alias="FLOWTRACER_ENV")
    log_level: str = Field(alias="FLOWTRACER_LOG_LEVEL")
    app_version: str = Field(alias="FLOWTRACER_APP_VERSION")
    api_host: str = Field(alias="FLOWTRACER_API_HOST")
    api_port: int = Field(alias="FLOWTRACER_API_PORT", ge=1, le=65535)
    cors_allow_origins: Annotated[tuple[str, ...], NoDecode] = Field(
        default=(), alias="CORS_ALLOW_ORIGINS"
    )
    allow_local_llm_http: bool = Field(False, alias="ALLOW_LOCAL_LLM_HTTP")
    database_url: SecretStr = Field(alias="DATABASE_URL")
    redis_url: SecretStr = Field(alias="REDIS_URL")
    celery_broker_url: SecretStr = Field(alias="CELERY_BROKER_URL")
    celery_result_backend: SecretStr = Field(alias="CELERY_RESULT_BACKEND")
    jwt_secret: SecretStr = Field(alias="JWT_SECRET")
    access_token_ttl_minutes: int = Field(15, alias="ACCESS_TOKEN_TTL_MINUTES", ge=1)
    refresh_token_ttl_days: int = Field(30, alias="REFRESH_TOKEN_TTL_DAYS", ge=1)
    jwt_issuer: str = Field("flowtracer-api", alias="JWT_ISSUER", min_length=1)
    jwt_audience: str = Field("flowtracer-desktop", alias="JWT_AUDIENCE", min_length=1)
    ai_provider: Literal["fake", "openai_compatible"] = Field(alias="AI_PROVIDER")
    ai_model: str = Field(alias="AI_MODEL", min_length=1, max_length=160)
    ai_base_url: str | None = Field(None, alias="AI_BASE_URL")
    ai_api_key: SecretStr | None = Field(None, alias="AI_API_KEY")
    ai_response_format: Literal["json_schema", "json_object", "text"] = Field(
        "json_schema", alias="AI_RESPONSE_FORMAT"
    )
    ai_input_cost_per_million: Decimal = Field(alias="AI_INPUT_COST_PER_MILLION", ge=0)
    ai_output_cost_per_million: Decimal = Field(alias="AI_OUTPUT_COST_PER_MILLION", ge=0)
    embedding_provider: Literal["fake", "openai_compatible"] = Field(alias="EMBEDDING_PROVIDER")
    embedding_model: str = Field(alias="EMBEDDING_MODEL", min_length=1, max_length=160)
    embedding_base_url: str | None = Field(None, alias="EMBEDDING_BASE_URL")
    embedding_api_key: SecretStr | None = Field(None, alias="EMBEDDING_API_KEY")
    embedding_input_cost_per_million: Decimal = Field(
        alias="EMBEDDING_INPUT_COST_PER_MILLION", ge=0
    )
    embedding_chunk_size: int = Field(1200, alias="EMBEDDING_CHUNK_SIZE", ge=256, le=4000)
    embedding_chunk_overlap: int = Field(200, alias="EMBEDDING_CHUNK_OVERLAP", ge=0)
    free_beta_max_radars: int = Field(0, alias="FREE_BETA_MAX_RADARS", ge=0, le=10_000)
    free_beta_max_sources: int = Field(0, alias="FREE_BETA_MAX_SOURCES", ge=0, le=50_000)
    free_beta_daily_analyses: int = Field(0, alias="FREE_BETA_DAILY_ANALYSES", ge=0, le=1_000_000)
    dependency_timeout_seconds: float = 2.0

    @field_validator("cors_allow_origins", mode="before")
    @classmethod
    def parse_cors_allow_origins(cls, value: Any) -> tuple[str, ...]:
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return ()
            items = stripped.split(",")
        elif isinstance(value, (list, tuple)):
            items = list(value)
        else:
            raise ValueError("CORS_ALLOW_ORIGINS must be a comma-separated string of origins")
        normalized: list[str] = []
        for item in items:
            if not isinstance(item, str):
                raise ValueError("CORS_ALLOW_ORIGINS items must be strings")
            normalized.append(_validate_cors_origin(item))
        return tuple(dict.fromkeys(normalized))

    @field_validator("log_level")
    @classmethod
    def validate_log_level(cls, value: str) -> str:
        normalized = value.upper()
        if normalized not in {"CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG"}:
            raise ValueError("must be a standard log level")
        return normalized

    @field_validator("ai_model", "embedding_model")
    @classmethod
    def validate_ai_model(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("must not be blank")
        return normalized

    @field_validator(
        "ai_input_cost_per_million",
        "ai_output_cost_per_million",
        "embedding_input_cost_per_million",
    )
    @classmethod
    def validate_ai_rate(cls, value: Decimal) -> Decimal:
        if not value.is_finite():
            raise ValueError("must be finite")
        return value

    @field_validator("database_url")
    @classmethod
    def validate_database_url(cls, value: SecretStr) -> SecretStr:
        if not value.get_secret_value().startswith("postgresql+asyncpg://"):
            raise ValueError("must use postgresql+asyncpg")
        return value

    @field_validator("redis_url", "celery_broker_url", "celery_result_backend")
    @classmethod
    def validate_redis_url(cls, value: SecretStr) -> SecretStr:
        if not value.get_secret_value().startswith(("redis://", "rediss://")):
            raise ValueError("must use redis or rediss")
        return value

    @field_validator("jwt_secret")
    @classmethod
    def validate_jwt_secret(cls, value: SecretStr) -> SecretStr:
        if len(value.get_secret_value().encode("utf-8")) < 32:
            raise ValueError("must contain at least 32 bytes")
        return value

    @model_validator(mode="after")
    def validate_production_secrets(self) -> Settings:
        if (
            self.environment == "production"
            and self.jwt_secret.get_secret_value().strip() in KNOWN_EXAMPLE_JWT_SECRETS
        ):
            raise ValueError("JWT_SECRET must not use a checked-in example secret in production")
        return self

    @model_validator(mode="after")
    def validate_ai_provider(self) -> Settings:
        if self.ai_provider == "openai_compatible":
            missing: list[str] = []
            if not self.ai_base_url:
                missing.append("AI_BASE_URL")
            if self.ai_api_key is None or not self.ai_api_key.get_secret_value():
                missing.append("AI_API_KEY")
            if missing:
                raise ValueError(f"missing required variables: {', '.join(missing)}")
            _validate_provider_base_url(
                "AI_BASE_URL",
                self.ai_base_url or "",
                environment=self.environment,
                allow_local_llm_http=self.allow_local_llm_http,
            )
        if self.embedding_chunk_overlap >= self.embedding_chunk_size:
            raise ValueError("EMBEDDING_CHUNK_OVERLAP must be smaller than EMBEDDING_CHUNK_SIZE")
        if self.embedding_provider == "openai_compatible":
            missing = []
            if not self.embedding_base_url:
                missing.append("EMBEDDING_BASE_URL")
            if self.embedding_api_key is None or not self.embedding_api_key.get_secret_value():
                missing.append("EMBEDDING_API_KEY")
            if missing:
                raise ValueError(f"missing required variables: {', '.join(missing)}")
            _validate_provider_base_url(
                "EMBEDDING_BASE_URL",
                self.embedding_base_url or "",
                environment=self.environment,
                allow_local_llm_http=self.allow_local_llm_http,
            )
        return self


def load_settings() -> Settings:
    try:
        return Settings()
    except ValidationError as exc:
        variables: set[str] = set()
        for error in exc.errors():
            location = error["loc"]
            if location:
                variables.add(str(location[0]))
                continue
            message = str(error["msg"])
            for name in _MODEL_ERROR_VARIABLES:
                if name in message:
                    variables.add(name)
        if not variables:
            variables.add("configuration")
        raise ConfigurationError(
            f"Invalid or missing configuration variables: {', '.join(sorted(variables))}"
        ) from None


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return load_settings()
