"""Official archive discovery, PHAC cross-year weeks and revision precedence."""
import csv
from datetime import date
import io
import json
from types import SimpleNamespace

import pytest

from src.data.crawlers import ca_respiratory_weekly as ca
from src.services.ingestion.countries import ca_respiratory_archive as archive


def one_week(*, end="2026-01-03", year="2025", week="53"):
    row = {"region": "Canada", "province": "Canada", "week": week,
           "weekorder": "1", "year": year, "date": end, "virus": "Influenza",
           "tests": "10", "detections": "1", "percentpositive": "10"}
    stream = io.StringIO()
    writer = csv.DictWriter(stream, fieldnames=list(row))
    writer.writeheader()
    writer.writerow(row)
    return stream.getvalue().encode()


def test_phac_week_53_crosses_calendar_year_without_changing_source_identity():
    rows, _ = ca.parse_csv(one_week(), as_of=date(2026, 1, 4))
    assert len(rows) == 3
    assert {(r["SourceYear"], r["SourceWeek"], r["PeriodStart"], r["PeriodEnd"])
            for r in rows} == {("2025", "53", "2025-12-28", "2026-01-03")}
    with pytest.raises(ValueError, match="year/week"):
        ca.parse_csv(one_week(year="2026"), as_of=date(2026, 1, 4))


def test_catalogue_filters_products_and_refuses_duplicate_or_unversioned_paths():
    report = {"prod": "CRVSR", "lang": "en", "date": "2026-01-08", "path": "/crvsr/2026-01-08/"}
    assert archive.reports(json.dumps([report, {**report, "lang": "fr"}]).encode()) == {
        "2026-01-08": archive.ARCHIVE_URL + "crvsr/2026-01-08/index.html"}
    for items in ([report, report], [{**report, "path": "/another/"}], []):
        with pytest.raises(ValueError):
            archive.reports(json.dumps(items).encode())


def test_archive_binding_uses_actual_dated_script_and_active_csv_call():
    published = "2026-01-08"
    script_path = f"/src/js/respiratory-virus-surveillance/archive/{published}/rvdss-figure1.js"
    page = f'<script src="{script_path}"></script>'.encode()
    assert archive.script_url(page, archive.ARCHIVE_URL, published) == archive.ORIGIN + script_path
    with pytest.raises(ValueError):
        archive.script_url(page, archive.ARCHIVE_URL, "2026-01-09")
    path = f"/src/data/respiratory-virus-detections/archive/{published}/RVD_WeeklyData.csv"
    assert archive.csv_url(f'data.push(d3.csv("{path}"))'.encode(), published) == archive.ORIGIN + path
    with pytest.raises(ValueError):
        archive.csv_url(f'// d3.csv("{path}")'.encode(), published)
    lab = b'<a href="laboratory.html">Laboratory data</a>'
    assert archive.laboratory_url(lab, archive.ARCHIVE_URL + "crvsr/2026-01-08/index.html") == (
        archive.ARCHIVE_URL + "crvsr/2026-01-08/laboratory.html")
    with pytest.raises(ValueError):
        archive.laboratory_url(b'<a href="https://elsewhere.example/laboratory.html">Lab</a>', archive.ARCHIVE_URL)


def test_archive_organization_replays_catalogued_sources_and_original_provenance(monkeypatch):
    published = "2026-01-08"
    report = {"prod": "CRVSR", "lang": "en", "date": published, "path": f"/crvsr/{published}/"}
    page_url = archive.reports(json.dumps([report]).encode())[published]
    script_url = archive.ORIGIN + f"/src/js/respiratory-virus-surveillance/archive/{published}/rvdss-figure1.js"
    data_path = f"/src/data/respiratory-virus-detections/archive/{published}/RVD_WeeklyData.csv"
    contents = [
        ("phac_archive_listing", None, archive.ARCHIVE_URL, b'$.getJSON("/src/data/covidLive/ArchiveDataNew.json")'),
        ("phac_archive_catalog", None, archive.CATALOG_URL, json.dumps([report]).encode()),
        ("phac_archive_page", published, page_url, f'<script src="{script_url}"></script>'.encode()),
        ("phac_archive_script", published, script_url, f'd3.csv("{data_path}")'.encode()),
        ("phac_archive_csv", published, archive.ORIGIN + data_path, one_week()),
    ]
    arts = [SimpleNamespace(metadata_={"endpoint": endpoint, "archive_date": version,
                                       "retrieved_at": "2026-02-01T00:00:00+00:00"},
                            source_url=url, sha256="fixture-hash", payload=body)
            for endpoint, version, url, body in contents]
    monkeypatch.setattr(archive, "read_artifact", lambda a: a.payload)
    batches, audit = archive.organize(arts, as_of=date(2026, 2, 1))
    assert audit[0]["observations"] == 3
    assert batches[0][0] == published
    assert batches[0][1][0]["DownloadURL"] == archive.ORIGIN + data_path
    assert batches[0][1][0]["ArchivedReportDate"] == published
    # A much later retrieval must not publish a snapshot's prefilled future week.
    arts[-1].payload = one_week(end="2026-01-10", year="2026", week="1")
    with pytest.raises(ValueError, match="no closed-week"):
        archive.organize(arts, as_of=date(2026, 2, 1))
    with pytest.raises(ValueError, match="Duplicate"):
        archive.organize([*arts, arts[-1]], as_of=date(2026, 2, 1))


def test_organizer_keeps_newest_source_revision_for_an_overlapping_week(monkeypatch):
    from pathlib import Path
    from src.data.processors.ca_respiratory_weekly import CARespiratoryWeeklyUpdater
    from src.services.ingestion.countries import ca_respiratory_weekly as connector

    fixture_dir = Path(__file__).parents[1] / "fixtures/ingestion/FREQUENCY_EXPANSION"
    items = [SimpleNamespace(metadata_={"endpoint": endpoint, "requested_url": url,
                                       "retrieved_at": "2026-11-17T00:00:00Z"},
                             source_url=url, sha256="current", payload=(fixture_dir / name).read_bytes())
             for endpoint, url, name in (("phac_landing", ca.LANDING_URL, "ca-landing.html"),
                                          ("phac_script", ca.SCRIPT_URL, "ca-binding.js"),
                                          ("phac_csv", ca.DATA_URL, "ca-weekly.csv"))]
    monkeypatch.setattr(connector, "read_artifact", lambda a: a.payload)
    rows, _ = ca.parse_csv(items[-1].payload, as_of=date(2026, 11, 17))
    earlier = {**rows[0], "Cases": "999", "RawSHA256": "earlier"}
    monkeypatch.setattr(archive, "organize", lambda *a, **k: ([("2026-11-16", [earlier])], [{}]))
    archived = SimpleNamespace(metadata_={"endpoint": "phac_archive_catalog", "retrieved_at": "2026-11-17T00:00:00Z"})
    result = connector.organize([*items, archived], updater=CARespiratoryWeeklyUpdater())
    by_code = {(r["Date"], r["SourceDiseaseCode"]): r for r in result.rows}
    selected = by_code[(earlier["Date"], earlier["SourceDiseaseCode"])]
    assert selected["Cases"] == rows[0]["Cases"]
    assert selected["RawSHA256"] == "current"
    assert result.source_audit["observations"] == 300
