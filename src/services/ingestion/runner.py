"""Shared collect → organize → store runner; source policies stay outside it."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone

from src.core.database import get_db
from src.core.task_manager import task_manager
from src.domain import CrawlRun
from src.services.ingestion.artifacts import ArtifactWriter
from src.services.ingestion.stages import StageRun
from src.services.ingestion.strategies import UpdaterCommitStrategy
from src.services.exceptions import TaskCancelledError

ORGANIZE_CANCEL_POLL_SECONDS = 2.0


async def _organize_with_cancellation(operation, cancelled):
    """Observe Dashboard cancellation without holding a DB session while parsing."""
    task = asyncio.create_task(operation)
    try:
        while not task.done():
            done, _ = await asyncio.wait({task}, timeout=ORGANIZE_CANCEL_POLL_SECONDS)
            if not done:
                await cancelled()
        return task.result()
    finally:
        if not task.done():
            task.cancel()
            cleanup = asyncio.gather(task, return_exceptions=True)
            # Process organizers own their children and temporary files. Even
            # repeated shutdown cancellation must drain that cleanup before the
            # runner records failure or permits another stage to start.
            while not cleanup.done():
                try:
                    await asyncio.shield(cleanup)
                except asyncio.CancelledError:
                    continue
            cleanup.result()


async def run_surveillance(service, *, task, updater, connector, source, force, process, strategy=None, strategy_options=None, connector_options=None):
    from src.services.crawl_service import CrawlResult

    stages = await StageRun.start(task.task_uuid, "surveillance")
    writer = ArtifactWriter(task.task_uuid, stages.attempt, updater.country_code.lower())
    async with get_db() as db:
        run = CrawlRun(country_code=updater.country_code, source=source, status="running", started_at=datetime.now(timezone.utc), raw_dir=writer.directory.as_posix(), metadata_={"force": force, "process": process, "attempt": stages.attempt})
        db.add(run)
        await db.flush()
        run_id = run.id

    async def cancelled():
        if await task_manager.is_cancel_requested(task.task_uuid):
            raise TaskCancelledError("Cancellation requested by user")

    # Keep a count available for the failure audit even when a connector
    # raises before returning its artifact list.
    artifacts = []
    try:
        await stages.transition("collect")
        await cancelled()
        collection = connector.collect(writer, source=source, **(connector_options or {}))
        if getattr(connector, "collect_cancellation_safe", False):
            # Opt-in connectors own and drain their blocking work before exit.
            # Never interrupt a store transaction or detach unowned threads.
            artifacts = await _organize_with_cancellation(collection, cancelled)
        else:
            artifacts = await collection
        await stages.finish(metrics={"artifact_count": len(artifacts), "artifact_bytes": sum(a.byte_size for a in artifacts)})
        await stages.transition("organize")
        await cancelled()
        organize_async = getattr(connector, "organize_async", None)
        if organize_async is not None:
            fetched = await _organize_with_cancellation(
                organize_async(artifacts, updater=updater, source=source, **(connector_options or {})),
                cancelled,
            )
        else:
            fetched = await asyncio.to_thread(connector.organize, artifacts, updater=updater, source=source, **(connector_options or {}))
        organize_metrics = {"rows": len(fetched.rows), "series_rows": len(getattr(fetched, "series_rows", []))}
        source_audit = getattr(fetched, "source_audit", None)
        if source_audit:
            organize_metrics["source_audit"] = source_audit
        await stages.finish(metrics=organize_metrics)
        await stages.transition("store")
        await cancelled()
        imported = 0
        if process and getattr(updater, "requires_verified_observations", False) and not fetched.rows:
            status = source_audit.get("status", "no_verified_observations") if isinstance(source_audit, dict) else "no_verified_observations"
            raise ValueError(f"{updater.country_code}: {status}; no verified numerical observations to import; inspect organize source_audit")
        if process:
            async with get_db() as db:
                result = await (strategy or UpdaterCommitStrategy()).commit(db, service=service, updater=updater, fetched=fetched, force=force, task_uuid=task.task_uuid, **(strategy_options or {}))
                imported = result.inserted_or_updated
        await stages.finish(metrics={"rows": imported, "process": process})
        await service._finish_crawl_run(run_id, new_reports=imported, processed=int(process), records=imported)
        await task_manager.update_task_progress(task.task_uuid, 100)
        return CrawlResult(imported, int(process), imported, run_id)
    except BaseException as exc:
        await stages.finish(error=str(exc) or type(exc).__name__)
        try:
            await service._finish_crawl_run(
                run_id,
                new_reports=len(getattr(writer, "artifacts", artifacts)),
                processed=0,
                records=0,
                status=(
                    "cancelled"
                    if isinstance(exc, (asyncio.CancelledError, KeyboardInterrupt, TaskCancelledError))
                    else "failed"
                ),
                error=str(exc) or type(exc).__name__,
            )
        except Exception:
            # Preserve the original pipeline error.  The crawl service logs
            # persistence failures, and stale-run recovery remains able to
            # reconcile the audit when the database is temporarily down.
            pass
        raise
