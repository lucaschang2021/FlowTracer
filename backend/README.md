# FlowTracer backend

FastAPI powers the web beta and desktop client. The [Vercel entrypoint](vercel_entry.py) runs bounded inline collection plus `CRON_SECRET`-protected Vercel Schedule endpoints (`/api/internal/schedules/collect`, `/api/internal/schedules/daily-digest`, `/api/internal/schedules/evaluate`). The standalone deployment uses Celery workers and Beat for background tasks. See the [deployment guide](../docs/CLOUD-FREE-DEPLOY.md) for both layouts.

## Alpha backend handoff

BE-8 freezes and verifies the complete offline Alpha backend contract without adding business
capability. Start with:

- `FRONTEND-HANDOFF.md` for the frozen REST/WebSocket consumer contract.
- `openapi/flowtracer-alpha-v0.1.json` for generated request/response schemas.
- `ALPHA-OPERATIONS.md` for Quick Start, environment, migration, recovery, and testing.
- `PERFORMANCE-BASELINE.md` for the bounded local performance reference.
- `DEVELOPMENT.md` for implementation security constraints and developer commands.

