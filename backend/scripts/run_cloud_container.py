#!/usr/bin/env python3
"""Pure-stdlib single-container supervisor for FlowTracer free-tier cloud deployments.

Runs optional bounded-retry Alembic migrations, then supervises Uvicorn (API) and
an optional embedded single-process Celery worker + beat scheduler (``--pool=solo``)
within a single non-root container. Never prints secrets or raw connection URLs.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

DEFAULT_PORT = 8000
DEFAULT_MIGRATION_ATTEMPTS = 3
DEFAULT_MIGRATION_BACKOFFS: tuple[float, ...] = (5.0, 10.0)
DEFAULT_POLL_INTERVAL_SECONDS = 0.25
DEFAULT_SHUTDOWN_TIMEOUT_SECONDS = 10.0
CELERY_BEAT_SCHEDULE_PATH = "/tmp/flowtracer-celerybeat-schedule"  # noqa: S108

_TRUTHY_FLAGS: frozenset[str] = frozenset({"1", "true", "yes", "on"})
_FALSY_FLAGS: frozenset[str] = frozenset({"0", "false", "no", "off"})


class ManagedProcess(Protocol):
    pid: int

    def poll(self) -> int | None: ...

    def terminate(self) -> None: ...

    def kill(self) -> None: ...

    def wait(self, timeout: float | None = None) -> int: ...


@dataclass(frozen=True, slots=True)
class CloudRuntimeConfig:
    port: int
    auto_migrate: bool
    embedded_worker: bool


def _log(message: str) -> None:
    sys.stderr.write(f"[cloud-runtime] {message}\n")
    sys.stderr.flush()


def parse_port(env: Mapping[str, str]) -> int:
    raw = (env.get("PORT") or env.get("FLOWTRACER_API_PORT") or str(DEFAULT_PORT)).strip()
    if not raw.isascii() or not raw.isdecimal():
        raise ValueError("PORT must be an integer between 1 and 65535")
    port = int(raw)
    if not 1 <= port <= 65535:
        raise ValueError("PORT must be an integer between 1 and 65535")
    return port


def parse_bool_flag(env: Mapping[str, str], name: str, *, default: bool = True) -> bool:
    raw = env.get(name)
    if raw is None or not raw.strip():
        return default
    normalized = raw.strip().lower()
    if normalized in _TRUTHY_FLAGS:
        return True
    if normalized in _FALSY_FLAGS:
        return False
    raise ValueError(f"{name} must be a boolean value (true/false)")


def load_runtime_config(env: Mapping[str, str]) -> CloudRuntimeConfig:
    return CloudRuntimeConfig(
        port=parse_port(env),
        auto_migrate=parse_bool_flag(env, "AUTO_MIGRATE", default=True),
        embedded_worker=parse_bool_flag(env, "EMBEDDED_WORKER", default=True),
    )


def build_alembic_command() -> list[str]:
    return [sys.executable, "-m", "alembic", "upgrade", "head"]


def build_uvicorn_command(port: int) -> list[str]:
    return [
        sys.executable,
        "-m",
        "uvicorn",
        "app.main:app",
        "--host",
        "0.0.0.0",  # noqa: S104 - container entrypoint must bind all interfaces
        "--port",
        str(port),
        "--no-access-log",
    ]


def build_celery_command() -> list[str]:
    return [
        sys.executable,
        "-m",
        "celery",
        "-A",
        "app.tasks.celery_app:celery_app",
        "worker",
        "--beat",
        "--schedule",
        CELERY_BEAT_SCHEDULE_PATH,
        "--concurrency=1",
        "--pool=solo",
        "--loglevel=WARNING",
    ]


def _default_run_migration(command: Sequence[str]) -> int:
    completed = subprocess.run(list(command), check=False)  # noqa: S603
    return int(completed.returncode)


def _default_spawn(command: Sequence[str]) -> ManagedProcess:
    return subprocess.Popen(list(command))  # noqa: S603


def run_migrations_with_retry(
    *,
    run_cmd: Callable[[Sequence[str]], int] = _default_run_migration,
    sleep: Callable[[float], None] = time.sleep,
    max_attempts: int = DEFAULT_MIGRATION_ATTEMPTS,
    backoffs: Sequence[float] = DEFAULT_MIGRATION_BACKOFFS,
) -> None:
    if max_attempts < 1:
        raise ValueError("max_attempts must be at least 1")
    command = build_alembic_command()
    for attempt in range(1, max_attempts + 1):
        _log(f"Running database migrations (attempt {attempt}/{max_attempts})...")
        return_code = run_cmd(command)
        if return_code == 0:
            _log("Database migrations completed.")
            return
        _log(f"Database migration attempt {attempt}/{max_attempts} failed (exit={return_code}).")
        if attempt < max_attempts:
            delay = backoffs[min(attempt - 1, len(backoffs) - 1)] if backoffs else 0.0
            if delay > 0:
                _log(f"Waiting {delay:g}s before retrying migrations...")
                sleep(delay)
    raise RuntimeError(f"Database migrations failed after {max_attempts} attempts")


def _stop_children(
    children: Sequence[tuple[str, ManagedProcess]],
    *,
    timeout: float,
) -> None:
    for name, proc in children:
        if proc.poll() is None:
            _log(f"Terminating {name} (pid={proc.pid})...")
            try:
                proc.terminate()
            except OSError:
                pass
    deadline = time.monotonic() + max(0.1, timeout)
    for name, proc in children:
        if proc.poll() is not None:
            continue
        remaining = max(0.05, deadline - time.monotonic())
        try:
            proc.wait(timeout=remaining)
        except subprocess.TimeoutExpired:
            _log(f"Force-killing {name} (pid={proc.pid}) after graceful timeout...")
            try:
                proc.kill()
                proc.wait(timeout=2.0)
            except (OSError, subprocess.TimeoutExpired):
                pass


def supervise_processes(
    config: CloudRuntimeConfig,
    *,
    spawn: Callable[[Sequence[str]], ManagedProcess] = _default_spawn,
    sleep: Callable[[float], None] = time.sleep,
    poll_interval: float = DEFAULT_POLL_INTERVAL_SECONDS,
    shutdown_timeout: float = DEFAULT_SHUTDOWN_TIMEOUT_SECONDS,
    register_signals: bool = True,
) -> int:
    specs: list[tuple[str, list[str]]] = [("uvicorn", build_uvicorn_command(config.port))]
    if config.embedded_worker:
        specs.append(("celery", build_celery_command()))

    children: list[tuple[str, ManagedProcess]] = []
    shutdown_state = {"requested": False, "signal": 0}

    def _handle_signal(signum: int, _frame: Any) -> None:
        if not shutdown_state["requested"]:
            _log(f"Received shutdown signal {signum}; stopping child processes...")
        shutdown_state["requested"] = True
        shutdown_state["signal"] = signum
        for _name, proc in children:
            if proc.poll() is None:
                try:
                    proc.terminate()
                except OSError:
                    pass

    previous_handlers: list[tuple[int, Any]] = []
    if register_signals:
        for sig_name in ("SIGTERM", "SIGINT"):
            sig = getattr(signal, sig_name, None)
            if sig is not None:
                previous_handlers.append((sig, signal.getsignal(sig)))
                signal.signal(sig, _handle_signal)

    try:
        for name, command in specs:
            proc = spawn(command)
            children.append((name, proc))
            _log(f"Started {name} (pid={proc.pid}).")

        while True:
            if shutdown_state["requested"]:
                _stop_children(children, timeout=shutdown_timeout)
                return 0
            for name, proc in children:
                exit_code = proc.poll()
                if exit_code is not None:
                    _log(
                        f"Child process {name} exited unexpectedly (exit={exit_code}); "
                        "stopping sibling processes."
                    )
                    _stop_children(children, timeout=shutdown_timeout)
                    return exit_code if exit_code != 0 else 1
            sleep(poll_interval)
    except Exception:
        _stop_children(children, timeout=shutdown_timeout)
        raise
    finally:
        for sig, prev in previous_handlers:
            signal.signal(sig, prev)


def main(env: Mapping[str, str] | None = None) -> int:
    resolved_env = os.environ if env is None else env
    try:
        config = load_runtime_config(resolved_env)
    except ValueError as exc:
        _log(f"Invalid cloud runtime configuration: {exc}")
        return 2

    _log(
        f"Booting cloud container on port {config.port} "
        f"(auto_migrate={config.auto_migrate}, embedded_worker={config.embedded_worker})."
    )
    if config.auto_migrate:
        try:
            run_migrations_with_retry()
        except RuntimeError as exc:
            _log(str(exc))
            return 1

    return supervise_processes(config)


if __name__ == "__main__":
    raise SystemExit(main())
