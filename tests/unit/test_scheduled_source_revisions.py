"""Previously published periods remain reachable in normal scheduled refreshes."""
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.core.source_revision import archive_year_window, revision_batch, revisit_month
from src.services.crawl_service import CrawlService
from src.services.ingestion.countries import sg

FIXTURES = Path(__file__).parents[1] / "fixtures/ingestion"


@pytest.mark.parametrize("size,limit", [(101, 12), (56, 8), (15, 1), (5, 12)])
def test_bounded_pdf_rechecks_reach_every_link_and_repeat_on_retry(size, limit):
    links = list(range(size, 0, -1))
    found = set()
    for cycle in range(size * 2):
        selected = revision_batch(links, limit, cycle)
        assert len(selected) == len(set(selected)) == min(limit, size)
        assert selected == revision_batch(links, limit, cycle)
        if limit > 1:
            assert links[0] in selected
        found.update(selected)
    assert found == set(links)
    assert revision_batch(links, limit, None) == links[:limit]


def test_archive_year_and_pdf_rotation_cover_every_old_report_in_every_year():
    links = list(range(52, 0, -1))
    seen = set()
    for cycle in range(4 * 3 * 52):
        first, last, turn = archive_year_window(2018, 2021, cycle)
        if cycle % 4 < 3:
            assert (first, last) == (2021, None)
        else:
            seen.update((first, week) for week in revision_batch(links, 6, turn))
            assert last == first
    assert seen == {(year, week) for year in range(2018, 2021) for week in links}


def test_sparse_month_planner_keeps_requested_closed_periods():
    latest = [(2025, 12), (2026, 1)]
    planned = [revisit_month(latest, 2024, i) for i in range(23)]
    assert all(set(latest) <= set(months) and len(months) == 3 for months in planned)
    assert {month for months in planned for month in months} == {
        *((2024, i) for i in range(1, 13)), *((2025, i) for i in range(1, 13)), (2026, 1)
    }


async def test_scheduled_priority_pass_uses_same_bound_for_download_and_organization(monkeypatch):
    from src.services.ingestion import runner
    run = AsyncMock()
    monkeypatch.setattr(runner, "run_surveillance", run)
    service = CrawlService()
    for turn, year in [(3, 2015), (7, 2016)]:
        task = SimpleNamespace(input_data={"scheduled_trigger": True, "source_revision_cycle": turn})
        await service._execute_priority_surveillance("kh", task=task, updater=SimpleNamespace(
            country_code="KH", full_history_start_year=2015), source="kh_camewarn_weekly",
            force=False, process=True, save_raw=True, fill_missing=False)
        options = run.call_args.kwargs["connector_options"]
        assert (options["start_year"], options["end_year"]) == (year, year)


def test_replaced_old_workbook_cells_survive_scheduled_organization(monkeypatch, tmp_path):
    from src.data.processors.sg import SGWeeklyUpdater
    from src.data.crawlers.sg import DEFAULT_SCOPE
    import io
    import openpyxl
    updater = SGWeeklyUpdater(output_csv=tmp_path / "out.csv")
    monkeypatch.setattr(sg, "read_artifact", lambda a: a.payload)
    payload = (FIXTURES / "SG/2024.xlsx").read_bytes()
    artifact = SimpleNamespace(kind="cda_xlsx", source_url="https://example.test/annual.xlsx",
                               metadata_={"year": 2024}, payload=payload)
    def fetch_first():
        result = sg.organize([artifact], updater=updater, source=DEFAULT_SCOPE, revision_cycle=0)
        return next(row for row in result.rows if row["EpiWeek"] == "2024-W01" and row["SourceDiseaseCode"] == "cholera")
    old = fetch_first()
    book = openpyxl.load_workbook(io.BytesIO(payload))
    sheet = book.active
    week = next(row[0].row for row in sheet.iter_rows(min_row=3) if row[0].value == 1)
    column = next(cell.column for cell in sheet[2] if str(cell.value).strip().lower() == "cholera")
    cell = sheet.cell(week, column)
    cell.value = int(old["Cases"]) + 3
    changed = io.BytesIO()
    book.save(changed)
    artifact.payload = changed.getvalue()
    new = fetch_first()
    assert new["SourceURL"] == old["SourceURL"]
    assert int(new["Cases"]) == int(old["Cases"]) + 3


@pytest.mark.parametrize("country", ["BR", "KR", "CH"])
async def test_partial_source_replaces_old_cases_and_recovery_only_fills_gaps(country, monkeypatch):
    from src.data.processors.br import BRMonthlyUpdater
    from src.data.processors.ch import CHMonthlyUpdater
    from src.data.processors.kr import KRMonthlyUpdater
    from src.services.ingestion.snapshot_merge import merge_snapshot_rows
    from tests.contract.legacy_records import fixture_mapping, import_records, records_database, stored_records

    updater = {"BR": BRMonthlyUpdater, "KR": KRMonthlyUpdater, "CH": CHMonthlyUpdater}[country]()
    fixture_mapping(monkeypatch, updater, {"*": {"Pertussis": 17, "Cholera": 18}})
    pertussis = {"Date": "2024-01-01", "Geography": country, "RawDiseaseLabel": "Pertussis", "Cases": "5"}
    cholera = {**pertussis, "RawDiseaseLabel": "Cholera", "Cases": "7"}
    corrected = {**pertussis, "Cases": "0"}
    mixed, _ = merge_snapshot_rows([corrected], [pertussis, cholera])
    assert mixed == [corrected, {**cholera, "SourceFreshness": "cache_fallback"}]
    cache_only, _ = merge_snapshot_rows([], [pertussis, cholera])
    async with records_database({country: 1}) as sessions:
        await import_records(sessions, updater, [pertussis])
        await import_records(sessions, updater, mixed)
        await import_records(sessions, updater, cache_only)
        assert {r["disease_id"]: r["cases"] for r in await stored_records(sessions)} == {17: 0, 18: 7}
