from datetime import date, timedelta

import pytest

from src.data.crawlers import ca_measles_weekly as phac


def release(*, year=2026, week=2, start="2026-01-11", confirmed=3, probable=1):
    end = date.fromisoformat(start) + timedelta(days=6)
    fields = {
        "report_year": year, "report_week": week, "week_start": start, "week_end": end,
        "measles_annual_confirm": confirmed, "measles_annual_probable": probable,
        "measles_annual_total": confirmed + probable,
    }
    return ("Full description,Variable name,Value\r\n" +
            "".join(f",{k},{v}\r\n" for k, v in fields.items())).encode()


def curve(rows):
    return ("Epidemiological week of rash onset,35: Ontario,01: Canada\r\n" +
            "".join(f"{week},{province},{national}\r\n" for week, province, national in rows)).encode()


@pytest.mark.parametrize("problem", [None, "wrong_script", "wrong_csv", "release_changed", "corrupt"])
async def test_collect_then_offline_replay(tmp_path, monkeypatch, problem):
    from pathlib import Path
    from types import SimpleNamespace
    from unittest.mock import Mock
    from scripts.collect_frequency_expansion_sources import LocalWriter
    from src.data.processors.ca_measles_weekly import CAMeaslesWeeklyUpdater
    from src.services.ingestion.countries import ca_measles_weekly as connector

    monkeypatch.chdir(tmp_path)
    writer = LocalWriter(Path("data/raw/test"))
    loader = "" if problem == "wrong_script" else phac.SCRIPT_URL
    script = b"""
        globalVariablesUrl: getDomain() + '/src/data/measles-rubella/global_variables.csv',
        figure2aDataUrl: getDomain() + '/src/data/measles-rubella/figure2A-EpiCurvePT.csv'
    """
    payloads = {
        "report": f'<script src="{loader}"></script>'.encode(),
        "loader": script.replace(b"figure2A-", b"another-") if problem == "wrong_csv" else script,
        "metadata": release(), "curve": curve(EXAMPLE),
        "metadata_after_curve": release(confirmed=0) if problem == "release_changed" else release(),
    }
    crawler = Mock()
    crawler.get.side_effect = [SimpleNamespace(status_code=200, url=url, content=payloads[key])
                               for key, url in connector.ENDPOINTS.items()]
    artifacts = await connector.collect(writer, crawler_type=lambda: crawler)
    if problem == "corrupt":
        Path(artifacts[3].relative_path).write_bytes(b"changed")
    if problem:
        with pytest.raises(ValueError):
            connector.organize(artifacts, updater=CAMeaslesWeeklyUpdater())
    else:
        result = connector.organize(artifacts, updater=CAMeaslesWeeklyUpdater())
        assert [r["Cases"] for r in result.rows] == ["4", "0"]
        assert result.rows[0]["RawSHA256"] == result.source_audit["artifacts_sha256"]["curve"]
        assert result.rows[0]["PublicReleaseEnabled"] == "false"
    assert crawler.get.call_count == len(connector.ENDPOINTS)


EXAMPLE = [(2, 0, 0), (1, 2, 4), (3, "", 0), ("TOTAL", 2, 4)]


def test_uses_national_values_and_excludes_future_zero_placeholders():
    rows, audit = phac.parse_weekly(curve(EXAMPLE), release())
    assert [(r["PeriodStart"], r["PeriodEnd"], r["Cases"]) for r in rows] == [
        ("2026-01-04", "2026-01-10", "4"), ("2026-01-11", "2026-01-17", "0"),
    ]
    assert all(r["SourceGeography"] == "01: Canada" and r["SourceSeriesID"] == phac.SERIES_ID for r in rows)
    assert audit["excluded_future_weeks"] == 1
    assert (audit["confirmed"], audit["probable"], audit["national_total"]) == (3, 1, 4)


def test_cross_year_week_53_and_new_report_year():
    annual_curve = [(w, 0, 0) for w in range(1, 54)] + [("TOTAL", 0, 0)]
    rows, audit = phac.parse_weekly(
        curve(annual_curve), release(year=2025, week=53, start="2025-12-28", confirmed=0, probable=0)
    )
    assert (rows[-1]["SourceYear"], rows[-1]["PeriodEnd"], audit["observations"]) == ("2025", "2026-01-03", 53)
    rows, _ = phac.parse_weekly(curve([(1, 2, 4), (2, "", 0), ("TOTAL", 2, 4)]),
                                release(week=1, start="2026-01-04"))
    assert rows[0]["PeriodStart"] == "2026-01-04"


@pytest.mark.parametrize("rows,error", [
    ([(1, 2, 4), ("TOTAL", 2, 4)], "Incomplete"),
    ([(1, 2, 4), (1, 0, 0), ("TOTAL", 2, 4)], "duplicate"),
    ([(1, 2, ""), (2, 0, 0), ("TOTAL", 2, 4)], "integer"),
    ([(1, 2, "S"), (2, 0, 0), ("TOTAL", 2, 4)], "integer"),
    ([(1, 2, 4), (2, "", 0), ("TOTAL", 2, 4)], "placeholder"),
    ([(1, 2, 4), (2, 0, 0), (3, 0, 0), ("TOTAL", 2, 4)], "cutoff"),
    ([(1, 2, 4), (2, 0, 0), ("TOTAL", 2, 5)], "reconcile"),
    ([(1, 2, 2), (2, 0, 0), ("TOTAL", 2, 2)], "reconcile"),
    ([(1, 2, 4), (2, 0, 0)], "reconcile"),
])
def test_rejects_ambiguous_or_mismatched_curves(rows, error):
    with pytest.raises(ValueError, match=error):
        phac.parse_weekly(curve(rows), release())


@pytest.mark.parametrize("metadata,error", [
    (release(start="2026-01-18"), "interval"),
    (release(week=53, start="2027-01-03"), "interval"),
    (release().replace(b"measles_annual_total,4", b"measles_annual_total,5"), "reconcile"),
    (release().replace(b"week_end", b"other_key"), "Incomplete"),
    (release() + b",report_year,2026\r\n", "Duplicate"),
])
def test_rejects_invalid_release_metadata(metadata, error):
    with pytest.raises(ValueError, match=error):
        phac.parse_weekly(curve(EXAMPLE), metadata)


def test_measles_has_a_national_weekly_series_and_its_own_explicit_route():
    from src.core.country_library import get_country_bootstrap_config
    from src.core.high_frequency_sources import high_frequency_source, preferred_source
    from src.data.storage.series_observation_store import SeriesObservationStore

    assert preferred_source("CA").scope == "ca_phac_respiratory_weekly"
    assert high_frequency_source("CA", phac.DEFAULT_SCOPE).source_id == phac.ONTOLOGY_SOURCE_ID
    policy = get_country_bootstrap_config("CA")["crawler_config"]["source_policies"][phac.DEFAULT_SCOPE]
    assert policy["public_release_enabled"] is False
    assert policy["supports_start_year"] is False
    rows, _ = phac.parse_weekly(curve(EXAMPLE), release())
    resolved = SeriesObservationStore().build_observations(rows, "CA", source_id=phac.ONTOLOGY_SOURCE_ID)
    assert [(o["series_code"], o["geography_key"], o["value"]) for o in resolved.observations] == [
        (phac.SERIES_ID, "country:CA:national", 4), (phac.SERIES_ID, "country:CA:national", 0)
    ]
