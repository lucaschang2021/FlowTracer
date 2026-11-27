"""Per-run actual signal analysis and opportunity scoring counts."""

from __future__ import annotations

from collections.abc import Sequence
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.entities import Analysis, AnalysisStatus, Document
from app.models.evidence import AcquisitionSnapshot
from app.models.opportunity import OpportunityItem, OpportunityScore
from app.models.raw_item import RawItem


async def collection_run_analysis_counts(
    session: AsyncSession, run_ids: Sequence[UUID]
) -> dict[UUID, tuple[int, int]]:
    """Return ``{run_id: (analyzed_raw_items, scored_opportunities)}`` for the given runs."""
    unique_ids = list(dict.fromkeys(run_ids))
    if not unique_ids:
        return {}
    analyzed_rows = (
        await session.execute(
            select(RawItem.collection_run_id, func.count(func.distinct(RawItem.id)))
            .join(Document, Document.raw_item_id == RawItem.id)
            .join(Analysis, Analysis.document_id == Document.id)
            .where(
                RawItem.collection_run_id.in_(unique_ids),
                Analysis.status == AnalysisStatus.COMPLETED,
            )
            .group_by(RawItem.collection_run_id)
        )
    ).all()
    scored_rows = (
        await session.execute(
            select(
                AcquisitionSnapshot.collection_run_id,
                func.count(func.distinct(OpportunityItem.id)),
            )
            .join(OpportunityItem, OpportunityItem.snapshot_id == AcquisitionSnapshot.id)
            .join(OpportunityScore, OpportunityScore.opportunity_id == OpportunityItem.id)
            .where(AcquisitionSnapshot.collection_run_id.in_(unique_ids))
            .group_by(AcquisitionSnapshot.collection_run_id)
        )
    ).all()
    analyzed = {run_id: int(count or 0) for run_id, count in analyzed_rows}
    scored = {run_id: int(count or 0) for run_id, count in scored_rows}
    return {run_id: (analyzed.get(run_id, 0), scored.get(run_id, 0)) for run_id in unique_ids}
