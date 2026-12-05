"""National China CDC report collection and independent report commits."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import requests
from bs4 import BeautifulSoup

from src.core import get_logger
from src.core.database import get_db
from src.core.task_manager import task_manager
from src.data.crawlers.cn import ChinaCDCCrawler
from src.data.crawlers.cn_pmc import fetch_monthly_article, monthly_table
from src.data.crawlers.base import CrawlerResult
from src.data.processors.cn import DataProcessor
from src.data.parsers.html_parser import HTMLTableParser
from src.domain import CrawlRun
from src.services.ingestion.artifacts import ArtifactWriter, read_artifact
from src.services.ingestion.stages import StageRun
from src.services.ingestion.strategies import ChinaReportCommitStrategy
from src.services.exceptions import TaskCancelledError


logger = get_logger(__name__)


async def _capture_pmc(writer, crawler, result, metadata, *, prefer_archive=False):
    try:
        article = await asyncio.to_thread(fetch_monthly_article, crawler, result, prefer_archive=prefer_archive)
    except Exception as exc:
        logger.warning(f"China monthly report unavailable through PMC | period={result.year_month} error={exc}")
        return None
    if article is None:
        return None
    payload, source_url, pmcid = article
    return await writer.write(payload, source_url=source_url, kind="pmc_monthly_xml",
                              metadata={**metadata, "pmcid": pmcid})


async def _capture_report(writer, crawler, result, *, prefer_archive=False):
    metadata = result.to_dict()
    metadata.pop("content", None)
    metadata.pop("raw_data", None)
    if prefer_archive and result.metadata.get("pmcid"):
        return await _capture_pmc(writer, crawler, result, metadata, prefer_archive=True)
    try:
        if result.content:
            payload, encoding = result.content.encode("utf-8"), "utf-8"
        elif result.url:
            response = await asyncio.to_thread(crawler.get, result.url)
            payload, encoding = response.content, response.encoding or "utf-8"
        else:
            raise ValueError("Report has no URL or content")
    except requests.RequestException as exc:
        response = exc.response
        payload = response.content if response is not None else b""
        encoding = (response.encoding if response is not None else None) or "utf-8"
        if payload:
            await writer.write(payload, source_url=result.url, kind="unavailable_report",
                               metadata={**metadata, "http_status": response.status_code})
    except Exception:
        return None
    else:
        metadata["encoding"] = encoding
        document = payload.decode(encoding, errors="replace")
        if HTMLTableParser.is_security_verification(document):
            await writer.write(payload, source_url=result.url, kind="blocked_html_report",
                               metadata={**metadata, "access_status": "blocked", "reason": "Security Verification challenge"})
        elif (result.metadata.get("source") == "Gov Data" and result.metadata.get("language") == "zh"
              and not HTMLTableParser.government_monthly_tables(BeautifulSoup(document, "html.parser"), result.date)):
            await writer.write(payload, source_url=result.url, kind="unavailable_report",
                               metadata={**metadata, "reason": "Expected Chinese monthly national table missing"})
            return None
        else:
            return await writer.write(payload, source_url=result.url, kind="html_report", metadata=metadata)
    return await _capture_pmc(writer, crawler, result, metadata)


async def collect(writer, *, crawler, source, force, fill_missing, revision_cycle=None, reporting_months=None):
    # Index helpers use synchronous requests; keep them off the worker loop.
    from src.services.ingestion.capture import capture_writer
    index_options = {"revision_cycle": revision_cycle} if revision_cycle is not None else {}
    if source == "all":
        index_options["include_retrieval_copies"] = True
    with capture_writer(writer):
        candidates = await crawler.fetch_list(source=source, **index_options)
    if not candidates:
        raise RuntimeError(f"China source index returned no reports: {source}")
    english_by_period = {}
    if source == "all":
        english = [r for r in candidates if r.metadata.get("source") in {"PubMed", "China CDC Weekly"}]
        english_by_period = {r.year_month: r for r in ChinaCDCCrawler._select_preferred_period_results(english) if r.year_month}
    candidates = crawler._select_preferred_period_results(candidates)
    missing_periods = 0
    if reporting_months is not None:
        if not isinstance(reporting_months, list) or not reporting_months:
            raise ValueError("China reporting_months must be a nonempty list of YYYY-MM values")
        periods = {datetime.strptime(month, "%Y-%m").strftime("%Y-%m") for month in reporting_months}
        if any(month >= datetime.now(timezone.utc).strftime("%Y-%m") for month in periods):
            raise ValueError("China historical recovery requires closed reporting months")
        if periods != set(reporting_months):
            raise ValueError("China reporting_months must use YYYY-MM")
        selected = [r for r in candidates if r.date and r.date.strftime("%Y-%m") in periods]
        missing_periods = len(periods - {r.date.strftime("%Y-%m") for r in selected})
        if not selected:
            raise RuntimeError("China index lacks every requested reporting month")
    elif force:
        selected = candidates
    else:
        checked = await crawler.check_new_data(candidates, fill_missing=fill_missing)
        selected = list(checked["new"])
        if revision_cycle is not None:
            from src.core.source_revision import revision_batch
            previous = sorted(checked["existing"], key=lambda report: report.date, reverse=True)
            targets = revision_batch(previous, 3, revision_cycle)
            targets.extend(report for report in previous if (report.metadata or {}).get("historical_recheck"))
            wanted = {report.url for report in targets}
            selected.extend(report for report in previous if report.url in wanted)
    failed = missing_periods
    reports = []
    for result in selected:
        if await task_manager.is_cancel_requested(writer.task_uuid):
            raise TaskCancelledError("Cancellation requested by user")
        article = await _capture_report(writer, crawler, result, prefer_archive=reporting_months is not None and source == "pubmed")
        if article is None and result.metadata.get("source") == "Gov Data":
            alternate = english_by_period.get(result.year_month)
            if alternate is not None:
                article = await _capture_report(writer, crawler, alternate)
        if article is None:
            failed += 1
        else:
            reports.append(article)
    if selected and not reports:
        blocked = sum(getattr(artifact, "kind", None) == "blocked_html_report" for artifact in writer.artifacts)
        if blocked:
            raise RuntimeError(f"China source access blocked by Security Verification ({blocked} reports); response artifacts retained")
        raise RuntimeError("No China report could be collected")
    return reports, failed


async def organize(artifacts, *, processor):
    reports, failed = [], 0
    for artifact in artifacts:
        try:
            metadata = dict(artifact.metadata_)
            encoding = metadata.pop("encoding", "utf-8")
            metadata["date"] = datetime.fromisoformat(metadata["date"]) if metadata.get("date") else None
            payload = await asyncio.to_thread(read_artifact, artifact)
            if artifact.kind == "pmc_monthly_xml":
                pmcid = metadata.pop("pmcid")
                result = CrawlerResult(**metadata)
                result.content = monthly_table(payload, result, pmcid)
            else:
                result = CrawlerResult(content=payload.decode(encoding), **metadata)
            frame = await processor.organize_report(result)
            if frame is None:
                failed += 1
            else:
                reports.append((result, frame))
                if getattr(frame, "attrs", {}).get("malformed_count_cells"):
                    failed += 1
        except Exception:
            failed += 1
    if artifacts and not reports:
        raise RuntimeError("China processing produced no usable datasets")
    return reports, failed


async def run(service, *, task, source, force, process, fill_missing):
    from src.services.crawl_service import CrawlResult
    stages = await StageRun.start(task.task_uuid, "surveillance")
    writer = ArtifactWriter(task.task_uuid, stages.attempt, "cn")
    crawler, processor = ChinaCDCCrawler(), DataProcessor(country_code="CN")
    async with get_db() as db:
        audit = CrawlRun(country_code="CN", source=source, status="running", started_at=datetime.now(timezone.utc), raw_dir=writer.directory.as_posix(), metadata_={"force": force, "process": process})
        db.add(audit)
        await db.flush()
        run_id = audit.id
    try:
        await stages.transition("collect")
        artifacts, collect_failed = await collect(
            writer, crawler=crawler, source=source, force=force, fill_missing=fill_missing,
            revision_cycle=(task.input_data or {}).get("source_revision_cycle"),
            reporting_months=(task.input_data or {}).get("reporting_months"),
        )
        await stages.finish(metrics={"artifact_count": len(artifacts), "failed_reports": collect_failed,
                                     "blocked_reports": sum(a.kind == "blocked_html_report" for a in writer.artifacts)})
        await stages.transition("organize")
        reports, organize_failed = await organize(artifacts, processor=processor)
        source_failures = collect_failed + organize_failed
        await stages.finish(metrics={
            "reports": len(reports),
            "failed_reports": organize_failed,
            "source_audit": {
                "status": "partial" if source_failures else "validated",
                "coverage_complete": not source_failures,
                "failed_reports": source_failures,
                "malformed_count_cells": [
                    {"month": result.year_month, **cell}
                    for result, frame in reports
                    for cell in getattr(frame, "attrs", {}).get("malformed_count_cells", [])
                ],
            },
        })
        await stages.transition("store")
        stored, records, store_failed = (
            await ChinaReportCommitStrategy().commit_reports(
                reports, processor=processor, task_uuid=task.task_uuid,
            )
            if process else (0, 0, 0)
        )
        failed_reports = collect_failed + organize_failed + store_failed
        partial = failed_reports > 0
        await stages.finish(metrics={
            "reports": stored,
            "rows": records,
            "failed_reports": store_failed,
            "partial": partial,
            "failure_totals": {
                "collect": collect_failed,
                "organize": organize_failed,
                "store": store_failed,
                "total": failed_reports,
            },
        })
        await service._finish_crawl_run(
            run_id,
            new_reports=len(artifacts),
            processed=stored,
            records=records,
            status="partial" if partial else "completed",
            error=(
                f"China CDC collection partially completed: {failed_reports} report(s) failed"
                if partial else None
            ),
        )
        await task_manager.update_task_progress(task.task_uuid, 100)
        return CrawlResult(
            len(artifacts), stored, records, run_id,
            failed_reports=failed_reports,
            partial=partial,
        )
    except BaseException as exc:
        await stages.finish(error=str(exc) or type(exc).__name__)
        # Keep the durable crawl audit in sync when a stage aborts before the
        # normal success path can finalize it.  Without this, a source outage
        # or an all-report parse failure leaves the run permanently ``running``
        # until a separate stale-run reconciler happens to find it.
        try:
            await service._finish_crawl_run(
                run_id,
                new_reports=0,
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
            # Preserve the original stage exception.  _finish_crawl_run logs
            # its own persistence failures, and recovery can reconcile a run
            # if the database is unavailable during this best-effort update.
            pass
        raise
    finally:
        crawler.session.close()
