from __future__ import annotations

from pathlib import Path

import httpx
import pytest
import yaml
from fastapi.middleware.cors import CORSMiddleware

from app.core.config import ConfigurationError, Settings, load_settings

REPO_ROOT = Path(__file__).resolve().parents[2]


PROD_JWT_SECRET = "unique-production-test-jwt-secret-at-least-32-bytes"  # noqa: S105


@pytest.mark.parametrize("environment", ["development", "test", "production"])
def test_flowtracer_env_accepts_all_supported_modes(
    monkeypatch: pytest.MonkeyPatch,
    test_environment: None,
    environment: str,
) -> None:
    monkeypatch.setenv("FLOWTRACER_ENV", environment)
    if environment == "production":
        monkeypatch.setenv("JWT_SECRET", PROD_JWT_SECRET)
    settings = load_settings()
    assert settings.environment == environment


def test_flowtracer_env_rejects_unknown_mode(
    monkeypatch: pytest.MonkeyPatch,
    test_environment: None,
) -> None:
    monkeypatch.setenv("FLOWTRACER_ENV", "staging")
    with pytest.raises(ConfigurationError) as error:
        load_settings()
    assert "FLOWTRACER_ENV" in str(error.value)
    assert "staging" not in str(error.value)


@pytest.mark.parametrize(
    ("raw_value", "expected"),
    [
        ("", ()),
        ("   ", ()),
        ("http://localhost:5173", ("http://localhost:5173",)),
        (
            "http://localhost:5173, https://App.FlowTracer.Example:8443 , http://127.0.0.1:3000",
            (
                "http://localhost:5173",
                "https://app.flowtracer.example:8443",
                "http://127.0.0.1:3000",
            ),
        ),
        (
            "https://app.example.com,https://app.example.com",
            ("https://app.example.com",),
        ),
        ("http://[::1]:5173", ("http://[::1]:5173",)),
    ],
)
def test_cors_allow_origins_parses_strict_origins(
    monkeypatch: pytest.MonkeyPatch,
    test_environment: None,
    raw_value: str,
    expected: tuple[str, ...],
) -> None:
    monkeypatch.setenv("CORS_ALLOW_ORIGINS", raw_value)
    settings = load_settings()
    assert settings.cors_allow_origins == expected


@pytest.mark.parametrize(
    "invalid_origin",
    [
        "*",
        "https://app.example.com,*",
        "https://*",
        "https://*.example.com",
        "null",
        "localhost:5173",
        "ws://localhost:5173",
        "ftp://example.com",
        "file:///etc/passwd",
        "javascript:alert(1)",
        "https://example.com/",
        "https://example.com/api",
        "https://example.com?a=1",
        "https://example.com?",
        "https://example.com#frag",
        "https://example.com#",
        "https://user:pass@example.com",
        "https://@example.com",
        "http://localhost:",
        "http://localhost:0",
        "http://localhost:70000",
        "http://localhost:08000",
        "http://999.999.999.999",
        "http://bad..example.com",
        "http://bad_host.example.com",
        "http://[not-ipv6]:5173",
        ",",
        "https://a.example.com,",
        "https://a.example.com,,https://b.example.com",
    ],
)
def test_cors_allow_origins_rejects_wildcards_and_malformed_origins(
    monkeypatch: pytest.MonkeyPatch,
    test_environment: None,
    invalid_origin: str,
) -> None:
    monkeypatch.setenv("CORS_ALLOW_ORIGINS", invalid_origin)
    with pytest.raises(ConfigurationError) as error:
        load_settings()
    assert "CORS_ALLOW_ORIGINS" in str(error.value)


@pytest.mark.parametrize("environment", ["development", "production"])
@pytest.mark.parametrize(
    "local_url",
    [
        "http://127.0.0.1:11434/v1",
        "http://localhost:11434/v1",
        "http://[::1]:11434/v1",
        "http://host.docker.internal:11434/v1",
    ],
)
def test_allow_local_llm_http_explicit_opt_in_for_ai_and_embedding(
    monkeypatch: pytest.MonkeyPatch,
    test_environment: None,
    environment: str,
    local_url: str,
) -> None:
    monkeypatch.setenv("FLOWTRACER_ENV", environment)
    if environment == "production":
        monkeypatch.setenv("JWT_SECRET", PROD_JWT_SECRET)
    monkeypatch.setenv("AI_PROVIDER", "openai_compatible")
    monkeypatch.setenv("AI_BASE_URL", local_url)
    monkeypatch.setenv("AI_API_KEY", "ollama")
    monkeypatch.setenv("EMBEDDING_PROVIDER", "openai_compatible")
    monkeypatch.setenv("EMBEDDING_BASE_URL", local_url)
    monkeypatch.setenv("EMBEDDING_API_KEY", "ollama")

    monkeypatch.setenv("ALLOW_LOCAL_LLM_HTTP", "false")
    with pytest.raises(ConfigurationError) as blocked:
        load_settings()
    assert "AI_BASE_URL" in str(blocked.value)

    monkeypatch.setenv("ALLOW_LOCAL_LLM_HTTP", "true")
    settings = load_settings()
    assert settings.allow_local_llm_http is True
    assert settings.ai_base_url == local_url
    assert settings.embedding_base_url == local_url


def test_host_docker_internal_requires_explicit_opt_in_even_in_test_env(
    monkeypatch: pytest.MonkeyPatch,
    test_environment: None,
) -> None:
    monkeypatch.setenv("FLOWTRACER_ENV", "test")
    monkeypatch.setenv("AI_PROVIDER", "openai_compatible")
    monkeypatch.setenv("AI_BASE_URL", "http://host.docker.internal:11434/v1")
    monkeypatch.setenv("AI_API_KEY", "ollama")
    monkeypatch.setenv("ALLOW_LOCAL_LLM_HTTP", "false")

    with pytest.raises(ConfigurationError) as error:
        load_settings()
    assert "AI_BASE_URL" in str(error.value)


@pytest.mark.parametrize(
    "remote_http_url",
    [
        "http://api.openai.com/v1",
        "http://192.168.1.20:11434/v1",
        "http://10.0.0.5:11434/v1",
        "http://169.254.169.254/v1",
        "http://user:pass@127.0.0.1:11434/v1",
        "http://127.0.0.1:11434/v1?x=1",
        "http://127.0.0.1:11434/v1#frag",
        "http://127.0.0.1:0/v1",
    ],
)
def test_allow_local_llm_http_never_weakens_remote_https_or_url_hygiene(
    monkeypatch: pytest.MonkeyPatch,
    test_environment: None,
    remote_http_url: str,
) -> None:
    monkeypatch.setenv("FLOWTRACER_ENV", "production")
    monkeypatch.setenv("JWT_SECRET", PROD_JWT_SECRET)
    monkeypatch.setenv("ALLOW_LOCAL_LLM_HTTP", "true")
    monkeypatch.setenv("AI_PROVIDER", "openai_compatible")
    monkeypatch.setenv("AI_BASE_URL", remote_http_url)
    monkeypatch.setenv("AI_API_KEY", "synthetic-key")

    with pytest.raises(ConfigurationError) as ai_error:
        load_settings()
    assert "AI_BASE_URL" in str(ai_error.value)

    monkeypatch.setenv("AI_PROVIDER", "fake")
    monkeypatch.setenv("EMBEDDING_PROVIDER", "openai_compatible")
    monkeypatch.setenv("EMBEDDING_BASE_URL", remote_http_url)
    monkeypatch.setenv("EMBEDDING_API_KEY", "synthetic-key")
    with pytest.raises(ConfigurationError) as emb_error:
        load_settings()
    assert "EMBEDDING_BASE_URL" in str(emb_error.value)


def test_compose_style_empty_optional_env_vars_work_with_fake_providers(
    monkeypatch: pytest.MonkeyPatch,
    test_environment: None,
) -> None:
    monkeypatch.setenv("FLOWTRACER_ENV", "production")
    monkeypatch.setenv("JWT_SECRET", PROD_JWT_SECRET)
    monkeypatch.setenv("CORS_ALLOW_ORIGINS", "")
    monkeypatch.setenv("ALLOW_LOCAL_LLM_HTTP", "false")
    monkeypatch.setenv("AI_PROVIDER", "fake")
    monkeypatch.setenv("AI_BASE_URL", "")
    monkeypatch.setenv("AI_API_KEY", "")
    monkeypatch.setenv("AI_RESPONSE_FORMAT", "json_schema")
    monkeypatch.setenv("EMBEDDING_PROVIDER", "fake")
    monkeypatch.setenv("EMBEDDING_BASE_URL", "")
    monkeypatch.setenv("EMBEDDING_API_KEY", "")

    settings = load_settings()
    assert settings.environment == "production"
    assert settings.cors_allow_origins == ()
    assert settings.ai_response_format == "json_schema"


@pytest.mark.asyncio
async def test_cors_middleware_is_not_attached_when_origins_empty(
    monkeypatch: pytest.MonkeyPatch,
    test_environment: None,
) -> None:
    from app.main import create_app

    monkeypatch.delenv("CORS_ALLOW_ORIGINS", raising=False)
    app = create_app(Settings())
    assert not any(middleware.cls is CORSMiddleware for middleware in app.user_middleware)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get(
            "/api/v1/health/live",
            headers={"Origin": "http://localhost:5173"},
        )
    assert response.status_code == 200
    assert "access-control-allow-origin" not in response.headers
    assert "access-control-allow-credentials" not in response.headers


@pytest.mark.asyncio
async def test_cors_middleware_enforces_explicit_origins_methods_headers_without_credentials(
    monkeypatch: pytest.MonkeyPatch,
    test_environment: None,
) -> None:
    from app.main import CORS_ALLOW_HEADERS, CORS_ALLOW_METHODS, CORS_EXPOSE_HEADERS, create_app

    monkeypatch.setenv(
        "CORS_ALLOW_ORIGINS",
        "http://localhost:5173, https://app.flowtracer.example",
    )
    app = create_app(Settings())
    cors_entries = [m for m in app.user_middleware if m.cls is CORSMiddleware]
    assert len(cors_entries) == 1
    assert cors_entries[0].kwargs["allow_credentials"] is False
    assert cors_entries[0].kwargs["allow_methods"] == list(CORS_ALLOW_METHODS)
    assert cors_entries[0].kwargs["allow_headers"] == list(CORS_ALLOW_HEADERS)
    assert cors_entries[0].kwargs["expose_headers"] == list(CORS_EXPOSE_HEADERS)
    assert "Idempotency-Key" in cors_entries[0].kwargs["allow_headers"]
    assert "Location" in cors_entries[0].kwargs["expose_headers"]
    assert "*" not in cors_entries[0].kwargs["allow_origins"]
    assert "*" not in cors_entries[0].kwargs["allow_methods"]
    assert "*" not in cors_entries[0].kwargs["allow_headers"]

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        allowed_get = await client.get(
            "/api/v1/health/live",
            headers={"Origin": "http://localhost:5173"},
        )
        disallowed_get = await client.get(
            "/api/v1/health/live",
            headers={"Origin": "https://evil.example"},
        )
        allowed_preflight = await client.options(
            "/api/v1/health/live",
            headers={
                "Origin": "https://app.flowtracer.example",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": (
                    "Authorization, Content-Type, X-Request-ID, Idempotency-Key"
                ),
            },
        )
        disallowed_origin_preflight = await client.options(
            "/api/v1/health/live",
            headers={
                "Origin": "https://evil.example",
                "Access-Control-Request-Method": "POST",
            },
        )
        disallowed_header_preflight = await client.options(
            "/api/v1/health/live",
            headers={
                "Origin": "http://localhost:5173",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "X-Forbidden-Header",
            },
        )
        disallowed_method_preflight = await client.options(
            "/api/v1/health/live",
            headers={
                "Origin": "http://localhost:5173",
                "Access-Control-Request-Method": "TRACE",
            },
        )

    assert allowed_get.status_code == 200
    assert allowed_get.headers["access-control-allow-origin"] == "http://localhost:5173"
    assert "access-control-allow-credentials" not in allowed_get.headers
    exposed = allowed_get.headers.get("access-control-expose-headers", "")
    assert "X-Request-ID" in exposed
    assert "Location" in exposed
    assert "x-request-id" in allowed_get.headers

    assert disallowed_get.status_code == 200
    assert "access-control-allow-origin" not in disallowed_get.headers

    assert allowed_preflight.status_code == 200
    assert (
        allowed_preflight.headers["access-control-allow-origin"] == "https://app.flowtracer.example"
    )
    assert "access-control-allow-credentials" not in allowed_preflight.headers
    assert "*" not in allowed_preflight.headers["access-control-allow-methods"]
    assert "*" not in allowed_preflight.headers["access-control-allow-headers"]
    assert "idempotency-key" in allowed_preflight.headers["access-control-allow-headers"].lower()

    assert disallowed_origin_preflight.status_code == 400
    assert "access-control-allow-origin" not in disallowed_origin_preflight.headers
    assert disallowed_header_preflight.status_code == 400
    assert disallowed_method_preflight.status_code == 400


def test_compose_saas_and_dev_script_structure() -> None:
    compose_raw = (REPO_ROOT / "infra" / "compose.saas.yaml").read_text(encoding="utf-8")
    compose_data = yaml.safe_load(compose_raw)
    assert isinstance(compose_data, dict)
    services = compose_data["services"]
    assert {"api", "worker", "beat", "postgres", "redis"}.issubset(services)

    api_env = services["api"]["environment"]
    for required_env in ("CORS_ALLOW_ORIGINS", "ALLOW_LOCAL_LLM_HTTP", "AI_RESPONSE_FORMAT"):
        assert required_env in api_env

    assert "${JWT_SECRET:?" in api_env["JWT_SECRET"]
    assert "${POSTGRES_PASSWORD:?" in api_env["DATABASE_URL"]
    assert "${POSTGRES_PASSWORD:?" in services["postgres"]["environment"]["POSTGRES_PASSWORD"]
    assert "local-example-only-change-before-any-shared-deployment" not in compose_raw
    assert "flowtracer-local-only" not in compose_raw
    assert services["api"]["ports"] == [
        "${FLOWTRACER_BIND_HOST:-127.0.0.1}:${FLOWTRACER_API_PORT:-8000}:8000"
    ]
    assert services["postgres"]["ports"] == ["127.0.0.1:${POSTGRES_PORT:-5432}:5432"]
    assert services["redis"]["ports"] == ["127.0.0.1:${REDIS_PORT:-6379}:6379"]

    worker_cmd = services["worker"]["command"]
    beat_cmd = services["beat"]["command"]
    assert "worker" in worker_cmd
    assert "--beat" not in worker_cmd
    assert "beat" in beat_cmd
    assert "worker" not in beat_cmd

    script_text = (REPO_ROOT / "scripts" / "dev-web-mvp.ps1").read_text(encoding="utf-8")
    for expected_fragment in (
        ".env",
        "postgres",
        "redis",
        "alembic",
        "upgrade",
        "head",
        "uvicorn",
        "worker",
        "beat",
        "/api/v1/health/ready",
        "RandomNumberGenerator",
        "Ensure-UniqueLocalSecrets",
        "127.0.0.1",
    ):
        assert expected_fragment in script_text
