"""CDC collection downloads bytes; organization reads only those bytes."""
from __future__ import annotations

import asyncio
from collections import Counter
import csv
import io
import json
import re
from datetime import date, datetime, timedelta, timezone
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from src.data.crawlers.us import (
    DEFAULT_CSV_API_URL, NNDSS_ARCHIVE_YEARS, NNDSS_REPORTING_AREAS, RESIDENT_MEASLES_ARCHIVES,
    RESIDENT_MEASLES_LABELS, SOCRATA_CATALOG_URL,
    SOCRATA_PAGE_SIZE, USNNDSSCrawler, USNHSSHIVCrawler, nndss_archive_tables,
)
from src.services.ingestion.artifacts import read_artifact
from src.services.ingestion import us_revision


async def archive_coverage(db, *, country_code):
    """Find completed full years and previously skipped measles tables."""
    from sqlalchemy import Integer, and_, cast, or_, select
    from src.domain.collection import RunStage, SourceArtifact

    scopes = {"us", country_code.lower()}
    year = cast(SourceArtifact.metadata_["year"].as_string(), Integer)
    repaired = SourceArtifact.metadata_["measles_cells_preserved"].as_boolean()
    partial = SourceArtifact.metadata_["measles_only"].as_boolean()
    receipts = (await db.execute(
        select(year, repaired, partial).distinct().join(RunStage, and_(
            RunStage.task_uuid == SourceArtifact.task_uuid,
            RunStage.attempt == SourceArtifact.attempt,
            RunStage.stage == "store",
            RunStage.status == "completed",
            RunStage.metrics["process"].as_boolean().is_(True),
        )).where(
            SourceArtifact.kind == "archive_json",
            year.in_(NNDSS_ARCHIVE_YEARS),
            or_(*(SourceArtifact.relative_path.startswith(f"data/raw/{scope}/") for scope in sorted(scopes))),
        )
    )).all()
    stored = {year for year, _, partial in receipts if not partial}
    # Older store receipts covered subdivisions but omitted flag-only cells
    # and national residents. A single Table 1V replay upgrades each year.
    missing_measles = (stored & RESIDENT_MEASLES_ARCHIVES.keys()) - {
        year for year, preserved, _ in receipts if preserved
    }
    return stored, missing_measles


def mmwr_lower_bound(day: date) -> tuple[int, int]:
    """First source week ending on/after day, using the existing CDC calendar."""
    from src.data.processors.us import _mmwr_week_end_date
    day += timedelta(days=(5 - day.weekday()) % 7)
    year = day.year
    while day < _mmwr_week_end_date(year, 1):
        year -= 1
    while day >= _mmwr_week_end_date(year + 1, 1):
        year += 1
    delta = (day - _mmwr_week_end_date(year, 1)).days
    return year, (delta + 6) // 7 + 1


async def plan_collection(db, *, country_code, source, force=False, fill_missing=False, refresh_revisions=False):
    """Plan transport from persisted NNDSS facts, independently of annual NHSS.

    Scheduled updates also discover older changes from CDC revision metadata.
    Missing old years are repaired only on explicit fill_missing, or bootstrap
    when this geography has no NNDSS data at all. Completed store receipts
    prove archive coverage; holding/unmapped facts advance the recent window.
    """
    if normalize_source(source) == "nhss_hiv":
        return {}
    if force:
        return {"nndss_start": None, "archive_years": NNDSS_ARCHIVE_YEARS}
    from sqlalchemy import func, select
    from src.domain import DiseaseSeriesObservation, DiseaseSurveillanceSeries
    from src.data.processors.us import NNDSS_MAPPING_SOURCE_ID, NNDSS_REVISION_LOOKBACK_WEEKS
    observation, series = DiseaseSeriesObservation, DiseaseSurveillanceSeries
    # TOTAL has a separate source geography and must never advance the US
    # resident checkpoint. Subdivisions use their own national geography key.
    ledger_filters = (
        series.source_system == NNDSS_MAPPING_SOURCE_ID,
        observation.geography_key == f"country:{country_code}:national",
    )
    ledger_latest = (await db.execute(
        select(func.max(observation.time))
        .join(series, series.series_code == observation.series_code)
        .where(*ledger_filters)
    )).scalar_one()
    latest = ledger_latest.date() if ledger_latest is not None else None
    lower = mmwr_lower_bound(latest - timedelta(weeks=NNDSS_REVISION_LOOKBACK_WEEKS)) if latest else None
    archives = {year for year in NNDSS_ARCHIVE_YEARS if lower and year >= lower[0]}
    options = {"nndss_start": None if fill_missing else lower}
    if fill_missing or latest is None:
        completed, missing_measles = await archive_coverage(db, country_code=country_code)
        tables_only = missing_measles - archives
        if tables_only:
            options["measles_only_years"] = tuple(sorted(tables_only))
        archives.update(set(NNDSS_ARCHIVE_YEARS) - completed)
        archives.update(missing_measles)
    if refresh_revisions:
        options["revision_state"] = await us_revision.last_revision_check(db, country_code)
    return {**options, "archive_years": tuple(sorted(archives))}


def csv_page_url(*, offset, nndss_start=None, historical_weeks=()):
    parts = urlsplit(DEFAULT_CSV_API_URL)
    params = dict(parse_qsl(parts.query))
    if nndss_start is not None:
        year, week = nndss_start
        periods = [f"year::number > {int(year)}",
                   f"(year::number = {int(year)} AND week::number >= {int(week)})",
                   *us_revision.period_filter(historical_weeks)]
        params["$where"] = f"({params['$where']}) AND ({' OR '.join(periods)})"
    params.update({"$limit": SOCRATA_PAGE_SIZE, "$offset": offset})
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(params), parts.fragment))


async def _check_cancelled(task_uuid):
    if task_uuid is not None:
        from src.core.task_manager import task_manager
        from src.services.exceptions import TaskCancelledError
        if await task_manager.is_cancel_requested(task_uuid):
            raise TaskCancelledError("Cancellation requested by user")
    # Give task cancellation a safe point even for explicit offline callers.
    await asyncio.sleep(0)


def normalize_source(source):
    source = str(source or "all").strip().lower()
    source = {"nndss": "nndss_api", "nhss": "nhss_hiv", "hiv": "nhss_hiv", "hiv_nhss": "nhss_hiv"}.get(source, source)
    if source not in {"all", "nndss_api", "nhss_hiv"}:
        raise ValueError(f"Unsupported US source: {source}")
    return source


async def collect(writer, *, source="all", subdivision=False, nndss_start=None, archive_years=None, measles_only_years=(), task_uuid=None, force=False, revision_state=None):
    source = normalize_source(source)
    if source in {"all", "nndss_api"}:
        crawler = USNNDSSCrawler()
        try:
            historical_weeks = []
            expected = {}
            counted = Counter()
            years = list(NNDSS_ARCHIVE_YEARS if archive_years is None else archive_years)
            archive_check = None
            if revision_state is not None:
                await _check_cancelled(task_uuid)
                revision_url = us_revision.index_url()
                index = await asyncio.to_thread(crawler.get, revision_url, timeout=60)
                historical_weeks, expected, known, nndss_start = us_revision.select_periods(
                    index.json(), revision_state, nndss_start,
                )
                today = datetime.now(timezone.utc).date()
                checked_archives = dict(revision_state.get("archives", {}))
                archive_check = us_revision.next_archive(revision_state, today)
                if archive_check is not None and archive_check not in years:
                    years.append(archive_check)
            offset = 0
            while True:
                await _check_cancelled(task_uuid)
                url = csv_page_url(offset=offset, nndss_start=nndss_start, historical_weeks=historical_weeks)
                response = await asyncio.to_thread(crawler.get, url)
                await writer.write(response.content, source_url=url, kind="csv_page")
                await _check_cancelled(task_uuid)
                # Count records for transport pagination only; business parsing is offline.
                if revision_state is None:
                    count = sum(1 for _ in csv.reader(io.StringIO(response.text))) - 1
                else:
                    count = 0
                    for row in csv.DictReader(io.StringIO(response.content.decode("utf-8-sig"))):
                        counted[int(row["year"]), int(row["week"])] += 1
                        count += 1
                if count < SOCRATA_PAGE_SIZE:
                    break
                offset += SOCRATA_PAGE_SIZE
            if revision_state is not None and counted != expected:
                raise RuntimeError("CDC weekly index and CSV page counts differ; retry the collection")
            for year in years:
                await _check_cancelled(task_uuid)
                response = await asyncio.to_thread(crawler.get, SOCRATA_CATALOG_URL, params={"q": f"NNDSS - {year}", "domains": "data.cdc.gov", "limit": 1000})
                await writer.write(response.content, source_url=response.url, kind="archive_json", metadata={"catalog_year": year})
                await _check_cancelled(task_uuid)
                resources = nndss_archive_tables(response.json(), year)
                if year in measles_only_years:
                    resources = [r for r in resources if r.get("id") == RESIDENT_MEASLES_ARCHIVES[year]]
                    if not resources:
                        raise RuntimeError(f"[US-NNDSS] Missing measles archive table for {year}")
                if year == archive_check:
                    current_revisions = {r["id"]: us_revision.resource_revision(r) for r in resources if r.get("id")}
                    previous = checked_archives.get(str(year), {})
                    prior = previous.get("resources", {})
                    full_due = previous.get("full_check", "") <= (today - timedelta(days=90)).isoformat()
                    if not full_due and archive_years is not None and year not in archive_years:
                        resources = [r for r in resources if r.get("id") and
                                     (not current_revisions[r["id"]] or current_revisions[r["id"]] != prior.get(r["id"]))]
                    if year not in measles_only_years:
                        checked_archives[str(year)] = {
                            "checked": today.isoformat(), "resources": current_revisions,
                            "full_check": today.isoformat() if full_due else previous["full_check"],
                        }
                for resource in resources:
                    if not resource.get("id") or not any(re.search(r",?\s*Current week\s*$", str(label).strip(), re.I) for label in resource.get("columns_name", [])):
                        continue
                    offset = 0
                    verify_contents = year == archive_check and full_due and bool(previous.get("full_check"))
                    while True:
                        await _check_cancelled(task_uuid)
                        from src.services.ingestion.us_archive_cache import fetch_archive_page
                        payload, source_url, cached = await asyncio.to_thread(
                            fetch_archive_page, crawler, resource, offset=offset,
                            page_size=SOCRATA_PAGE_SIZE, force=force or verify_contents,
                        )
                        metadata = {"year": year, "resource": resource, "cache_hit": cached}
                        if year == archive_check and offset == 0 and not json.loads(payload):
                            raise ValueError(f"Empty CDC archive table {year}/{resource['id']}")
                        if resource["id"] == RESIDENT_MEASLES_ARCHIVES.get(year):
                            metadata["measles_cells_preserved"] = True
                            metadata["measles_only"] = year in measles_only_years
                        await writer.write(payload, source_url=source_url, kind="archive_json", metadata=metadata)
                        await _check_cancelled(task_uuid)
                        if len(json.loads(payload)) < SOCRATA_PAGE_SIZE:
                            break
                        offset += SOCRATA_PAGE_SIZE
            if revision_state is not None:
                await writer.write(index.content, source_url=revision_url, kind="nndss_revision_index",
                                   metadata={"weeks": known, "archives": checked_archives})
        finally:
            crawler.session.close()
    if source in {"all", "nhss_hiv"} and not subdivision:
        await _check_cancelled(task_uuid)
        crawler = USNHSSHIVCrawler()
        try:
            # Discovery reads links only, without parsing surveillance observations.
            url = await asyncio.to_thread(crawler.discover_current_workbook_url)
            await _check_cancelled(task_uuid)
            response = await asyncio.to_thread(crawler.get, url)
            if not response.content:
                raise RuntimeError("[US-NHSS] Current HIV surveillance workbook is empty")
            await writer.write(response.content, source_url=url, kind="nhss_xlsx")
            await _check_cancelled(task_uuid)
        finally:
            crawler.session.close()
    return writer.artifacts


def organize(artifacts, *, updater, source, subdivision=False, nndss_start=None, archive_years=None, measles_only_years=(), task_uuid=None, force=False, revision_state=None):
    source = normalize_source(source)
    nndss_rows, archive_refs = [], {}
    nhss = None
    archive_counts = {}
    measles_weeks = {}
    for artifact in artifacts:
        payload = read_artifact(artifact)
        if artifact.kind == "csv_page":
            rows = csv.DictReader(io.StringIO(payload.decode("utf-8-sig")))
            url = urlsplit(artifact.source_url or "")
            live = url.scheme == "https" and url.netloc == "data.cdc.gov" and url.path == "/resource/x9gk-5huc.csv"
            nndss_rows.extend({**row, "_live_nndss": live} for row in rows)
        elif artifact.kind == "nhss_xlsx":
            nhss = (USNHSSHIVCrawler.parse_current_workbook(payload, source_url=artifact.source_url), artifact.source_url)
        elif artifact.kind == "archive_json" and "resource" in artifact.metadata_:
            year = artifact.metadata_["year"]
            resource = artifact.metadata_["resource"]
            rows = USNNDSSCrawler.parse_archive_table(resource, json.loads(payload), year)
            if artifact.metadata_.get("measles_cells_preserved"):
                from src.data.processors.us import _canonical_nndss_reporting_area
                weeks = measles_weeks.setdefault(year, set())
                weeks.update(
                    (_canonical_nndss_reporting_area(row["Reporting Area"]), row["Label"], int(row["MMWR WEEK"]))
                    for row in rows if row["Label"] in RESIDENT_MEASLES_LABELS
                    and int(row["Current MMWR Year"]) == year
                )
            if year in measles_only_years:
                rows = [row for row in rows if row["Label"] in RESIDENT_MEASLES_LABELS]
            nndss_rows.extend(rows)
            archive_counts[year] = archive_counts.get(year, 0) + len(rows)
            archive_refs.setdefault(year, {})[resource["id"]] = f"https://data.cdc.gov/d/{resource['id']}"
    expected_years = (NNDSS_ARCHIVE_YEARS if archive_years is None else archive_years) if source in {"all", "nndss_api"} else ()
    for year in expected_years:
        if not archive_counts.get(year):
            raise RuntimeError(f"[US-NNDSS] CDC archive tables for {year} contained no usable rows")
    for year, observed in measles_weeks.items():
        from src.data.processors.us import _canonical_nndss_reporting_area, _mmwr_week_end_date
        areas = {_canonical_nndss_reporting_area(area) for area in NNDSS_REPORTING_AREAS - {"TOTAL"}}
        week_count = (_mmwr_week_end_date(year + 1, 1) - _mmwr_week_end_date(year, 1)).days // 7
        if any((area, label, week) not in observed for area in areas
               for label in RESIDENT_MEASLES_LABELS for week in range(1, week_count + 1)):
            raise ValueError(f"Incomplete CDC measles archive for {year}")
    refs = [DEFAULT_CSV_API_URL] + [ref for tables in archive_refs.values() for ref in tables.values()]
    nndss = (nndss_rows, " | ".join(refs)) if source in {"all", "nndss_api"} else None
    return updater.organize_sources(source, nndss=nndss, nhss=nhss)
