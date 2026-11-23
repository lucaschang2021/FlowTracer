from __future__ import annotations

import importlib.util
import signal
import ssl
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
import yaml

from app.db.session import prepare_asyncpg_engine_args
from app.tasks.celery_app import build_celery_ssl_conf

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_ROOT = REPO_ROOT / "backend"
SUPERVISOR_PATH = BACKEND_ROOT / "scripts" / "run_cloud_container.py"


def _load_supervisor_module() -> Any:
    spec = importlib.util.spec_from_file_location("run_cloud_container", SUPERVISOR_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class _FakeProcess:
    def __init__(
        self,
        pid: int,
        *,
        exit_after_polls: int | None = None,
        exit_code: int = 0,
        refuse_terminate: bool = False,
    ) -> None:
        self.pid = pid
        self._polls = 0
        self._exit_after_polls = exit_after_polls
        self._exit_code = exit_code
        self._refuse_terminate = refuse_terminate
        self._returncode: int | None = None
        self.terminated = False
        self.killed = False
        self.wait_calls = 0

    def poll(self) -> int | None:
        if self._returncode is not None:
            return self._returncode
        self._polls += 1
        if self._exit_after_polls is not None and self._polls >= self._exit_after_polls:
            self._returncode = self._exit_code
        return self._returncode

    def terminate(self) -> None:
        self.terminated = True
        if not self._refuse_terminate and self._returncode is None:
            self._returncode = 0

    def kill(self) -> None:
        self.killed = True
        self._returncode = -9

    def wait(self, timeout: float | None = None) -> int:
        self.wait_calls += 1
        if self._returncode is None:
            raise subprocess.TimeoutExpired(cmd="fake", timeout=timeout or 0.1)
        return self._returncode


@pytest.mark.parametrize("sslmode", ["require", "verify-ca", "verify-full", "REQUIRE"])
def test_prepare_asyncpg_engine_args_handles_neon_and_supabase_tls(sslmode: str) -> None:
    raw = (
        "postgresql+asyncpg://user:secret-pass@ep-cool-host.neon.tech/neondb"
        f"?sslmode={sslmode}&channel_binding=require&application_name=flowtracer"
    )
    cleaned_url, connect_args = prepare_asyncpg_engine_args(raw)

    assert "sslmode" not in cleaned_url
    assert "channel_binding" not in cleaned_url
    assert "application_name=flowtracer" in cleaned_url
    assert cleaned_url.startswith("postgresql+asyncpg://user:secret-pass@ep-cool-host.neon.tech/")
    ssl_ctx = connect_args["ssl"]
    assert isinstance(ssl_ctx, ssl.SSLContext)
    assert ssl_ctx.verify_mode == ssl.CERT_REQUIRED
    assert ssl_ctx.check_hostname is True


def test_prepare_asyncpg_engine_args_disable_and_local_passthrough() -> None:
    local_url = "postgresql+asyncpg://flowtracer:local-only@localhost:5432/flowtracer"
    assert prepare_asyncpg_engine_args(local_url) == (local_url, {})

    local_with_app = f"{local_url}?application_name=flowtracer"
    assert prepare_asyncpg_engine_args(local_with_app) == (local_with_app, {})

    disabled_url = f"{local_url}?sslmode=disable&channel_binding=prefer"
    cleaned, connect_args = prepare_asyncpg_engine_args(disabled_url)
    assert cleaned == local_url
    assert connect_args == {}

    channel_only = f"{local_url}?channel_binding=require"
    cleaned_cb, cb_args = prepare_asyncpg_engine_args(channel_only)
    assert cleaned_cb == local_url
    assert cb_args == {}


def test_prepare_asyncpg_engine_args_rejects_unsupported_or_conflicting_sslmode_safely() -> None:
    secret = "super-secret-neon-pw"  # noqa: S105
    unsupported = f"postgresql+asyncpg://user:{secret}@db.example.com/app?sslmode=prefer"
    with pytest.raises(ValueError) as err:
        prepare_asyncpg_engine_args(unsupported)
    assert secret not in str(err.value)

    conflicting = (
        f"postgresql+asyncpg://user:{secret}@db.example.com/app?sslmode=require&sslmode=disable"
    )
    with pytest.raises(ValueError) as conflict_err:
        prepare_asyncpg_engine_args(conflicting)
    assert secret not in str(conflict_err.value)


def test_celery_ssl_conf_enables_cert_required_for_rediss_only() -> None:
    local_conf = build_celery_ssl_conf("redis://localhost:6379/0", "redis://localhost:6379/1")
    assert local_conf == {}

    upstash_url = "rediss://default:secret@example.upstash.io:6379/0"
    upstash_conf = build_celery_ssl_conf(upstash_url, upstash_url)
    assert upstash_conf == {
        "broker_use_ssl": {"ssl_cert_reqs": ssl.CERT_REQUIRED},
        "redis_backend_use_ssl": {"ssl_cert_reqs": ssl.CERT_REQUIRED},
    }

    explicit_url = f"{upstash_url}?ssl_cert_reqs=CERT_REQUIRED"
    assert build_celery_ssl_conf(explicit_url, explicit_url) == {}

    mixed_conf = build_celery_ssl_conf(upstash_url, "redis://localhost:6379/1")
    assert mixed_conf == {"broker_use_ssl": {"ssl_cert_reqs": ssl.CERT_REQUIRED}}


def test_cloud_supervisor_port_and_boolean_parsing() -> None:
    supervisor = _load_supervisor_module()

    assert supervisor.parse_port({}) == 8000
    assert supervisor.parse_port({"FLOWTRACER_API_PORT": "9001"}) == 9001
    assert supervisor.parse_port({"PORT": "10000", "FLOWTRACER_API_PORT": "9001"}) == 10000

    for bad_port in ("0", "65536", "-1", "abc", "8000.5"):
        with pytest.raises(ValueError):
            supervisor.parse_port({"PORT": bad_port})

    assert supervisor.parse_bool_flag({}, "AUTO_MIGRATE", default=True) is True
    assert supervisor.parse_bool_flag({"AUTO_MIGRATE": "false"}, "AUTO_MIGRATE") is False
    assert supervisor.parse_bool_flag({"EMBEDDED_WORKER": "0"}, "EMBEDDED_WORKER") is False
    assert supervisor.parse_bool_flag({"EMBEDDED_WORKER": "YES"}, "EMBEDDED_WORKER") is True
    with pytest.raises(ValueError):
        supervisor.parse_bool_flag({"AUTO_MIGRATE": "maybe"}, "AUTO_MIGRATE")


def test_cloud_supervisor_migration_retry_and_exhaustion() -> None:
    supervisor = _load_supervisor_module()

    attempts = 0
    sleeps: list[float] = []
    seen_commands: list[list[str]] = []

    def flaky_migrate(cmd: Sequence[str]) -> int:
        nonlocal attempts
        attempts += 1
        seen_commands.append(list(cmd))
        return 0 if attempts == 3 else 1

    supervisor.run_migrations_with_retry(
        run_cmd=flaky_migrate,
        sleep=sleeps.append,
        max_attempts=3,
        backoffs=(5.0, 10.0),
    )
    assert attempts == 3
    assert sleeps == [5.0, 10.0]
    assert seen_commands[0][-3:] == ["alembic", "upgrade", "head"]

    fail_sleeps: list[float] = []
    with pytest.raises(RuntimeError, match="failed after 3 attempts"):
        supervisor.run_migrations_with_retry(
            run_cmd=lambda _cmd: 2,
            sleep=fail_sleeps.append,
            max_attempts=3,
            backoffs=(5.0, 10.0),
        )
    assert fail_sleeps == [5.0, 10.0]


def test_cloud_supervisor_handles_sigterm_and_unexpected_child_exit() -> None:
    supervisor = _load_supervisor_module()
    cfg = supervisor.CloudRuntimeConfig(port=10000, auto_migrate=False, embedded_worker=True)

    # 1. Clean SIGTERM forwards terminate to both uvicorn and celery and exits 0.
    procs_sig = [_FakeProcess(101), _FakeProcess(102)]
    spawned_cmds: list[list[str]] = []

    def spawn_sig(cmd: Sequence[str]) -> _FakeProcess:
        spawned_cmds.append(list(cmd))
        return procs_sig[len(spawned_cmds) - 1]

    def sleep_then_sigterm(_interval: float) -> None:
        handler = signal.getsignal(signal.SIGTERM)
        assert callable(handler)
        handler(signal.SIGTERM, None)

    rc = supervisor.supervise_processes(
        cfg,
        spawn=spawn_sig,
        sleep=sleep_then_sigterm,
        poll_interval=0.01,
        shutdown_timeout=0.5,
        register_signals=True,
    )
    assert rc == 0
    assert procs_sig[0].terminated and procs_sig[1].terminated
    assert "--port" in spawned_cmds[0] and "10000" in spawned_cmds[0]
    assert "--pool=solo" in spawned_cmds[1] and "--beat" in spawned_cmds[1]

    # 2. Unexpected worker exit terminates uvicorn and exits non-zero (even if worker exited 0).
    procs_crash = [_FakeProcess(201, refuse_terminate=True), _FakeProcess(202, exit_after_polls=1)]
    idx = {"n": 0}

    def spawn_crash(_cmd: Sequence[str]) -> _FakeProcess:
        proc = procs_crash[idx["n"]]
        idx["n"] += 1
        return proc

    crash_rc = supervisor.supervise_processes(
        cfg,
        spawn=spawn_crash,
        sleep=lambda _interval: None,
        poll_interval=0.01,
        shutdown_timeout=0.1,
        register_signals=False,
    )
    assert crash_rc == 1
    assert procs_crash[0].terminated
    assert procs_crash[0].killed

    # 3. EMBEDDED_WORKER=false starts only uvicorn.
    api_only_cfg = supervisor.CloudRuntimeConfig(
        port=8080, auto_migrate=False, embedded_worker=False
    )
    api_cmds: list[list[str]] = []

    def spawn_api_only(cmd: Sequence[str]) -> _FakeProcess:
        api_cmds.append(list(cmd))
        return _FakeProcess(301, exit_after_polls=1, exit_code=7)

    api_rc = supervisor.supervise_processes(
        api_only_cfg,
        spawn=spawn_api_only,
        sleep=lambda _interval: None,
        poll_interval=0.01,
        shutdown_timeout=0.1,
        register_signals=False,
    )
    assert api_rc == 7
    assert len(api_cmds) == 1
    assert "uvicorn" in api_cmds[0]


def test_render_blueprint_and_dockerfile_have_valid_structure_and_no_hardcoded_secrets() -> None:
    render_data = yaml.safe_load((REPO_ROOT / "render.yaml").read_text(encoding="utf-8"))
    assert isinstance(render_data, dict)
    services = render_data["services"]
    assert isinstance(services, list) and len(services) == 1
    web = services[0]
    assert web["type"] == "web"
    assert web["runtime"] == "docker"
    assert web["plan"] == "free"
    assert web["dockerfilePath"] == "./backend/Dockerfile"
    assert web["dockerContext"] == "./backend"
    assert web["dockerCommand"] == "python scripts/run_cloud_container.py"
    assert web["healthCheckPath"] == "/api/v1/health/live"

    env_map = {item["key"]: item for item in web["envVars"]}
    required_sync_false = {
        "DATABASE_URL",
        "REDIS_URL",
        "CELERY_BROKER_URL",
        "CELERY_RESULT_BACKEND",
        "JWT_SECRET",
        "CORS_ALLOW_ORIGINS",
        "AI_BASE_URL",
        "AI_API_KEY",
        "EMBEDDING_BASE_URL",
        "EMBEDDING_API_KEY",
    }
    for key in required_sync_false:
        assert key in env_map
        assert env_map[key].get("sync") is False
        assert "value" not in env_map[key]

    required_defaults = {
        "FLOWTRACER_ENV": "production",
        "AI_PROVIDER": "fake",
        "AI_MODEL": "flowtracer-fake-v1",
        "AI_RESPONSE_FORMAT": "json_object",
        "EMBEDDING_PROVIDER": "fake",
        "EMBEDDING_MODEL": "flowtracer-fake-embedding-v1",
        "AUTO_MIGRATE": "true",
        "EMBEDDED_WORKER": "true",
        "ALLOW_LOCAL_LLM_HTTP": "false",
        "FREE_BETA_MAX_RADARS": "3",
        "FREE_BETA_MAX_SOURCES": "15",
        "FREE_BETA_DAILY_ANALYSES": "50",
    }
    for key, expected in required_defaults.items():
        assert env_map[key]["value"] == expected

    dockerfile_text = (BACKEND_ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "COPY scripts/run_cloud_container.py ./scripts/run_cloud_container.py" in dockerfile_text
    assert (
        'CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]'
        in dockerfile_text
    )

    alembic_env_text = (BACKEND_ROOT / "alembic" / "env.py").read_text(encoding="utf-8")
    assert "prepare_asyncpg_engine_args" in alembic_env_text
