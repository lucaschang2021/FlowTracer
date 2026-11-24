from __future__ import annotations

import pytest

from app.core.config import ConfigurationError, Settings, load_settings


def test_settings_load_required_values(test_environment: None) -> None:
    settings = load_settings()
    assert settings.environment == "test"
    assert settings.database_url.get_secret_value().endswith("/flowtracer_test")


def test_missing_configuration_fails_fast_without_secret(
    monkeypatch: pytest.MonkeyPatch,
    test_environment: None,
) -> None:
    secret = "must-not-appear"  # noqa: S105 - synthetic redaction sentinel
    monkeypatch.delenv("DATABASE_URL")
    monkeypatch.setenv("REDIS_URL", f"redis://:{secret}@localhost:6379/0")

    with pytest.raises(ConfigurationError) as error:
        load_settings()

    assert "DATABASE_URL" in str(error.value)
    assert secret not in str(error.value)


def test_invalid_secret_configuration_is_safely_reported(
    monkeypatch: pytest.MonkeyPatch,
    test_environment: None,
) -> None:
    secret = "postgresql://user:very-secret@localhost/db"  # noqa: S105 - synthetic sentinel
    monkeypatch.setenv("DATABASE_URL", secret)

    with pytest.raises(ConfigurationError) as error:
        load_settings()

    assert "DATABASE_URL" in str(error.value)
    assert "very-secret" not in str(error.value)


def test_test_database_name_is_explicit(test_environment: None) -> None:
    settings = Settings()
    assert "_test" in settings.database_url.get_secret_value().rsplit("/", maxsplit=1)[-1]


def test_missing_jwt_secret_fails_fast_without_value(
    monkeypatch: pytest.MonkeyPatch,
    test_environment: None,
) -> None:
    monkeypatch.delenv("JWT_SECRET")
    with pytest.raises(ConfigurationError) as error:
        load_settings()
    assert "JWT_SECRET" in str(error.value)
    assert "unit-test-jwt-secret" not in str(error.value)


def test_multiple_missing_variables_are_comma_separated_and_value_free(
    monkeypatch: pytest.MonkeyPatch,
    test_environment: None,
) -> None:
    monkeypatch.delenv("DATABASE_URL")
    monkeypatch.delenv("JWT_SECRET")
    with pytest.raises(ConfigurationError) as error:
        load_settings()
    assert str(error.value) == (
        "Invalid or missing configuration variables: DATABASE_URL, JWT_SECRET"
    )


def test_openai_conditional_configuration_names_missing_variables_safely(
    monkeypatch: pytest.MonkeyPatch,
    test_environment: None,
) -> None:
    monkeypatch.setenv("AI_PROVIDER", "openai_compatible")
    monkeypatch.delenv("AI_BASE_URL", raising=False)
    monkeypatch.delenv("AI_API_KEY", raising=False)
    with pytest.raises(ConfigurationError) as error:
        load_settings()
    assert str(error.value) == (
        "Invalid or missing configuration variables: AI_API_KEY, AI_BASE_URL"
    )


@pytest.mark.parametrize("value", ["NaN", "Infinity", "-Infinity"])
def test_ai_rates_must_be_finite(
    monkeypatch: pytest.MonkeyPatch, test_environment: None, value: str
) -> None:
    monkeypatch.setenv("AI_INPUT_COST_PER_MILLION", value)
    with pytest.raises(ConfigurationError) as error:
        load_settings()
    assert "AI_INPUT_COST_PER_MILLION" in str(error.value)
    assert value not in str(error.value)


def test_embedding_configuration_is_conditional_safe_and_bounded(
    monkeypatch: pytest.MonkeyPatch, test_environment: None
) -> None:
    monkeypatch.setenv("EMBEDDING_PROVIDER", "openai_compatible")
    monkeypatch.delenv("EMBEDDING_BASE_URL", raising=False)
    monkeypatch.delenv("EMBEDDING_API_KEY", raising=False)
    with pytest.raises(ConfigurationError) as error:
        load_settings()
    assert str(error.value) == (
        "Invalid or missing configuration variables: EMBEDDING_API_KEY, EMBEDDING_BASE_URL"
    )
    monkeypatch.setenv("EMBEDDING_PROVIDER", "fake")
    monkeypatch.setenv("EMBEDDING_CHUNK_SIZE", "256")
    monkeypatch.setenv("EMBEDDING_CHUNK_OVERLAP", "256")
    with pytest.raises(ConfigurationError) as error:
        load_settings()
    assert "EMBEDDING_CHUNK_OVERLAP" in str(error.value)
    assert "256" not in str(error.value)


def test_production_env_and_optional_saas_defaults(
    monkeypatch: pytest.MonkeyPatch, test_environment: None
) -> None:
    monkeypatch.setenv("FLOWTRACER_ENV", "production")
    monkeypatch.setenv("JWT_SECRET", "prod-unique-signing-secret-at-least-32-bytes")
    monkeypatch.delenv("CORS_ALLOW_ORIGINS", raising=False)
    monkeypatch.delenv("ALLOW_LOCAL_LLM_HTTP", raising=False)
    monkeypatch.delenv("AI_RESPONSE_FORMAT", raising=False)

    settings = load_settings()
    assert settings.environment == "production"
    assert settings.cors_allow_origins == ()
    assert settings.allow_local_llm_http is False
    assert settings.ai_response_format == "json_schema"


@pytest.mark.parametrize(
    "example_secret",
    [
        "local-example-only-change-before-any-shared-deployment",
        "unit-test-jwt-secret-at-least-32-bytes-long",
        "openapi-export-placeholder-at-least-32-bytes",
    ],
)
def test_production_env_rejects_checked_in_example_jwt_secrets(
    monkeypatch: pytest.MonkeyPatch,
    test_environment: None,
    example_secret: str,
) -> None:
    monkeypatch.setenv("FLOWTRACER_ENV", "production")
    monkeypatch.setenv("JWT_SECRET", example_secret)

    with pytest.raises(ConfigurationError) as error:
        load_settings()
    assert "JWT_SECRET" in str(error.value)
    assert example_secret not in str(error.value)


def test_invalid_cors_and_response_format_fail_fast_without_leaking_values(
    monkeypatch: pytest.MonkeyPatch, test_environment: None
) -> None:
    monkeypatch.setenv("CORS_ALLOW_ORIGINS", "https://user:secret-origin@example.com")
    with pytest.raises(ConfigurationError) as cors_error:
        load_settings()
    assert "CORS_ALLOW_ORIGINS" in str(cors_error.value)
    assert "secret-origin" not in str(cors_error.value)

    monkeypatch.delenv("CORS_ALLOW_ORIGINS", raising=False)
    monkeypatch.setenv("AI_RESPONSE_FORMAT", "secret-invalid-format")
    with pytest.raises(ConfigurationError) as format_error:
        load_settings()
    assert "AI_RESPONSE_FORMAT" in str(format_error.value)
    assert "secret-invalid-format" not in str(format_error.value)
