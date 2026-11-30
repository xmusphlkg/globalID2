"""US transport planning uses persisted source facts without refetching history."""
from contextlib import asynccontextmanager
from datetime import datetime, date, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from src.domain import Base, Country, DiseaseSeriesObservation, DiseaseSurveillanceSeries
from src.services.ingestion.countries import us
from src.data.crawlers.us import DEFAULT_CSV_API_URL, NNDSS_ARCHIVE_YEARS
from src.services.exceptions import TaskCancelledError
from src.domain.collection import RunStage, SourceArtifact


@pytest.fixture
async def database():
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
    from sqlalchemy import event
    @event.listens_for(engine.sync_engine, "connect")
    def sqlite_functions(connection, _record):
        connection.create_function("btrim", 1, lambda value: value.strip() if value else value, deterministic=True)
    async with engine.begin() as connection:
        await connection.run_sync(lambda sync: Base.metadata.create_all(sync, tables=[
            Country.__table__, DiseaseSurveillanceSeries.__table__, DiseaseSeriesObservation.__table__,
            RunStage.__table__, SourceArtifact.__table__,
        ]))
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as db:
        db.add(Country(id=1, code="US", name="United States", name_en="United States"))
        for identity, source in [("nndss-holding", "SRC_US_NNDSS"), ("nhss", "SRC_US_NHSS")]:
            db.add(DiseaseSurveillanceSeries(series_code=identity, country_code="US", source_system=source, source_series_code=identity, source_label=identity, disease_id=None, target_group_code="unmapped", mapping_relation="unmapped"))
        await db.commit()
        yield db
    await engine.dispose()


def fact(day, *, series="nndss-holding", geography="country:US:national", year=None):
    return DiseaseSeriesObservation(time=datetime.combine(day, datetime.min.time(), tzinfo=timezone.utc), series_code=series, geography_key=geography, dimension_key="all", value=1, unit="count", suppressed=False, quality_status="raw", raw_data={"MMWRYear": str(year or day.year)})


def archive_receipt(year, *, scope="us", status="completed", process=True, artifact_attempt=1, stage_attempt=1):
    identity = str(uuid4())
    now = datetime.now(timezone.utc)
    return [
        SourceArtifact(task_uuid=identity, attempt=artifact_attempt, relative_path=f"data/raw/{scope}/{identity}/1/archive.json",
                       sha256="a" * 64, byte_size=1, source_url="https://data.cdc.gov/resource/fixture.json",
                       kind="archive_json", metadata_={"year": year, "resource": {"id": "fixture"}}, created_at=now),
        RunStage(task_uuid=identity, attempt=stage_attempt, stage="store", status=status,
                 metrics={"process": process}, started_at=now, finished_at=now),
    ]


@pytest.mark.parametrize("latest,expected", [
    (date(2021, 1, 2), (2020, 53)),
    (date(2021, 1, 9), (2021, 1)),
    (date(2020, 1, 3), (2020, 1)),
    (date(2025, 11, 15), (2025, 46)),
])
def test_mmwr_boundary_uses_source_calendar_and_keeps_week_53(latest, expected):
    assert us.mmwr_lower_bound(latest) == expected


async def test_unmapped_ledger_advances_window_without_nhss_total_or_other_geography(database):
    database.add_all([
        fact(date(2026, 1, 10)),
        fact(date(2030, 1, 5), series="nhss"),
        fact(date(2031, 1, 4), geography="source:SRC_US_NNDSS:reporting-area:total"),
        fact(date(2028, 1, 1), geography="country:US-CA:national"),
    ])
    await database.commit()
    assert await us.plan_collection(database, country_code="US", source="all") == {
        "nndss_start": (2025, 46), "archive_years": (),
    }


async def test_source_specific_latest_never_uses_global_nhss_latest(database):
    database.add_all([fact(date(2026, 1, 10)), fact(date(2032, 1, 3), series="nhss")])
    await database.commit()
    result = await us.plan_collection(database, country_code="US", source="nndss")
    assert result == {"nndss_start": (2025, 46), "archive_years": ()}


async def test_subdivision_checkpoint_reads_native_fact_geography(database):
    database.add_all([fact(date(2026, 1, 10), geography="country:US-CA:national"), fact(date(2030, 1, 5))])
    await database.commit()
    result = await us.plan_collection(database, country_code="US-CA", source="nndss_api")
    assert result == {"nndss_start": (2025, 46), "archive_years": ()}


async def test_default_does_not_repair_absent_archive_years(database):
    database.add(fact(date(2026, 1, 10)))
    await database.commit()
    result = await us.plan_collection(database, country_code="US", source="nndss_api")
    assert result["archive_years"] == ()


async def test_fill_missing_replays_old_subdivision_only_receipt_for_resident_archive(database):
    database.add_all([
        fact(date(2026, 1, 10)),
        fact(date(2015, 1, 3), year=2014, geography="country:US-CA:national"),
        fact(date(2021, 1, 2), year=2020, geography="country:US-CA:national"),
        *archive_receipt(2014), *archive_receipt(2020),
    ])
    await database.commit()
    result = await us.plan_collection(database, country_code="US", source="nndss_api", fill_missing=True)
    assert result["nndss_start"] is None
    assert result["archive_years"] == tuple(year for year in NNDSS_ARCHIVE_YEARS if year != 2014)
    assert result["measles_only_years"] == (2020,)


@pytest.mark.parametrize("overrides", [
    {"status": "failed"}, {"status": "running"}, {"process": False},
    {"artifact_attempt": 1, "stage_attempt": 2}, {"scope": "us-ca"},
])
async def test_incomplete_or_other_scope_receipts_do_not_hide_missing_national_archives(database, overrides):
    database.add_all([fact(date(2026, 1, 10)), *archive_receipt(2020, **overrides)])
    await database.commit()
    plan = await us.plan_collection(database, country_code="US", source="nndss_api", fill_missing=True)
    assert 2020 in plan["archive_years"]


async def test_subdivision_accepts_own_and_national_receipts_but_not_another_state(database):
    database.add_all([fact(date(2026, 1, 10), geography="country:US-CA:national"),
                      *archive_receipt(2014), *archive_receipt(2015, scope="us-ca"),
                      *archive_receipt(2016, scope="us-ny")])
    await database.commit()
    plan = await us.plan_collection(database, country_code="US-CA", source="nndss_api", fill_missing=True)
    assert plan["archive_years"] == tuple(year for year in NNDSS_ARCHIVE_YEARS if year not in {2014, 2015})


async def test_all_completed_archives_are_not_repeated_during_explicit_fill(database):
    database.add(fact(date(2026, 1, 10)))
    for year in NNDSS_ARCHIVE_YEARS:
        artifact, stage = archive_receipt(year)
        if year in us.RESIDENT_MEASLES_ARCHIVES:
            artifact.metadata_ = {**artifact.metadata_, "measles_cells_preserved": True}
        database.add_all([artifact, stage])
    await database.commit()
    assert (await us.plan_collection(database, country_code="US", source="nndss_api", fill_missing=True))["archive_years"] == ()


async def test_table_only_or_state_only_receipts_do_not_certify_a_full_national_archive(database):
    table, stage = archive_receipt(2020)
    table.metadata_ = {**table.metadata_, "measles_cells_preserved": True, "measles_only": True}
    state, state_stage = archive_receipt(2021, scope="us-tx")
    state.metadata_ = {**state.metadata_, "measles_cells_preserved": True}
    database.add_all([table, stage, state, state_stage])
    await database.commit()
    assert await us.archive_coverage(database, country_code="US") == (set(), set())
    assert await us.archive_coverage(database, country_code="US-TX") == ({2021}, set())


async def test_old_checkpoint_collects_revision_archive_and_newer_years(database):
    database.add(fact(date(2021, 1, 2), year=2020))
    await database.commit()
    result = await us.plan_collection(database, country_code="US", source="nndss_api")
    assert result["nndss_start"] == (2020, 45)
    assert result["archive_years"] == (2020, 2021)


async def test_empty_nndss_scope_bootstraps_but_nhss_data_does_not_advance_it(database):
    database.add(fact(date(2030, 1, 5), series="nhss"))
    await database.commit()
    assert await us.plan_collection(database, country_code="US", source="all") == {
        "nndss_start": None, "archive_years": NNDSS_ARCHIVE_YEARS,
    }


async def test_explicit_force_and_nhss_only_do_not_need_nndss_checkpoint_queries():
    db = SimpleNamespace(execute=AsyncMock(side_effect=AssertionError("unexpected query")))
    assert await us.plan_collection(db, country_code="US", source="all", force=True) == {
        "nndss_start": None, "archive_years": NNDSS_ARCHIVE_YEARS,
    }
    assert await us.plan_collection(db, country_code="US", source="nhss") == {}


def test_incremental_soql_preserves_select_order_and_reporting_area_filter():
    original = parse_qs(urlsplit(DEFAULT_CSV_API_URL).query)
    url = us.csv_page_url(offset=50000, nndss_start=(2020, 53))
    actual = parse_qs(urlsplit(url).query)
    assert actual["$select"] == original["$select"]
    assert actual["$order"] == original["$order"]
    assert actual["$limit"] == ["50000"] and actual["$offset"] == ["50000"]
    assert actual["$where"] == [f"({original['$where'][0]}) AND (year::number > 2020 OR (year::number = 2020 AND week::number >= 53))"]
    full = parse_qs(urlsplit(us.csv_page_url(offset=0)).query)
    assert full["$where"] == original["$where"]


class Writer:
    def __init__(self, on_write=None):
        self.artifacts = []
        self.on_write = on_write
    async def write(self, payload, **metadata):
        self.artifacts.append((payload, metadata))
        if self.on_write:
            self.on_write()


class Crawler:
    def __init__(self, fetch):
        self.get = fetch
        self.session = SimpleNamespace(close=lambda: None)


def response(payload, url="https://example.org/response"):
    import json
    content = payload.encode() if isinstance(payload, str) else json.dumps(payload).encode()
    return SimpleNamespace(content=content, text=content.decode(), url=url, json=lambda: json.loads(content))


async def test_incremental_collect_only_one_short_current_page_without_archive_requests(monkeypatch):
    calls = []
    def fetch(url, **kwargs):
        calls.append((url, kwargs))
        return response("year,week,label,m1\n2026,1,Disease,1\n", url)
    monkeypatch.setattr(us, "USNNDSSCrawler", lambda: Crawler(fetch))
    monkeypatch.setattr(us, "USNHSSHIVCrawler", lambda: pytest.fail("NNDSS must not request NHSS"))
    writer = Writer()
    await us.collect(writer, source="nndss_api", nndss_start=(2025, 46), archive_years=())
    assert len(calls) == len(writer.artifacts) == 1
    assert "year::number > 2025" in parse_qs(urlsplit(calls[0][0]).query)["$where"][0]


async def test_operator_cancellation_after_durable_page_prevents_next_page_and_archive(monkeypatch):
    from src.core.task_manager import task_manager
    cancelled = False
    def cancel():
        nonlocal cancelled
        cancelled = True
    calls = []
    def fetch(url, **kwargs):
        calls.append(url)
        return response("year,week\n2026,1\n", url)
    monkeypatch.setattr(task_manager, "is_cancel_requested", AsyncMock(side_effect=lambda uuid: cancelled))
    monkeypatch.setattr(us, "SOCRATA_PAGE_SIZE", 1)
    monkeypatch.setattr(us, "USNNDSSCrawler", lambda: Crawler(fetch))
    writer = Writer(on_write=cancel)
    with pytest.raises(TaskCancelledError):
        await us.collect(writer, source="all", task_uuid=str(uuid4()))
    assert len(calls) == len(writer.artifacts) == 1
    assert writer.artifacts[0][1]["kind"] == "csv_page"


async def test_cancel_before_source_access_is_respected_inside_collector(monkeypatch):
    from src.core.task_manager import task_manager
    monkeypatch.setattr(task_manager, "is_cancel_requested", AsyncMock(return_value=True))
    monkeypatch.setattr(us, "USNNDSSCrawler", lambda: Crawler(lambda *args, **kwargs: pytest.fail("cancelled source requested")))
    with pytest.raises(TaskCancelledError):
        await us.collect(Writer(), source="nndss_api", task_uuid=str(uuid4()))


async def test_dispatch_passes_database_plan_and_cancel_uuid_to_shared_runner(monkeypatch):
    from src.services import crawl_service
    from src.services.ingestion import runner
    db = object()
    @asynccontextmanager
    async def database():
        yield db
    planner = AsyncMock(return_value={"nndss_start": (2025, 46), "archive_years": ()})
    execute = AsyncMock(return_value="done")
    monkeypatch.setattr(crawl_service, "get_database", database)
    monkeypatch.setattr(us, "plan_collection", planner)
    monkeypatch.setattr(runner, "run_surveillance", execute)
    task, updater = SimpleNamespace(task_uuid=str(uuid4()), input_data={}), SimpleNamespace(country_code="US")
    result = await crawl_service.CrawlService()._execute_us_weekly(task=task, updater=updater, source="all", force=False, fill_missing=False, process=True, save_raw=True)
    assert result == "done"
    assert planner.await_args.args == (db,)
    assert planner.await_args.kwargs == {"country_code":"US", "source":"all", "force":False, "fill_missing":False, "refresh_revisions":False}
    assert execute.await_args.kwargs["connector_options"] == {
        "nndss_start": (2025, 46), "archive_years": (), "subdivision": False, "task_uuid": task.task_uuid, "force": False,
    }


@pytest.mark.parametrize("flags,force,expected_fill", [
    ({"scheduled_trigger": True}, False, False),
    ({"scheduled_trigger": True, "manual_trigger": True}, False, True),
    ({"scheduled_trigger": True}, True, True),
    ({}, False, True),
])
async def test_scheduled_tasks_bound_old_fill_missing_inputs_but_preserve_explicit_replays(monkeypatch, flags, force, expected_fill):
    from src.services import crawl_service
    from src.services.ingestion import runner
    @asynccontextmanager
    async def database():
        yield object()
    planner = AsyncMock(return_value={"nndss_start": None, "archive_years": ()})
    monkeypatch.setattr(crawl_service, "get_database", database)
    monkeypatch.setattr(us, "plan_collection", planner)
    monkeypatch.setattr(runner, "run_surveillance", AsyncMock())
    await crawl_service.CrawlService()._execute_us_weekly(
        task=SimpleNamespace(task_uuid=str(uuid4()), input_data=flags),
        updater=SimpleNamespace(country_code="US"), source="nndss_api",
        force=force, fill_missing=True, process=True, save_raw=True,
    )
    assert planner.await_args.kwargs["fill_missing"] is expected_fill
    assert planner.await_args.kwargs["refresh_revisions"] is (bool(flags.get("scheduled_trigger")) and not flags.get("manual_trigger", False))


async def test_cancel_after_archive_catalog_stops_before_any_table_request(monkeypatch):
    from src.core.task_manager import task_manager
    cancelled = False
    writer = Writer()
    def on_write():
        nonlocal cancelled
        cancelled = len(writer.artifacts) == 2
    writer.on_write = on_write
    calls = []
    def fetch(url, **kwargs):
        calls.append(url)
        if url == us.SOCRATA_CATALOG_URL:
            return response({"results":[{"resource":{"id":"fixture", "description":"NNDSS - Table I - 2020. fixture", "columns_name":["Disease, Current week"]}}]}, url)
        return response("year,week\n2026,1\n", url)
    monkeypatch.setattr(task_manager, "is_cancel_requested", AsyncMock(side_effect=lambda uuid: cancelled))
    monkeypatch.setattr(us, "USNNDSSCrawler", lambda: Crawler(fetch))
    with pytest.raises(TaskCancelledError):
        await us.collect(writer, source="nndss_api", archive_years=(2020,), task_uuid=str(uuid4()))
    assert len(calls) == 2
    assert [item[1]["kind"] for item in writer.artifacts] == ["csv_page", "archive_json"]


async def test_cancel_after_last_nndss_page_stops_before_nhss_discovery(monkeypatch):
    from src.core.task_manager import task_manager
    checks = 0
    async def cancelled(identity):
        nonlocal checks
        checks += 1
        return checks == 3
    monkeypatch.setattr(task_manager, "is_cancel_requested", cancelled)
    monkeypatch.setattr(us, "USNNDSSCrawler", lambda: Crawler(lambda url, **kwargs: response("year,week\n2026,1\n", url)))
    monkeypatch.setattr(us, "USNHSSHIVCrawler", lambda: pytest.fail("NHSS must not start after cancellation"))
    with pytest.raises(TaskCancelledError):
        await us.collect(Writer(), source="all", archive_years=(), task_uuid=str(uuid4()))


async def test_nhss_only_collection_does_not_construct_nndss_crawler(monkeypatch):
    monkeypatch.setattr(us, "USNNDSSCrawler", lambda: pytest.fail("annual NHSS triggered NNDSS history"))
    crawler = Crawler(lambda url: response("workbook bytes", url))
    crawler.discover_current_workbook_url = lambda: "https://example.org/nhss_2024.xlsx"
    monkeypatch.setattr(us, "USNHSSHIVCrawler", lambda: crawler)
    writer = Writer()
    await us.collect(writer, source="nhss_hiv")
    assert [item[1]["kind"] for item in writer.artifacts] == ["nhss_xlsx"]


def test_index_prioritizes_old_revisions_and_finishes_initial_sweep_in_batches():
    from src.services.ingestion import us_revision
    index = [{"year": 2024, "week": week, "revised_at": "latest", "row_count": 9}
             for week in range(1, 11)]
    historical, counts, known, fetch_from = us_revision.select_periods(
        index, {"weeks": {"2024-W01": ["old", 9]}}, (2024, 10),
    )
    assert historical == [(2024, 1), (2024, 9), (2024, 8), (2024, 7)]
    assert set(counts) == {*historical, (2024, 10)}
    current = {"weeks": known}
    for _ in range(2):
        historical, counts, known, fetch_from = us_revision.select_periods(index, current, (2024, 10))
        current = {"weeks": known}
    assert len(known) == 10
    assert us_revision.select_periods(index, current, (2024, 10))[0] == []
    _, unchanged_counts, _, fetch_from = us_revision.select_periods(index, current, (2024, 2))
    assert fetch_from == (2024, 10) and unchanged_counts == {(2024, 10): 9}
    index[1]["row_count"] = 8
    assert us_revision.select_periods(index, current, (2024, 10))[0] == [(2024, 2)]


async def test_revision_receipt_requires_store_completion_in_the_same_attempt(database):
    from src.services.ingestion import us_revision
    for status, process, attempt, scope in [
        ("completed", True, 1, "us"), ("failed", True, 1, "us"),
        ("completed", False, 1, "us"), ("completed", True, 2, "us"),
        ("completed", True, 1, "us-ca"),
    ]:
        artifact, stage = archive_receipt(2019, scope=scope, status=status, process=process, stage_attempt=attempt)
        artifact.kind = "nndss_revision_index"
        artifact.metadata_ = {"source_check": [status, process, attempt, scope]}
        database.add_all([artifact, stage])
    await database.commit()
    assert await us_revision.last_revision_check(database, "US") == {"source_check": ["completed", True, 1, "us"]}
    assert await us_revision.last_revision_check(database, "US-CA") == {"source_check": ["completed", True, 1, "us-ca"]}


@pytest.mark.parametrize("missing", [True, False])
async def test_scheduled_capture_checks_old_week_counts_before_receipting(monkeypatch, missing):
    from src.services.ingestion import us_revision
    today = datetime.now(timezone.utc).date()
    state = {"weeks": {"2024-W02": ["previous", 1]}, "archives": {"2014": {"checked": today.isoformat()}}}
    changed_index = [
        {"year": "2024", "week": "2", "revised_at": "changed", "row_count": "1"},
        {"year": "2026", "week": "10", "revised_at": "current", "row_count": "1"},
    ]
    def fetch(url, **kwargs):
        if url == us_revision.index_url():
            return response(changed_index, url)
        where = parse_qs(urlsplit(url).query)["$where"][0]
        assert "year::number = 2024 AND week::number in (2)" in where
        content = "year,week\n2026,10\n" + ("" if missing else "2024,2\n")
        return response(content, url)
    monkeypatch.setattr(us, "USNNDSSCrawler", lambda: Crawler(fetch))
    writer = Writer()
    args = {"source": "nndss", "nndss_start": (2026, 2), "archive_years": (), "revision_state": state}
    if missing:
        with pytest.raises(RuntimeError, match="index and CSV page counts"):
            await us.collect(writer, **args)
        assert all(a[1]["kind"] != "nndss_revision_index" for a in writer.artifacts)
    else:
        await us.collect(writer, **args)
        assert writer.artifacts[-1][1]["metadata"]["weeks"]["2024-W02"] == ["changed", 1]
        assert state["weeks"]["2024-W02"] == ["previous", 1]


@pytest.mark.parametrize("revision,days_since_full,should_read", [
    ("v1", 12, False), ("v2", 12, True), ("v1", 100, True),
])
async def test_archive_catalog_revision_or_periodic_verification_reloads_old_file(
    monkeypatch, revision, days_since_full, should_read,
):
    from datetime import timedelta
    from src.services.ingestion import us_archive_cache, us_revision
    today = datetime.now(timezone.utc).date()
    year = min(NNDSS_ARCHIVE_YEARS)
    table = {"id": "archive_id", "description": f"NNDSS - Table I - {year}. Disease",
             "columns_name": ["Disease, Current week"], "columns_field_name": ["disease"],
             "updatedAt": "v1"}
    state = {"archives": {str(y): {
        "checked": (today - timedelta(days=3 if y == year else 1)).isoformat(),
        "full_check": (today - timedelta(days=days_since_full)).isoformat(),
        "resources": {"archive_id": us_revision.resource_revision(table)},
    } for y in NNDSS_ARCHIVE_YEARS}}
    def fetch(url, **kwargs):
        if url == us_revision.index_url():
            return response([{"year": 2025, "week": 1, "revised_at": "v", "row_count": 1}], url)
        if url == us.SOCRATA_CATALOG_URL:
            assert str(year) in kwargs["params"]["q"]
            return response({"results": [{"resource": {**table, "updatedAt": revision}}]}, url)
        return response("year,week\n2025,1\n", url)
    from unittest.mock import Mock
    read_page = Mock(return_value=(b'[{"mmwr_week":"1"}]', "https://data.cdc.gov/fixture", False))
    monkeypatch.setattr(us_archive_cache, "fetch_archive_page", read_page)
    monkeypatch.setattr(us, "USNNDSSCrawler", lambda: Crawler(fetch))
    writer = Writer()
    await us.collect(writer, source="nndss", nndss_start=(2025, 1), archive_years=(), revision_state=state)
    assert read_page.called == should_read
    if should_read:
        assert read_page.call_args.kwargs["force"] is (days_since_full >= 90)
    updated = writer.artifacts[-1][1]["metadata"]["archives"][str(year)]
    assert updated["checked"] == today.isoformat()
    assert updated["resources"] == {"archive_id": us_revision.resource_revision({**table, "updatedAt": revision})}


def test_busy_revisions_still_allow_initial_coverage_to_advance():
    from src.services.ingestion import us_revision
    index = [{"year": 2024, "week": week, "revised_at": "2025-01-01", "row_count": 2}
             for week in range(1, 8)]
    known = {"2024-W%02d" % week: ["2024-01-%02d" % week, 2] for week in range(1, 7)}
    selected, _, _, _ = us_revision.select_periods(index, {"weeks": known}, (2026, 1))
    assert selected == [(2024, 1), (2024, 2), (2024, 3), (2024, 7)]
