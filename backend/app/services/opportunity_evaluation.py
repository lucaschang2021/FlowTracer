"""ACQ-1G opportunity evaluation: claim -> profile hard filter -> provider -> score + payload."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import CursorResult, func, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.core.logging import get_logger
from app.domains import opportunity_policy as op
from app.domains import policy_tender_grant_policy as ptg
from app.domains.provider_ports import (
    OpportunityEvaluationProvider,
    OpportunityEvaluationRequest,
    ProviderError,
    ProviderResponse,
)
from app.models import entities as ent
from app.models.notification import Notification, NotificationStatus
from app.models.opportunity import OpportunityActionPayload, OpportunityItem, OpportunityScore
from app.services.intelligence import calculate_cost
from app.services.notifications import notification_priority
from app.services.opportunity_payload import build_action_payload, payload_digest

EVAL_BUDGET_SECONDS, MAX_EVAL_CALLS, MAX_REASON_CHARS = 120.0, 3, 1000
_EVALUABLE_RADAR_TYPES = (ent.RadarType.OPPORTUNITY, ent.RadarType.POLICY, ent.RadarType.ACADEMIC)
_POLICY_FAMILIES = frozenset({ent.SourceFamily.POLICY, ent.SourceFamily.ACADEMIC})


@dataclass(frozen=True, slots=True)
class _Target:
    opportunity_id: UUID
    radar_id: UUID
    user_id: UUID
    radar_threshold: int
    evaluation_version: int
    request: OpportunityEvaluationRequest
    facts: op.OpportunityFacts
    profile_version: str = op.PROFILE_VERSION
    policy_facts: ptg.PolicyTenderGrantFacts | None = None
    policy_profile: ptg.PolicyTenderGrantProfile = ptg.DEFAULT_POLICY_PROFILE


@dataclass(frozen=True, slots=True)
class _CallResult:
    evaluation: op.EvaluationOutput | None
    response: ProviderResponse | None
    error: ProviderError | None


def facts_for_item(item: OpportunityItem) -> op.OpportunityFacts:
    """Rebuild the bounded fact set from persisted item columns (no guessing)."""
    meta = item.client_metadata or {}
    m, maint = meta.get("required_meetings"), meta.get("maintenance_required")
    req_m = m if isinstance(m, int) and not isinstance(m, bool) else None
    skills = tuple(str(s) for s in (item.skills or ()))
    i = item
    return op.OpportunityFacts(
        i.title,
        i.description,
        i.source_url,
        i.platform,
        i.budget_min,
        i.budget_max,
        i.currency,
        skills,
        i.deadline,
        i.published_at,
        i.estimated_effort_hours,
        i.delivery_type,
        req_m,
        maint if isinstance(maint, bool) else None,
    )


def select_evaluation_profile(
    item: OpportunityItem,
    radar: ent.Radar,
    source: ent.Source,
    *,
    policy_profile_enabled: bool = False,
) -> tuple[str, ptg.PolicyTenderGrantProfile]:
    """Select active domain profile (freelance-v1 default; policy-tender-grant-v1 opt-in)."""
    cfg = source.config if isinstance(source.config, dict) else {}
    fam = getattr(source.source_family, "value", str(source.source_family))
    opt_out = cfg.get("policy_profile_enabled") is False
    force_pol = cfg.get("policy_profile_enabled") is True or (
        not opt_out and source.source_family in _POLICY_FAMILIES
    )
    profile = ptg.resolve_opportunity_profile(
        item_profile_version=item.profile_version,
        source_family="policy" if force_pol else fam,
        source_config=cfg,
        radar_type=getattr(radar.radar_type, "value", str(radar.radar_type)),
        radar_categories=tuple(str(c) for c in (radar.categories or ())),
        policy_profile_enabled=policy_profile_enabled or force_pol,
    )
    if profile == ptg.POLICY_PROFILE_VERSION:
        return profile, ptg.policy_profile_from_config(cfg)
    return profile, ptg.DEFAULT_POLICY_PROFILE


def _request_for(
    item: OpportunityItem, radar: ent.Radar, facts: op.OpportunityFacts
) -> OpportunityEvaluationRequest:
    i = item
    kws = tuple(str(k) for k in (radar.keywords or ()))
    return OpportunityEvaluationRequest(
        i.title,
        i.description,
        i.platform,
        i.budget_min,
        i.budget_max,
        i.currency,
        facts.skills,
        i.deadline,
        i.published_at,
        i.estimated_effort_hours,
        i.delivery_type,
        radar.name,
        radar.goal,
        kws,
    )


async def _claim_target(
    factory: async_sessionmaker[AsyncSession],
    opportunity_id: UUID,
    radar_id: UUID,
    *,
    policy_profile_enabled: bool = False,
) -> _Target | None:
    async with factory() as session:
        updated_sq = (
            select(OpportunityItem.updated_at)
            .where(OpportunityItem.id == opportunity_id)
            .scalar_subquery()
        )
        scored_since = await session.scalar(
            select(func.count()).where(
                OpportunityScore.opportunity_id == opportunity_id,
                OpportunityScore.radar_id == radar_id,
                OpportunityScore.scored_at >= updated_sq,
            )
        )
        if scored_since:
            return None
        max_ver = await session.scalar(
            select(func.coalesce(func.max(OpportunityScore.evaluation_version), 0)).where(
                OpportunityScore.opportunity_id == opportunity_id,
                OpportunityScore.radar_id == radar_id,
            )
        )
        row = (
            await session.execute(
                select(OpportunityItem, ent.Radar, ent.Source)
                .join(ent.Source, ent.Source.id == OpportunityItem.source_id)
                .join(ent.RadarSource, ent.RadarSource.source_id == OpportunityItem.source_id)
                .join(ent.Radar, ent.Radar.id == ent.RadarSource.radar_id)
                .where(
                    OpportunityItem.id == opportunity_id,
                    OpportunityItem.status == "active",
                    ent.Radar.id == radar_id,
                    ent.Radar.user_id == OpportunityItem.user_id,
                    ent.Radar.radar_type.in_(_EVALUABLE_RADAR_TYPES),
                    ent.Radar.status == ent.ResourceStatus.ACTIVE,
                    ent.Radar.deleted_at.is_(None),
                )
            )
        ).one_or_none()
        if row is None:
            return None
        item, radar, source = row
        facts = facts_for_item(item)
        p_ver, p_prof = select_evaluation_profile(
            item, radar, source, policy_profile_enabled=policy_profile_enabled
        )
        is_pol = p_ver == ptg.POLICY_PROFILE_VERSION
        p_facts = ptg.policy_facts_from_opportunity(facts, item.client_metadata) if is_pol else None
        return _Target(
            item.id,
            radar.id,
            item.user_id,
            radar.notification_threshold,
            int(max_ver or 0) + 1,
            _request_for(item, radar, facts),
            facts,
            p_ver,
            p_facts,
            p_prof,
        )


async def evaluate_opportunity(
    factory: async_sessionmaker[AsyncSession],
    *,
    opportunity_id: UUID,
    radar_id: UUID,
    provider: OpportunityEvaluationProvider,
    settings: Settings,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    now: datetime | None = None,
    policy_profile_enabled: bool = False,
) -> str:
    """Evaluate one pair; returns scored | dismissed | skipped | failed."""
    reference = now or datetime.now(UTC)
    target = await _claim_target(
        factory, opportunity_id, radar_id, policy_profile_enabled=policy_profile_enabled
    )
    if target is None:
        return "skipped"
    if target.profile_version == ptg.POLICY_PROFILE_VERSION and target.policy_facts is not None:
        outcome = ptg.policy_hard_filter(
            target.policy_facts, now=reference, profile=target.policy_profile
        )
    else:
        outcome = op.hard_filter(target.facts)
    if not outcome.passed:
        await _write_hard_filter_failure(factory, target, outcome, reference)
        return "dismissed"
    evaluation = await _run_provider(factory, target, provider, settings, sleep)
    if evaluation is None:
        return "failed"
    written = await _write_score_bundle(factory, target, evaluation, reference)
    return "scored" if written else "skipped"


async def _run_provider(
    factory: async_sessionmaker[AsyncSession],
    target: _Target,
    provider: OpportunityEvaluationProvider,
    settings: Settings,
    sleep: Callable[[float], Awaitable[None]],
) -> op.EvaluationOutput | None:
    started, calls, repair_used, repair_error = time.monotonic(), 0, False, None
    last_error = ProviderError("internal_opportunity_error", "Evaluation failed", retryable=False)
    while calls < MAX_EVAL_CALLS:
        remaining = EVAL_BUDGET_SECONDS - (time.monotonic() - started)
        if remaining <= 0:
            last_error = ProviderError("ai_timeout", "AI request timed out", retryable=False)
            break
        calls += 1
        call_started = time.monotonic()
        result = await _call_provider(target.request, provider, repair_error, remaining)
        dur_ms = round((time.monotonic() - call_started) * 1000)
        err_code = None if result.error is None else result.error.code
        await _record_usage(factory, target, provider, settings, result.response, dur_ms, err_code)
        if result.error is None:
            return result.evaluation
        last_error = result.error
        if result.error.code == "ai_invalid_output" and not repair_used and calls < MAX_EVAL_CALLS:
            repair_used = True
            repair_error = "response did not match the required strict JSON schema"
            continue
        if result.error.retryable and calls < MAX_EVAL_CALLS:
            delay = 2.0 if calls == 1 else 4.0
            if time.monotonic() - started + delay < EVAL_BUDGET_SECONDS:
                await sleep(delay)
                continue
        break
    get_logger().warning(
        "opportunity_evaluation_failed",
        message=last_error.safe_message,
        opportunity_id=str(target.opportunity_id),
        radar_id=str(target.radar_id),
        provider=provider.name,
        model=provider.model,
        attempt=calls,
        error_code=last_error.code,
    )
    return None


async def _call_provider(
    request: OpportunityEvaluationRequest,
    provider: OpportunityEvaluationProvider,
    repair_error: str | None,
    remaining_seconds: float,
) -> _CallResult:
    response: ProviderResponse | None = None
    try:
        response = await asyncio.wait_for(
            provider.evaluate(request, repair_error=repair_error), timeout=remaining_seconds
        )
        parsed = json.loads(response.content, parse_constant=_reject_constant)
        return _CallResult(op.parse_evaluation(parsed), response, None)
    except TimeoutError:
        return _CallResult(None, None, ProviderError("ai_timeout", "Timed out", retryable=True))
    except ProviderError as exc:
        return _CallResult(None, None, exc)
    except (op.EvaluationOutputError, ValueError, TypeError):
        err = ProviderError("ai_invalid_output", "AI returned invalid output", retryable=False)
        return _CallResult(None, response, err)
    except Exception:
        return _CallResult(
            None,
            None,
            ProviderError("internal_opportunity_error", "Evaluation failed", retryable=False),
        )


def _reject_constant(value: str) -> None:
    raise ValueError(f"invalid JSON constant: {value}")


async def _record_usage(
    factory: async_sessionmaker[AsyncSession],
    target: _Target,
    provider: OpportunityEvaluationProvider,
    settings: Settings,
    response: ProviderResponse | None,
    duration_ms: int,
    error_code: str | None,
) -> None:
    u = response.usage if response else None
    in_t, out_t, tot_t = (u.input_tokens, u.output_tokens, u.total_tokens) if u else (0, 0, 0)
    async with factory() as session:
        session.add(
            ent.AIUsageRecord(
                user_id=target.user_id,
                analysis_id=None,
                task_type="opportunity_evaluation",
                provider=provider.name,
                model=provider.model,
                input_tokens=in_t,
                output_tokens=out_t,
                total_tokens=tot_t,
                estimated_cost=calculate_cost(in_t, out_t, settings),
                duration_ms=max(0, duration_ms),
                succeeded=error_code is None,
                error_code=error_code,
            )
        )
        await session.commit()


def _score_projection(
    target: _Target, evaluation: op.EvaluationOutput, now: datetime
) -> tuple[str, Decimal, str, str, dict[str, Any]]:
    dims = evaluation.dimensions
    is_policy = (
        target.profile_version == ptg.POLICY_PROFILE_VERSION and target.policy_facts is not None
    )
    overall = ptg.policy_overall_from_evaluation(dims) if is_policy else op.overall_score(dims)
    rec = op.recommendation_for(overall)
    if is_policy and target.policy_facts is not None:
        payload = ptg.build_policy_action_payload(
            facts=target.policy_facts,
            evaluation=evaluation,
            overall=overall,
            recommendation=rec,
            opportunity_id=target.opportunity_id,
            radar_id=target.radar_id,
            now=now,
        )
        return ptg.POLICY_SCORE_VERSION, overall, rec, ptg.POLICY_PAYLOAD_VERSION, payload
    payload = build_action_payload(
        facts=target.facts,
        evaluation=evaluation,
        overall=overall,
        recommendation=rec,
        opportunity_id=target.opportunity_id,
        radar_id=target.radar_id,
        now=now,
    )
    return op.SCORE_VERSION, overall, rec, op.PAYLOAD_VERSION, payload


async def _write_hard_filter_failure(
    factory: async_sessionmaker[AsyncSession],
    target: _Target,
    outcome: op.HardFilterOutcome,
    now: datetime,
) -> bool:
    is_policy = target.profile_version == ptg.POLICY_PROFILE_VERSION
    score_ver = ptg.POLICY_SCORE_VERSION if is_policy else op.SCORE_VERSION
    reason = f"Hard filter not passed: {', '.join(outcome.disqualifiers)}"[:MAX_REASON_CHARS]
    async with factory() as session:
        statement = (
            pg_insert(OpportunityScore)
            .values(
                id=uuid4(),
                opportunity_id=target.opportunity_id,
                radar_id=target.radar_id,
                score_version=score_ver,
                evaluation_version=target.evaluation_version,
                hard_filter_passed=False,
                disqualifiers=list(outcome.disqualifiers),
                recommendation="dismiss",
                reason=reason,
                scored_at=now,
            )
            .on_conflict_do_nothing(constraint="uq_opportunity_scores_versioned")
        )
        result = await session.execute(statement)
        await session.commit()
        return isinstance(result, CursorResult) and result.rowcount > 0


async def _write_score_bundle(
    factory: async_sessionmaker[AsyncSession],
    target: _Target,
    evaluation: op.EvaluationOutput,
    now: datetime,
) -> bool:
    dims = evaluation.dimensions
    score_ver, overall, rec, payload_ver, payload = _score_projection(target, evaluation, now)
    _canonical, digest = payload_digest(payload)
    async with factory() as session:
        score_id = uuid4()
        statement = (
            pg_insert(OpportunityScore)
            .values(
                id=score_id,
                opportunity_id=target.opportunity_id,
                radar_id=target.radar_id,
                score_version=score_ver,
                evaluation_version=target.evaluation_version,
                hard_filter_passed=True,
                disqualifiers=[],
                **asdict(dims),
                overall_score=overall,
                recommendation=rec,
                reason=evaluation.reason,
                scored_at=now,
            )
            .on_conflict_do_nothing(constraint="uq_opportunity_scores_versioned")
        )
        result = await session.execute(statement)
        if not (isinstance(result, CursorResult) and result.rowcount > 0):
            await session.rollback()
            return False
        await session.execute(
            pg_insert(OpportunityActionPayload)
            .values(
                id=uuid4(),
                opportunity_score_id=score_id,
                payload_version=payload_ver,
                payload=payload,
                payload_hash=digest,
                generated_at=now,
            )
            .on_conflict_do_nothing()
        )
        await _maybe_notify(session, target, evaluation, dims, overall, score_id, now)
        await session.commit()
        return True


async def _maybe_notify(
    session: AsyncSession,
    target: _Target,
    evaluation: op.EvaluationOutput,
    dimensions: op.Dimensions,
    overall: Decimal,
    score_id: UUID,
    now: datetime,
) -> bool:
    item = await session.get(OpportunityItem, target.opportunity_id)
    radar = await session.get(ent.Radar, target.radar_id)
    if item is None or radar is None:
        return False
    radar_active = radar.status == ent.ResourceStatus.ACTIVE and radar.deleted_at is None
    eligible = op.notification_qualified(
        hard_filter_passed=True,
        overall=overall,
        risk=dimensions.risk,
        ambiguity=dimensions.ambiguity,
        opportunity_status=item.status,
        deadline=item.deadline,
        radar_threshold=radar.notification_threshold,
        now=now,
        radar_active=radar_active,
    )
    if not eligible:
        return False
    reason_text = evaluation.reason[:MAX_REASON_CHARS]
    statement = (
        pg_insert(Notification)
        .values(
            id=uuid4(),
            user_id=target.user_id,
            analysis_id=None,
            opportunity_score_id=score_id,
            title=item.title[:240],
            content=reason_text,
            priority=notification_priority(overall),
            reason=reason_text,
            url=item.source_url,
            status=NotificationStatus.UNREAD,
        )
        .on_conflict_do_nothing(
            index_elements=["user_id", "opportunity_score_id"],
            index_where=text("opportunity_score_id IS NOT NULL"),
        )
    )
    result = await session.execute(statement)
    return isinstance(result, CursorResult) and result.rowcount > 0


async def _pending_pairs(
    factory: async_sessionmaker[AsyncSession],
    *,
    batch_size: int,
    source_id: UUID | None = None,
) -> list[tuple[UUID, UUID]]:
    """Pairs whose latest observation is newer than their latest score."""
    latest = (
        select(func.max(OpportunityScore.scored_at))
        .where(
            OpportunityScore.opportunity_id == OpportunityItem.id,
            OpportunityScore.radar_id == ent.Radar.id,
        )
        .scalar_subquery()
    )
    stmt = (
        select(OpportunityItem.id, ent.Radar.id)
        .join(ent.RadarSource, ent.RadarSource.source_id == OpportunityItem.source_id)
        .join(ent.Radar, ent.Radar.id == ent.RadarSource.radar_id)
        .where(
            OpportunityItem.status == "active",
            ent.Radar.user_id == OpportunityItem.user_id,
            ent.Radar.radar_type.in_(_EVALUABLE_RADAR_TYPES),
            ent.Radar.status == ent.ResourceStatus.ACTIVE,
            ent.Radar.deleted_at.is_(None),
            or_(latest.is_(None), latest < OpportunityItem.updated_at),
            *([OpportunityItem.source_id == source_id] if source_id is not None else ()),
        )
        .order_by(OpportunityItem.created_at.asc(), OpportunityItem.id.asc())
        .limit(batch_size)
    )
    async with factory() as session:
        rows = (await session.execute(stmt)).all()
    return [(row[0], row[1]) for row in rows]


async def expire_due_opportunities(
    factory: async_sessionmaker[AsyncSession], *, now: datetime | None = None
) -> int:
    """Flip active items past their deadline to ``expired`` (docs/24 §2 lifecycle)."""
    ref = now or datetime.now(UTC)
    stmt = (
        update(OpportunityItem)
        .where(
            OpportunityItem.status == "active",
            OpportunityItem.deadline.is_not(None),
            OpportunityItem.deadline < ref,
        )
        .values(status="expired", updated_at=ref)
    )
    async with factory() as session:
        result = await session.execute(stmt)
        await session.commit()
        return int(getattr(result, "rowcount", 0) or 0)


async def dispatch_pending_opportunities(
    factory: async_sessionmaker[AsyncSession],
    provider: OpportunityEvaluationProvider,
    settings: Settings,
    *,
    batch_size: int = 10,
    source_id: UUID | None = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    now: datetime | None = None,
    policy_profile_enabled: bool = False,
) -> int:
    ref = now or datetime.now(UTC)
    await expire_due_opportunities(factory, now=ref)
    pairs = await _pending_pairs(factory, batch_size=batch_size, source_id=source_id)
    if source_id is not None and len(pairs) < batch_size:
        extra = await _pending_pairs(factory, batch_size=batch_size)
        pairs = list(dict.fromkeys([*pairs, *extra]))[:batch_size]
    completed = 0
    for oid, rid in pairs:
        out = await evaluate_opportunity(
            factory,
            opportunity_id=oid,
            radar_id=rid,
            provider=provider,
            settings=settings,
            sleep=sleep,
            now=ref,
            policy_profile_enabled=policy_profile_enabled,
        )
        completed += int(out in {"scored", "dismissed"})
    return completed
