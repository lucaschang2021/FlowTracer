"""Real SQLAlchemy ORM + SQLite PRAGMA foreign_keys=ON tests for Wave 4 remediation.

Covers:
- P1-1: Real FK-enforced ORM preset first-apply for every curated preset + idempotent re-apply.
- P1-2A & P2-1: Policy profile config stamping, reused-source merge, and discovery/profile handoff.
- P1-3: Manual create_radar / create_source quotas, PostgreSQL advisory-lock serialization, and
  intelligence.run_analysis daily analysis quota enforcement (concurrent in-flight + retry safety).
- P2-2: Default SourceCreate / AcquisitionProfileV1 includes application/pdf while explicit
  narrowing still blocks PDF.
- P2-5: GET /api/v1/opportunities deadline_after + deadline_before + status=active window query.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import (
    CheckConstraint,
    Column,
    ForeignKey,
    MetaData,
    Table,
    create_engine,
    event,
    func,
    select,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session, sessionmaker

from app.api.dependencies import get_current_user, get_session
from app.core.config import Settings, load_settings
from app.core.errors import AppError
from app.domains.preset_catalog import RADAR_PRESETS, sources_for_radar_preset
from app.domains.provider_ports import (
    AnalysisRequest,
    ProviderError,
    ProviderResponse,
    ProviderUsage,
)
from app.main import create_app
from app.models.entities import (
    AIUsageRecord,
    Analysis,
    AnalysisStatus,
    CollectionRun,
    CollectionRunStatus,
    CollectionTriggerType,
    DiscoveryMode,
    Document,
    DocumentStatus,
    Radar,
    RadarSource,
    RadarType,
    RawItem,
    RawItemStatus,
    ResourceStatus,
    Source,
    SourceAcquisitionState,
    SourceFamily,
    SourceType,
    User,
)
from app.models.evidence import AcquisitionSnapshot, SourceArtifact
from app.models.opportunity import OpportunityItem, OpportunityScore
from app.models.saas import UserWebhookConfig
from app.schemas.resources import AcquisitionProfileV1, RadarCreate, SourceCreate
from app.services import (
    intelligence,
    opportunity_evaluation,
    opportunity_queries,
    resources,
    saas_presets,
)
from app.services.acquisition_policy import effective_site_policy
from app.services.saas_quotas import acquire_quota_lock
from app.services.url_normalization import normalize_source_url


@compiles(JSONB, "sqlite")
def _compile_jsonb_sqlite(_type: Any, _compiler: Any, **_kw: Any) -> str:
    return "JSON"


_ORM_MODELS: tuple[Any, ...] = (
    User,
    Radar,
    Source,
    SourceAcquisitionState,
    RadarSource,
    CollectionRun,
    RawItem,
    Document,
    Analysis,
    AIUsageRecord,
    SourceArtifact,
    AcquisitionSnapshot,
    OpportunityItem,
    OpportunityScore,
    UserWebhookConfig,
)


def _sqlite_server_default(col: Column[Any]) -> Any:
    default = col.server_default
    if default is None or not hasattr(default, "arg"):
        return None
    raw = str(default.arg).strip()
    if raw == "now()":
        return text("CURRENT_TIMESTAMP")
    if raw.endswith("::jsonb"):
        return text(raw.removesuffix("::jsonb"))
    if raw == "true":
        return text("1")
    if raw == "false":
        return text("0")
    return default


def _build_sqlite_metadata() -> MetaData:
    meta = MetaData()
    included_tables = {model.__table__.name for model in _ORM_MODELS}
    for model in _ORM_MODELS:
        src_table: Table = model.__table__
        cols: list[Any] = []
        for col in src_table.columns:
            fks = [
                ForeignKey(fk.target_fullname, ondelete=fk.ondelete)
                for fk in col.foreign_keys
                if fk.column.table.name in included_tables
            ]
            cols.append(
                Column(
                    col.name,
                    col.type,
                    *fks,
                    primary_key=col.primary_key,
                    nullable=col.nullable,
                    server_default=_sqlite_server_default(col),
                )
            )
        for constraint in src_table.constraints:
            if isinstance(constraint, CheckConstraint):
                sql_text = str(constraint.sqltext)
                if any(pg in sql_text for pg in ("jsonb_typeof", "pg_column_size", "~", "::")):
                    continue
                cols.append(CheckConstraint(sql_text, name=constraint.name))
        Table(src_table.name, meta, *cols)
    return meta


class _AsyncOrmSessionAdapter:
    """Thin async wrapper around a real SQLAlchemy Session on FK-enforced SQLite."""

    def __init__(self, sync_session: Session) -> None:
        self._sync = sync_session

    @property
    def bind(self) -> Any:
        return self._sync.get_bind()

    def get_bind(self) -> Any:
        return self._sync.get_bind()

    def add(self, instance: Any) -> None:
        self._sync.add(instance)

    async def flush(self) -> None:
        self._sync.flush()

    async def commit(self) -> None:
        self._sync.commit()

    async def rollback(self) -> None:
        self._sync.rollback()

    async def refresh(self, instance: Any) -> None:
        self._sync.refresh(instance)

    async def scalar(self, statement: Any, params: Any = None) -> Any:
        return self._sync.scalar(statement, params)

    async def scalars(self, statement: Any, params: Any = None) -> Any:
        return self._sync.scalars(statement, params)

    async def execute(self, statement: Any, params: Any = None) -> Any:
        return self._sync.execute(statement, params)

    async def close(self) -> None:
        self._sync.close()


class _AsyncOrmSessionFactory:
    def __init__(self, sync_factory: sessionmaker[Session]) -> None:
        self._sync_factory = sync_factory

    @asynccontextmanager
    async def __call__(self) -> AsyncIterator[Any]:
        sync_session = self._sync_factory()
        try:
            yield _AsyncOrmSessionAdapter(sync_session)
        finally:
            sync_session.close()


def _create_fk_sqlite_factory() -> tuple[Any, _AsyncOrmSessionFactory, list[str]]:
    engine = create_engine("sqlite:///:memory:", future=True)
    executed_sql: list[str] = []

    @event.listens_for(engine, "connect")
    def _enable_sqlite_foreign_keys(dbapi_connection: sqlite3.Connection, _record: Any) -> None:
        dbapi_connection.create_function("now", 0, lambda: datetime.now(UTC).isoformat())
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    _build_sqlite_metadata().create_all(engine)

    @event.listens_for(engine, "before_cursor_execute")
    def _capture_sql(
        _conn: Any, _cursor: Any, statement: str, _params: Any, _ctx: Any, _many: bool
    ) -> None:
        executed_sql.append(statement)

    sync_factory = sessionmaker(bind=engine, expire_on_commit=False)
    return engine, _AsyncOrmSessionFactory(sync_factory), executed_sql


async def _seed_user(factory: _AsyncOrmSessionFactory) -> User:
    user = User(
        id=uuid4(),
        email=f"user-{uuid4().hex[:8]}@example.com",
        password_hash="synthetic-argon2-hash",  # noqa: S106
        display_name="ORM Test User",
        is_active=True,
    )
    async with factory() as session:
        session.add(user)
        await session.commit()
    return user


@pytest.mark.asyncio
async def test_apply_every_preset_succeeds_with_real_fk_constraints_and_is_idempotent() -> None:
    engine, factory, executed_sql = _create_fk_sqlite_factory()
    try:
        for preset in RADAR_PRESETS:
            user = await _seed_user(factory)
            executed_sql.clear()
            expected_sources = sources_for_radar_preset(preset.preset_id)

            async with factory() as session:
                first = await saas_presets.apply_radar_preset(
                    session,
                    user_id=user.id,
                    preset_id=preset.preset_id,
                    language="bilingual",
                )

            assert first.preset_id == preset.preset_id
            assert first.sources_created == len(expected_sources)
            assert first.sources_reused == 0
            assert first.sources_bound == len(expected_sources)

            # Verify real SQL insert ordering: parents before FK children.
            inserts = [stmt for stmt in executed_sql if stmt.lstrip().upper().startswith("INSERT")]
            radar_idx = next(i for i, s in enumerate(inserts) if "INTO radars" in s)
            source_idxs = [i for i, s in enumerate(inserts) if "INTO sources " in s]
            state_idxs = [i for i, s in enumerate(inserts) if "INTO source_acquisition_states" in s]
            link_idxs = [i for i, s in enumerate(inserts) if "INTO radar_sources" in s]
            assert source_idxs and state_idxs and link_idxs
            assert radar_idx < min(link_idxs)
            assert max(source_idxs) < min(state_idxs)
            assert max(source_idxs) < min(link_idxs)

            # Verify P1-2A config stamping on every created source and exact idempotent re-apply.
            async with factory() as session:
                sources_rows = (
                    await session.scalars(select(Source).where(Source.user_id == user.id))
                ).all()
                assert len(sources_rows) == len(expected_sources)
                for row in sources_rows:
                    assert row.config["opportunity_profile"] == "policy-tender-grant-v1"
                    assert row.config["policy_profile_enabled"] is True
                    validated_profile = AcquisitionProfileV1.model_validate(row.acquisition_profile)
                    if row.source_type == SourceType.URL:
                        assert row.discovery_mode.value in {"same_path", "same_domain"}
                        assert validated_profile.resource_budget.max_depth == 1
                        assert validated_profile.resource_budget.max_pages == 25
                        assert validated_profile.resource_budget.max_requests == 40
                        assert (
                            "application/pdf" in validated_profile.site_policy.allowed_content_types
                        )
                    else:
                        assert row.discovery_mode.value == "single_page"
                        assert validated_profile.content_profile == "feed"

                second = await saas_presets.apply_radar_preset(
                    session,
                    user_id=user.id,
                    preset_id=preset.preset_id,
                    language="bilingual",
                )
                assert second.radar_id == first.radar_id
                assert second.sources_created == 0
                assert second.sources_reused == len(expected_sources)
                assert second.sources_bound == 0

                radar_count = await session.scalar(
                    select(func.count()).select_from(Radar).where(Radar.user_id == user.id)
                )
                source_count = await session.scalar(
                    select(func.count()).select_from(Source).where(Source.user_id == user.id)
                )
                link_count = await session.scalar(
                    select(func.count())
                    .select_from(RadarSource)
                    .where(RadarSource.radar_id == first.radar_id)
                )
                assert radar_count == 1
                assert source_count == len(expected_sources)
                assert link_count == len(expected_sources)
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_preset_apply_merges_reused_source_config_and_honors_payload_profile() -> None:
    engine, factory, _sql = _create_fk_sqlite_factory()
    try:
        user = await _seed_user(factory)
        preset_sources = sources_for_radar_preset("cn-central-provincial-policy")
        assert len(preset_sources) >= 3
        async with factory() as session:
            manual_source = await resources.create_source(
                session,
                user_id=user.id,
                payload=SourceCreate.model_validate(
                    {
                        "name": "Existing Gov",
                        "source_type": preset_sources[0].source_type,
                        "url": preset_sources[0].url,
                        "config": {"custom_note": "keep-user-key"},
                    }
                ),
            )
            custom_profile_source = await resources.create_source(
                session,
                user_id=user.id,
                payload=SourceCreate.model_validate(
                    {
                        "name": "Existing Custom Profile",
                        "source_type": preset_sources[1].source_type,
                        "url": preset_sources[1].url,
                        "config": {"opportunity_profile": "custom-user-profile-v1"},
                    }
                ),
            )
            assert manual_source.config == {"custom_note": "keep-user-key"}
            assert custom_profile_source.config == {"opportunity_profile": "custom-user-profile-v1"}

        async with factory() as session:
            applied = await saas_presets.apply_radar_preset(
                session,
                user_id=user.id,
                preset_id="cn-central-provincial-policy",
                language="zh",
            )
            assert applied.sources_reused == 2
            assert applied.sources_created == len(preset_sources) - 2
            assert applied.sources_bound == len(preset_sources)

            reused = await session.scalar(select(Source).where(Source.id == manual_source.id))
            assert reused is not None
            assert reused.config == {
                "custom_note": "keep-user-key",
                "opportunity_profile": "policy-tender-grant-v1",
                "policy_profile_enabled": True,
            }

            preserved = await session.scalar(
                select(Source).where(Source.id == custom_profile_source.id)
            )
            assert preserved is not None
            assert preserved.config == {"opportunity_profile": "custom-user-profile-v1"}

            created_rows = (
                await session.scalars(
                    select(Source).where(
                        Source.user_id == user.id,
                        Source.id.not_in([manual_source.id, custom_profile_source.id]),
                    )
                )
            ).all()
            assert len(created_rows) == 1
            created = created_rows[0]
            assert created.discovery_mode.value in {"same_path", "same_domain"}
            assert created.acquisition_profile["resource_budget"]["max_depth"] == 1
            assert created.acquisition_profile["resource_budget"]["max_pages"] == 25
            assert created.acquisition_profile["resource_budget"]["max_requests"] == 40
            assert (
                "application/pdf"
                in created.acquisition_profile["site_policy"]["allowed_content_types"]
            )
            assert len(created.acquisition_profile["site_policy"]["allow_paths"]) >= 1
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_manual_create_radar_and_source_enforce_quotas_and_pg_advisory_lock(
    monkeypatch: pytest.MonkeyPatch,
    test_environment: None,
) -> None:
    monkeypatch.setenv("FREE_BETA_MAX_RADARS", "1")
    monkeypatch.setenv("FREE_BETA_MAX_SOURCES", "1")
    limited = load_settings()

    engine, factory, _sql = _create_fk_sqlite_factory()
    try:
        user = await _seed_user(factory)
        async with factory() as session:
            await resources.create_radar(
                session,
                user_id=user.id,
                payload=RadarCreate(
                    name="Radar One",
                    goal="Track tenders",
                    radar_type=RadarType.POLICY,
                ),
                settings=limited,
            )
            with pytest.raises(AppError) as radar_err:
                await resources.create_radar(
                    session,
                    user_id=user.id,
                    payload=RadarCreate(
                        name="Radar Two",
                        goal="Exceeds quota",
                        radar_type=RadarType.POLICY,
                    ),
                    settings=limited,
                )
            assert radar_err.value.status_code == 429
            assert radar_err.value.code == "quota_exceeded"
            assert radar_err.value.details["resource"] == "radars"

            await resources.create_source(
                session,
                user_id=user.id,
                payload=SourceCreate(
                    name="Source One",
                    source_type=SourceType.RSS,
                    url="https://example.org/feed1.xml",
                ),
                settings=limited,
            )
            with pytest.raises(AppError) as source_err:
                await resources.create_source(
                    session,
                    user_id=user.id,
                    payload=SourceCreate(
                        name="Source Two",
                        source_type=SourceType.RSS,
                        url="https://example.org/feed2.xml",
                    ),
                    settings=limited,
                )
            assert source_err.value.status_code == 429
            assert source_err.value.code == "quota_exceeded"
            assert source_err.value.details["resource"] == "sources"
    finally:
        engine.dispose()

    # Verify PostgreSQL dialect triggers transaction-scoped advisory lock.
    executed_locks: list[tuple[str, dict[str, Any]]] = []

    class _FakePgDialect:
        name = "postgresql"

    class _FakePgBind:
        dialect = _FakePgDialect()

    class _FakePgSession:
        bind = _FakePgBind()

        async def execute(self, stmt: Any, params: dict[str, Any]) -> None:
            executed_locks.append((str(stmt), params))

    uid = uuid4()
    await acquire_quota_lock(_FakePgSession(), scope="radars", user_id=uid)  # type: ignore[arg-type]
    assert len(executed_locks) == 1
    assert "pg_advisory_xact_lock" in executed_locks[0][0]
    assert isinstance(executed_locks[0][1]["key"], int)


class _CountingAnalysisProvider:
    name = "fake-counting"
    model = "fake-counting-v1"

    def __init__(self, *, fail_with: ProviderError | None = None) -> None:
        self.calls = 0
        self.fail_with = fail_with

    async def analyze(
        self, request: AnalysisRequest, *, repair_error: str | None = None
    ) -> ProviderResponse:
        self.calls += 1
        if self.fail_with is not None:
            raise self.fail_with
        payload = {
            "summary": f"Summary for {request.title}",
            "category": request.categories[0] if request.categories else "other",
            "relevance": 85,
            "importance": 80,
            "novelty": 75,
            "impact": 82,
            "reason": "Fits radar criteria.",
        }
        return ProviderResponse(
            content=json.dumps(payload),
            usage=ProviderUsage(input_tokens=10, output_tokens=20, total_tokens=30),
        )


async def _seed_pending_analysis(
    factory: _AsyncOrmSessionFactory,
    *,
    user_id: UUID,
    radar_id: UUID,
    source_id: UUID,
    run_id: UUID,
    index: int,
    status: AnalysisStatus = AnalysisStatus.PENDING,
) -> UUID:
    raw_id = uuid4()
    doc_id = uuid4()
    analysis_id = uuid4()
    now = datetime.now(UTC)
    async with factory() as session:
        session.add(
            RawItem(
                id=raw_id,
                source_id=source_id,
                collection_run_id=run_id,
                canonical_url=f"https://example.org/notice-{index}",
                title=f"Notice {index}",
                fetched_at=now,
                raw_text="Body",
                item_metadata={},
                content_hash=f"{index:064x}",
                status=RawItemStatus.CLEANED,
            )
        )
        await session.flush()
        session.add(
            Document(
                id=doc_id,
                raw_item_id=raw_id,
                canonical_url=f"https://example.org/notice-{index}",
                title=f"Notice {index}",
                content="Grant solicitation details for policy radar.",
                content_hash=f"{(index + 1000):064x}",
                word_count=6,
                status=DocumentStatus.ANALYZING,
            )
        )
        await session.flush()
        session.add(
            Analysis(
                id=analysis_id,
                document_id=doc_id,
                radar_id=radar_id,
                pipeline_version="alpha-v0.1",
                prompt_version="alpha-v0.1",
                status=status,
                created_at=now,
                updated_at=now,
            )
        )
        await session.commit()
    return analysis_id


@pytest.mark.asyncio
async def test_intelligence_run_analysis_enforces_daily_quota_concurrency_and_retry(
    monkeypatch: pytest.MonkeyPatch,
    test_environment: None,
) -> None:
    monkeypatch.setenv("FREE_BETA_DAILY_ANALYSES", "2")
    quota_settings = load_settings()

    engine, factory, _sql = _create_fk_sqlite_factory()
    try:
        user = await _seed_user(factory)
        radar_id = uuid4()
        source_id = uuid4()
        run_id = uuid4()
        async with factory() as session:
            session.add(
                Radar(
                    id=radar_id,
                    user_id=user.id,
                    name="Policy Radar",
                    goal="Track policies",
                    radar_type=RadarType.POLICY,
                    categories=["policy"],
                    keywords=["grant"],
                    status=ResourceStatus.ACTIVE,
                )
            )
            session.add(
                Source(
                    id=source_id,
                    user_id=user.id,
                    name="Portal",
                    source_type=SourceType.URL,
                    url="https://example.org/notices",
                    normalized_url="https://example.org/notices",
                    status=ResourceStatus.ACTIVE,
                )
            )
            await session.flush()
            session.add(
                CollectionRun(
                    id=run_id,
                    source_id=source_id,
                    trigger_type=CollectionTriggerType.MANUAL,
                    status=CollectionRunStatus.SUCCEEDED,
                )
            )
            await session.commit()

        a1 = await _seed_pending_analysis(
            factory, user_id=user.id, radar_id=radar_id, source_id=source_id, run_id=run_id, index=1
        )
        a2 = await _seed_pending_analysis(
            factory, user_id=user.id, radar_id=radar_id, source_id=source_id, run_id=run_id, index=2
        )
        a3 = await _seed_pending_analysis(
            factory, user_id=user.id, radar_id=radar_id, source_id=source_id, run_id=run_id, index=3
        )

        provider = _CountingAnalysisProvider()
        assert await intelligence.run_analysis(factory, a1, provider, quota_settings) is True  # type: ignore[arg-type]
        assert await intelligence.run_analysis(factory, a2, provider, quota_settings) is True  # type: ignore[arg-type]
        assert await intelligence.run_analysis(factory, a3, provider, quota_settings) is False  # type: ignore[arg-type]
        assert provider.calls == 2

        async with factory() as session:
            row3 = await session.scalar(select(Analysis).where(Analysis.id == a3))
            assert row3 is not None
            assert row3.status == AnalysisStatus.FAILED
            assert row3.error_code == "quota_exceeded"
            usage_for_a3 = await session.scalar(
                select(func.count())
                .select_from(AIUsageRecord)
                .where(AIUsageRecord.analysis_id == a3)
            )
            assert usage_for_a3 == 0

            # Raising quota lets previously quota-blocked a3 retry and succeed cleanly.
            await intelligence.retry_analysis(session, user_id=user.id, analysis_id=a3)

        monkeypatch.setenv("FREE_BETA_DAILY_ANALYSES", "3")
        raised_settings = load_settings()
        assert await intelligence.run_analysis(factory, a3, provider, raised_settings) is True  # type: ignore[arg-type]
        assert provider.calls == 3

        # Concurrent in-flight slot reservation + failed-LLM retry cannot bypass quota.
        user2 = await _seed_user(factory)
        radar2_id = uuid4()
        async with factory() as session:
            session.add(
                Radar(
                    id=radar2_id,
                    user_id=user2.id,
                    name="User2 Radar",
                    goal="Track grants",
                    radar_type=RadarType.POLICY,
                    categories=["grant"],
                    keywords=["grant"],
                    status=ResourceStatus.ACTIVE,
                )
            )
            await session.commit()

        monkeypatch.setenv("FREE_BETA_DAILY_ANALYSES", "1")
        cap1_settings = load_settings()

        in_flight = await _seed_pending_analysis(
            factory,
            user_id=user2.id,
            radar_id=radar2_id,
            source_id=source_id,
            run_id=run_id,
            index=10,
            status=AnalysisStatus.RUNNING,
        )
        contender = await _seed_pending_analysis(
            factory,
            user_id=user2.id,
            radar_id=radar2_id,
            source_id=source_id,
            run_id=run_id,
            index=11,
        )
        contender_provider = _CountingAnalysisProvider()
        assert (
            await intelligence.run_analysis(factory, contender, contender_provider, cap1_settings)  # type: ignore[arg-type]
            is False
        )
        assert contender_provider.calls == 0

        # Mark in-flight failed with non-quota error + usage record, then retry: must stay capped!
        async with factory() as session:
            running_row = await session.scalar(select(Analysis).where(Analysis.id == in_flight))
            assert running_row is not None
            running_row.status = AnalysisStatus.FAILED
            running_row.error_code = "ai_timeout"
            session.add(
                AIUsageRecord(
                    user_id=user2.id,
                    analysis_id=in_flight,
                    task_type="analysis",
                    provider="fake",
                    model="fake",
                    input_tokens=5,
                    output_tokens=0,
                    total_tokens=5,
                    estimated_cost=Decimal("0"),
                    duration_ms=10,
                    succeeded=False,
                    error_code="ai_timeout",
                    created_at=datetime.now(UTC),
                )
            )
            await session.commit()
            await intelligence.retry_analysis(session, user_id=user2.id, analysis_id=in_flight)

        assert (
            await intelligence.run_analysis(factory, in_flight, contender_provider, cap1_settings)  # type: ignore[arg-type]
            is False
        )
        assert contender_provider.calls == 0
    finally:
        engine.dispose()


def test_default_source_profile_allows_pdf_while_explicit_narrowing_blocks_pdf() -> None:
    default_source = SourceCreate.model_validate(
        {"name": "Official Notice", "source_type": "url", "url": "https://example.gov/notice.pdf"}
    )
    default_policy = effective_site_policy(
        default_source.acquisition_profile, "https://example.gov/notice.pdf"
    )
    assert "application/pdf" in default_policy.allowed_content_types

    narrowed = AcquisitionProfileV1.model_validate(
        {"site_policy": {"allowed_content_types": ["text/html"]}}
    )
    narrowed_policy = effective_site_policy(narrowed, "https://example.gov/notice.pdf")
    assert "application/pdf" not in narrowed_policy.allowed_content_types
    assert narrowed_policy.allowed_content_types == frozenset({"text/html"})


@pytest.mark.asyncio
async def test_opportunities_deadline_after_and_before_window_filters_expired_notices(
    test_environment: None,
) -> None:
    engine, factory, _sql = _create_fk_sqlite_factory()
    try:
        user = await _seed_user(factory)
        now = datetime(2026, 11, 24, 12, 0, tzinfo=UTC)
        source_id = uuid4()
        run_id = uuid4()
        artifact_id = uuid4()

        async with factory() as session:
            session.add(
                Source(
                    id=source_id,
                    user_id=user.id,
                    name="Tenders",
                    source_type=SourceType.URL,
                    url="https://example.gov/tenders",
                    normalized_url="https://example.gov/tenders",
                )
            )
            await session.flush()
            session.add(
                CollectionRun(
                    id=run_id,
                    source_id=source_id,
                    trigger_type=CollectionTriggerType.MANUAL,
                    status=CollectionRunStatus.SUCCEEDED,
                )
            )
            await session.flush()
            session.add(
                SourceArtifact(
                    id=artifact_id,
                    source_id=source_id,
                    artifact_key="a" * 64,
                    canonical_url="https://example.gov/tenders/1",
                    first_seen_at=now,
                    last_seen_at=now,
                )
            )
            await session.flush()

            specs = [
                ("Expired Tender", now - timedelta(days=2), "active"),
                ("Due In 3 Days", now + timedelta(days=3), "active"),
                ("Due In 20 Days", now + timedelta(days=20), "active"),
                ("No Deadline", None, "active"),
            ]
            for idx, (title, deadline, status_val) in enumerate(specs, start=1):
                snap_id = uuid4()
                session.add(
                    AcquisitionSnapshot(
                        id=snap_id,
                        artifact_id=artifact_id,
                        collection_run_id=run_id,
                        version=idx,
                        fetched_at=now,
                        title=title,
                        normalized_content="Tender notice",
                        safe_metadata={},
                        structure_summary={},
                        content_hash=f"{idx:064x}",
                        metadata_hash=f"{(idx + 100):064x}",
                        structure_hash=f"{(idx + 200):064x}",
                        extractor_version="v1",
                        quality_score=Decimal("0.9000"),
                        evidence={},
                    )
                )
                await session.flush()
                session.add(
                    OpportunityItem(
                        id=uuid4(),
                        user_id=user.id,
                        source_id=source_id,
                        artifact_id=artifact_id,
                        snapshot_id=snap_id,
                        profile_version="policy-tender-grant-v1",
                        title=title,
                        description="Notice details",
                        deadline=deadline,
                        source_url=f"https://example.gov/tenders/{idx}",
                        status=status_val,
                    )
                )
            await session.commit()

        # Direct service query check
        async with factory() as session:
            rows, total = await opportunity_queries.list_opportunities(
                session,
                user_id=user.id,
                page=1,
                page_size=20,
                radar_id=None,
                status="active",
                recommendation=None,
                min_score=None,
                currency=None,
                deadline_after=now,
                deadline_before=now + timedelta(days=7),
            )
        assert total == 1
        assert [item.title for item, _score in rows] == ["Due In 3 Days"]

        # End-to-end HTTP route query check
        app = create_app(Settings())

        async def _override_session() -> AsyncIterator[Any]:
            async with factory() as session:
                yield session

        app.dependency_overrides[get_session] = _override_session
        app.dependency_overrides[get_current_user] = lambda: user

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            resp = await client.get(
                "/api/v1/opportunities",
                params={
                    "status": "active",
                    "deadline_after": now.isoformat(),
                    "deadline": (now + timedelta(days=7)).isoformat(),
                },
            )
        assert resp.status_code == 200
        body = resp.json()
        assert body["total"] == 1
        assert [item["title"] for item in body["items"]] == ["Due In 3 Days"]
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_apply_radar_preset_acquires_advisory_locks_before_existence_queries() -> None:
    """P2-1: Advisory locks (radars -> sources) precede SELECT existing_radar / sources."""
    from app.services.saas_quotas import _advisory_lock_key

    uid = uuid4()
    events: list[tuple[str, Any]] = []

    class _FakePgDialect:
        name = "postgresql"

    class _FakePgBind:
        dialect = _FakePgDialect()

    class _EmptyScalars:
        def all(self) -> list[Any]:
            return []

    class _RecordingPgSession:
        bind = _FakePgBind()

        def add(self, _obj: Any) -> None:
            return None

        async def execute(self, stmt: Any, params: dict[str, Any] | None = None) -> None:
            sql = str(stmt)
            if "pg_advisory_xact_lock" in sql and params is not None:
                events.append(("lock", params["key"]))

        async def scalar(self, stmt: Any, _params: Any = None) -> Any:
            sql = str(stmt.compile())
            if "FROM radars" in sql:
                events.append(("select_radar", None))
            return None

        async def scalars(self, stmt: Any, _params: Any = None) -> _EmptyScalars:
            sql = str(stmt.compile())
            if "FROM sources" in sql:
                events.append(("select_sources", None))
            return _EmptyScalars()

        async def flush(self) -> None:
            return None

        async def commit(self) -> None:
            return None

    result = await saas_presets.apply_radar_preset(
        _RecordingPgSession(),  # type: ignore[arg-type]
        user_id=uid,
        preset_id="cn-central-provincial-policy",
        language="zh",
        settings=None,
    )
    assert result.sources_created >= 1
    assert events[:4] == [
        ("lock", _advisory_lock_key("radars", uid)),
        ("lock", _advisory_lock_key("sources", uid)),
        ("select_radar", None),
        ("select_sources", None),
    ]


@pytest.mark.asyncio
async def test_preset_apply_upgrades_legacy_url_discovery_while_preserving_customizations() -> None:
    """P2-2: Legacy SINGLE_PAGE + {} URL sources upgrade; user-customized ones stay untouched."""
    engine, factory, _sql = _create_fk_sqlite_factory()
    try:
        user = await _seed_user(factory)
        preset_sources = sources_for_radar_preset("cn-central-provincial-policy")
        assert len(preset_sources) >= 3
        orig0, norm0 = normalize_source_url(preset_sources[0].url)
        orig2, norm2 = normalize_source_url(preset_sources[2].url)

        async with factory() as session:
            # 1) Legacy URL source: SINGLE_PAGE + empty {} acquisition_profile -> MUST upgrade.
            legacy_source = Source(
                id=uuid4(),
                user_id=user.id,
                name="Legacy Gov",
                source_type=SourceType.URL,
                url=orig0,
                normalized_url=norm0,
                poll_interval_minutes=60,
                status=ResourceStatus.ACTIVE,
                config={},
                source_family=SourceFamily.POLICY,
                discovery_mode=DiscoveryMode.SINGLE_PAGE,
                acquisition_profile={},
            )
            session.add(legacy_source)

            # 2) User API-created source with customized non-empty profile -> MUST stay untouched.
            api_custom_source = await resources.create_source(
                session,
                user_id=user.id,
                payload=SourceCreate.model_validate(
                    {
                        "name": "API Custom Source",
                        "source_type": "url",
                        "url": preset_sources[1].url,
                        "discovery_mode": "single_page",
                        "acquisition_profile": {
                            "resource_budget": {"max_depth": 0, "max_pages": 7},
                            "site_policy": {"allowed_content_types": ["text/html"]},
                        },
                    }
                ),
            )

            # 3) User customized discovery_mode (non-SINGLE_PAGE) with empty profile -> untouched.
            mode_custom_source = Source(
                id=uuid4(),
                user_id=user.id,
                name="Custom Mode Gov",
                source_type=SourceType.URL,
                url=orig2,
                normalized_url=norm2,
                poll_interval_minutes=60,
                status=ResourceStatus.ACTIVE,
                config={},
                source_family=SourceFamily.POLICY,
                discovery_mode=DiscoveryMode.SAME_DOMAIN,
                acquisition_profile={},
            )
            session.add(mode_custom_source)
            await session.commit()

        async with factory() as session:
            applied = await saas_presets.apply_radar_preset(
                session,
                user_id=user.id,
                preset_id="cn-central-provincial-policy",
                language="zh",
            )
            assert applied.sources_reused == 3
            assert applied.sources_created == 0

            upgraded = await session.scalar(select(Source).where(Source.id == legacy_source.id))
            kept_api = await session.scalar(select(Source).where(Source.id == api_custom_source.id))
            kept_mode = await session.scalar(
                select(Source).where(Source.id == mode_custom_source.id)
            )
            assert upgraded is not None and kept_api is not None and kept_mode is not None

            # Legacy source upgraded to preset discovery_mode + bounded acquisition_profile.
            assert upgraded.discovery_mode.value == preset_sources[0].discovery_mode
            assert upgraded.discovery_mode != DiscoveryMode.SINGLE_PAGE
            assert upgraded.acquisition_profile["resource_budget"]["max_depth"] == 1
            assert upgraded.acquisition_profile["resource_budget"]["max_pages"] == 25
            assert (
                "application/pdf"
                in upgraded.acquisition_profile["site_policy"]["allowed_content_types"]
            )
            assert upgraded.config == {
                "opportunity_profile": "policy-tender-grant-v1",
                "policy_profile_enabled": True,
            }

            # User API-customized profile and discovery_mode preserved.
            assert kept_api.discovery_mode == DiscoveryMode.SINGLE_PAGE
            assert kept_api.acquisition_profile["resource_budget"]["max_pages"] == 7
            assert kept_api.acquisition_profile["site_policy"]["allowed_content_types"] == [
                "text/html"
            ]

            # User custom discovery_mode preserved (not clobbered).
            assert kept_mode.discovery_mode == DiscoveryMode.SAME_DOMAIN
            assert kept_mode.acquisition_profile == {}
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_preset_apply_preserves_explicit_opt_out_and_freelance_profile_choices() -> None:
    """P2-3: Reused sources with explicit opt-out or freelance-v1 stay untouched & freelance-v1."""
    engine, factory, _sql = _create_fk_sqlite_factory()
    try:
        user = await _seed_user(factory)
        preset_sources = sources_for_radar_preset("cn-central-provincial-policy")
        assert len(preset_sources) >= 3
        specs = [
            (preset_sources[0], {"policy_profile_enabled": False}),
            (preset_sources[1], {"profile_version": "freelance-v1"}),
            (preset_sources[2], {"opportunity_profile": "freelance-v1"}),
        ]
        seeded_ids: list[UUID] = []
        async with factory() as session:
            for idx, (preset_src, cfg) in enumerate(specs):
                orig_url, norm_url = normalize_source_url(preset_src.url)
                src = Source(
                    id=uuid4(),
                    user_id=user.id,
                    name=f"Opt-Out Source {idx}",
                    source_type=SourceType.URL,
                    url=orig_url,
                    normalized_url=norm_url,
                    poll_interval_minutes=60,
                    status=ResourceStatus.ACTIVE,
                    config=dict(cfg),
                    source_family=SourceFamily.POLICY,
                    discovery_mode=DiscoveryMode.SINGLE_PAGE,
                    acquisition_profile={},
                )
                session.add(src)
                seeded_ids.append(src.id)
            await session.commit()

        async with factory() as session:
            applied = await saas_presets.apply_radar_preset(
                session,
                user_id=user.id,
                preset_id="cn-central-provincial-policy",
                language="zh",
            )
            assert applied.sources_reused == 3
            assert applied.sources_created == 0
            radar = await session.scalar(select(Radar).where(Radar.id == applied.radar_id))
            assert radar is not None

            for src_id, (_preset_src, expected_cfg) in zip(seeded_ids, specs, strict=True):
                row = await session.scalar(select(Source).where(Source.id == src_id))
                assert row is not None
                # Config, discovery_mode, and acquisition_profile MUST NOT be overwritten.
                assert row.config == expected_cfg
                assert row.discovery_mode == DiscoveryMode.SINGLE_PAGE
                assert row.acquisition_profile == {}

                # Verify real opportunity_evaluation profile selector stays on freelance-v1.
                item = OpportunityItem(
                    id=uuid4(),
                    user_id=user.id,
                    source_id=row.id,
                    artifact_id=uuid4(),
                    snapshot_id=uuid4(),
                    profile_version="freelance-v1",
                    title="Freelance Contract",
                    description="Web consulting gig",
                    source_url=row.url,
                    status="active",
                )
                selected_profile, _policy_cfg = opportunity_evaluation.select_evaluation_profile(
                    item, radar, row
                )
                assert selected_profile == "freelance-v1"
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_opportunities_prioritize_scored_expose_counts_and_run_analysis_metrics(
    test_environment: None,
) -> None:
    """Scored-first opportunity ordering, score_state filter, counts, and run analysis metrics."""
    from app.services.collection_run_metrics import collection_run_analysis_counts

    engine, factory, _sql = _create_fk_sqlite_factory()
    try:
        user = await _seed_user(factory)
        now = datetime(2026, 11, 27, 4, 0, tzinfo=UTC)
        radar_id = uuid4()
        source_id = uuid4()
        run_id = uuid4()
        artifact_id = uuid4()

        async with factory() as session:
            session.add(
                Radar(
                    id=radar_id,
                    user_id=user.id,
                    name="US Federal Policy Radar",
                    goal="Track federal grants and policy notices",
                    radar_type=RadarType.POLICY,
                    categories=["policy"],
                    keywords=["grant"],
                    status=ResourceStatus.ACTIVE,
                )
            )
            session.add(
                Source(
                    id=source_id,
                    user_id=user.id,
                    name="Federal Register RSS",
                    source_type=SourceType.RSS,
                    url="https://www.federalregister.gov/api/v1/documents.rss",
                    normalized_url="https://www.federalregister.gov/api/v1/documents.rss",
                    poll_interval_minutes=60,
                    status=ResourceStatus.ACTIVE,
                    config={},
                    source_family=SourceFamily.POLICY,
                    discovery_mode=DiscoveryMode.SINGLE_PAGE,
                    acquisition_profile={},
                )
            )
            await session.flush()
            session.add(RadarSource(radar_id=radar_id, source_id=source_id))
            session.add(
                CollectionRun(
                    id=run_id,
                    source_id=source_id,
                    trigger_type=CollectionTriggerType.MANUAL,
                    status=CollectionRunStatus.PARTIAL,
                    started_at=now,
                    finished_at=now + timedelta(seconds=2),
                    fetched_count=200,
                    created_count=154,
                    duplicate_count=0,
                    failed_count=46,
                )
            )
            await session.flush()
            session.add(
                SourceArtifact(
                    id=artifact_id,
                    source_id=source_id,
                    artifact_key="f" * 64,
                    canonical_url="https://www.federalregister.gov/d/1",
                    first_seen_at=now,
                    last_seen_at=now,
                )
            )
            await session.flush()

            # Older scored items (mid score 72, high score 88) + newer unscored item.
            opp_specs = [
                ("Mid Scored Grant", now - timedelta(minutes=3), Decimal("72.00"), "review"),
                ("High Scored Grant", now - timedelta(minutes=2), Decimal("88.50"), "act_now"),
                ("Newest Pending Notice", now - timedelta(minutes=1), None, None),
            ]
            for idx, (title, created_at, score_val, rec) in enumerate(opp_specs, start=1):
                snap_id = uuid4()
                opp_id = uuid4()
                raw_id = uuid4()
                doc_id = uuid4()
                session.add(
                    AcquisitionSnapshot(
                        id=snap_id,
                        artifact_id=artifact_id,
                        collection_run_id=run_id,
                        version=idx,
                        fetched_at=created_at,
                        title=title,
                        normalized_content=title,
                        safe_metadata={},
                        structure_summary={},
                        content_hash=f"{idx:064x}",
                        metadata_hash=f"{(idx + 50):064x}",
                        structure_hash=f"{(idx + 100):064x}",
                        extractor_version="v1",
                        quality_score=Decimal("0.9000"),
                        evidence={},
                    )
                )
                await session.flush()
                session.add(
                    OpportunityItem(
                        id=opp_id,
                        user_id=user.id,
                        source_id=source_id,
                        artifact_id=artifact_id,
                        snapshot_id=snap_id,
                        profile_version="policy-tender-grant-v1",
                        title=title,
                        description=f"Details for {title}",
                        source_url=f"https://www.federalregister.gov/d/{idx}",
                        status="active",
                        created_at=created_at,
                        updated_at=created_at,
                    )
                )
                session.add(
                    RawItem(
                        id=raw_id,
                        source_id=source_id,
                        collection_run_id=run_id,
                        snapshot_id=snap_id,
                        external_id=f"fr-{idx}",
                        canonical_url=f"https://www.federalregister.gov/d/{idx}",
                        title=title,
                        fetched_at=created_at,
                        content_type="application/rss+xml",
                        raw_text=title,
                        content_hash=f"{(idx + 200):064x}",
                        item_metadata={},
                        status=RawItemStatus.CLEANED,
                    )
                )
                await session.flush()
                if score_val is not None and rec is not None:
                    session.add(
                        OpportunityScore(
                            id=uuid4(),
                            opportunity_id=opp_id,
                            radar_id=radar_id,
                            score_version="policy-tender-grant-score-v1",
                            evaluation_version=1,
                            hard_filter_passed=True,
                            disqualifiers=[],
                            fit=80,
                            expected_value=80,
                            completion_probability=80,
                            effort_efficiency=80,
                            time_to_delivery=80,
                            competition=30,
                            ambiguity=20,
                            risk=20,
                            overall_score=score_val,
                            recommendation=rec,
                            reason="Deterministic local opportunity evaluation.",
                            scored_at=now,
                        )
                    )
                    session.add(
                        Document(
                            id=doc_id,
                            raw_item_id=raw_id,
                            canonical_url=f"https://www.federalregister.gov/d/{idx}",
                            title=title,
                            content=title,
                            word_count=3,
                            content_hash=f"{(idx + 300):064x}",
                            status=DocumentStatus.READY,
                        )
                    )
                    await session.flush()
                    session.add(
                        Analysis(
                            id=uuid4(),
                            document_id=doc_id,
                            radar_id=radar_id,
                            pipeline_version="v1",
                            prompt_version="v1",
                            status=AnalysisStatus.COMPLETED,
                            provider="fake",
                            model="flowtracer-fake-v1",
                        )
                    )
            await session.commit()

        async with factory() as session:
            counts = await collection_run_analysis_counts(session, [run_id])
            assert counts[run_id] == (2, 2)

        app = create_app(Settings())

        async def _override_session() -> AsyncIterator[Any]:
            async with factory() as session:
                yield session

        app.dependency_overrides[get_session] = _override_session
        app.dependency_overrides[get_current_user] = lambda: user

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            all_resp = await client.get("/api/v1/opportunities", params={"radar_id": str(radar_id)})
            scored_resp = await client.get(
                "/api/v1/opportunities",
                params={"radar_id": str(radar_id), "score_state": "scored"},
            )
            pending_resp = await client.get(
                "/api/v1/opportunities",
                params={"radar_id": str(radar_id), "score_state": "unscored"},
            )
            run_resp = await client.get(f"/api/v1/collection-runs/{run_id}")
            source_runs_resp = await client.get(f"/api/v1/sources/{source_id}/runs")

        assert all_resp.status_code == 200
        all_body = all_resp.json()
        assert [item["title"] for item in all_body["items"]] == [
            "High Scored Grant",
            "Mid Scored Grant",
            "Newest Pending Notice",
        ]
        assert all_body["scored_count"] == 2
        assert all_body["unscored_count"] == 1
        assert all_body["scoring_provider"] == "fake"

        assert scored_resp.status_code == 200
        scored_body = scored_resp.json()
        assert scored_body["total"] == 2
        assert scored_body["scored_count"] == 2
        assert scored_body["unscored_count"] == 1
        assert [item["title"] for item in scored_body["items"]] == [
            "High Scored Grant",
            "Mid Scored Grant",
        ]

        assert pending_resp.status_code == 200
        pending_body = pending_resp.json()
        assert pending_body["total"] == 1
        assert pending_body["scored_count"] == 2
        assert pending_body["unscored_count"] == 1
        assert [item["title"] for item in pending_body["items"]] == ["Newest Pending Notice"]

        assert run_resp.status_code == 200
        assert run_resp.json()["analyzed_count"] == 2
        assert run_resp.json()["scored_opportunity_count"] == 2
        assert source_runs_resp.status_code == 200
        assert source_runs_resp.json()["items"][0]["analyzed_count"] == 2
        assert source_runs_resp.json()["items"][0]["scored_opportunity_count"] == 2
    finally:
        engine.dispose()
