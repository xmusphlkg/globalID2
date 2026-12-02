"""Small source-quality projections for scheduler health snapshots."""

from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy import func, select

from src.domain.collection import RunStage


async def latest_source_audit_statuses(db, task_uuids: Sequence[str]) -> dict[str, str]:
    """Read only audit statuses from each task's current execution attempt.

    Attempt selection includes all stages: a newer collection-only attempt
    must never inherit the previous attempt's organize audit. The projection
    stays small even when audits contain thousands of report details.
    """

    if not task_uuids:
        return {}
    latest_attempts = (
        select(RunStage.task_uuid, func.max(RunStage.attempt).label("attempt"))
        .where(RunStage.task_uuid.in_(task_uuids))
        .group_by(RunStage.task_uuid)
        .subquery()
    )
    statement = (
        select(
            RunStage.task_uuid,
            RunStage.stage,
            RunStage.status,
            RunStage.metrics["source_audit"]["status"].as_string(),
            RunStage.metrics["partial"].as_boolean(),
        )
        .join(
            latest_attempts,
            (RunStage.task_uuid == latest_attempts.c.task_uuid)
            & (RunStage.attempt == latest_attempts.c.attempt),
        )
        # The organizer owns source coverage, while the store stage owns
        # per-report commit failures.  Read both from the same attempt so a
        # completed task cannot hide a partial store behind a validated audit.
        .where(RunStage.stage.in_(("organize", "store")))
    )
    rows = (await db.execute(statement)).all()
    statuses: dict[str, str] = {}
    for task_uuid, stage, stage_status, audit_status, partial in rows:
        if stage != "organize" or stage_status != "completed":
            continue
        if isinstance(audit_status, str):
            statuses[task_uuid] = audit_status

    # A completed store with any report failures is a valid partial run.  It
    # must take precedence over the organize audit's "validated" status.
    for task_uuid, stage, stage_status, _audit_status, partial in rows:
        if stage != "store" or stage_status != "completed":
            continue
        # Store failures are independently actionable.  Keep them visible
        # even for legacy attempts whose organize stage predates the
        # ``source_audit`` metric.
        if partial is True or (isinstance(partial, int) and partial == 1):
            statuses[task_uuid] = "partial"
    return statuses
