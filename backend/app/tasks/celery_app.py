from __future__ import annotations

import ssl
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from celery import Celery
from celery.schedules import crontab

from app.core.config import get_settings
from app.core.logging import configure_logging


def _needs_default_rediss_ssl(url: str) -> bool:
    parsed = urlsplit(url)
    if parsed.scheme.lower() != "rediss":
        return False
    query_keys = {key.lower() for key, _value in parse_qsl(parsed.query, keep_blank_values=True)}
    return "ssl_cert_reqs" not in query_keys


def build_celery_ssl_conf(broker_url: str, backend_url: str) -> dict[str, Any]:
    """Enable strict CERT_REQUIRED TLS automatically for rediss:// URLs (e.g. Upstash)."""
    ssl_conf: dict[str, Any] = {}
    if _needs_default_rediss_ssl(broker_url):
        ssl_conf["broker_use_ssl"] = {"ssl_cert_reqs": ssl.CERT_REQUIRED}
    if _needs_default_rediss_ssl(backend_url):
        ssl_conf["redis_backend_use_ssl"] = {"ssl_cert_reqs": ssl.CERT_REQUIRED}
    return ssl_conf


settings = get_settings()
configure_logging(settings, service="flowtracer-worker")

_broker_url = settings.celery_broker_url.get_secret_value()
_backend_url = settings.celery_result_backend.get_secret_value()

celery_app = Celery(
    "flowtracer",
    broker=_broker_url,
    backend=_backend_url,
    include=[
        "app.tasks.health",
        "app.tasks.acquisition",
        "app.tasks.intelligence",
        "app.tasks.notifications",
        "app.tasks.opportunity",
    ],
)
celery_app.conf.update(
    accept_content=["json"],
    task_serializer="json",
    result_serializer="json",
    timezone="UTC",
    enable_utc=True,
    task_track_started=True,
    worker_hijack_root_logger=False,
    worker_redirect_stdouts=False,
    **build_celery_ssl_conf(_broker_url, _backend_url),
    beat_schedule={
        "schedule-due-sources": {
            "task": "flowtracer.tasks.acquisition.schedule_due_sources",
            "schedule": 60.0,
        },
        "dispatch-queued-runs": {
            "task": "flowtracer.tasks.acquisition.dispatch_queued_runs",
            "schedule": 60.0,
        },
        "dispatch-fetched-raw-items": {
            "task": "flowtracer.tasks.intelligence.dispatch_fetched_raw_items",
            "schedule": 60.0,
        },
        "dispatch-pending-analyses": {
            "task": "flowtracer.tasks.intelligence.dispatch_pending_analyses",
            "schedule": 60.0,
        },
        "recover-stale-analyses": {
            "task": "flowtracer.tasks.intelligence.recover_stale_analyses",
            "schedule": 60.0,
        },
        "dispatch-embedding-documents": {
            "task": "flowtracer.tasks.intelligence.dispatch_embedding_documents",
            "schedule": 60.0,
        },
        "dispatch-notifications": {
            "task": "flowtracer.tasks.notifications.dispatch_notifications",
            "schedule": 60.0,
        },
        "dispatch-daily-webhook-digests": {
            "task": "flowtracer.tasks.notifications.dispatch_daily_webhook_digests",
            "schedule": crontab(hour=1, minute=0),
        },
        "dispatch-opportunity-evaluations": {
            "task": "flowtracer.tasks.opportunity.dispatch_opportunity_evaluations",
            "schedule": 60.0,
        },
    },
)
