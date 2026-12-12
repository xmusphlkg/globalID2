from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import requests

from scripts.configure_nz_dhb_automation import desired_jobs
from src.data.crawlers.nz import (
    DHB_CONTENTS_API_URL,
    DHB_JURISDICTIONS,
    DHB_TOTAL_CSV_MIRRORS,
    dhb_mirror_headers,
)
from src.services.ingestion.countries.nz_dhb import _fetch_verified_dhb_csv


def test_all_nz_annual_dhb_scopes_have_staggered_refresh_jobs() -> None:
    jobs = desired_jobs()

    assert len(jobs) == len(DHB_JURISDICTIONS) == 19
    assert {item["country_code"] for item in jobs.values()} == set(
        DHB_JURISDICTIONS.values()
    )
    assert len({item["daily_time"] for item in jobs.values()}) == 19
    assert all(
        item["source"] == "phf_dhb_annual"
        and item["enabled"]
        and item["process"]
        and item["timezone"] == "Pacific/Auckland"
        for item in jobs.values()
    )


def test_nz_dhb_mirror_fallback_requests_raw_github_and_reuses_fresh_cache(tmp_path) -> None:
    assert dhb_mirror_headers(DHB_CONTENTS_API_URL) == {"Accept": "application/vnd.github.raw"}
    valid_csv = (
        "Disease,Report Year,DHBName,Case Count,\"Case rate per 100,000\"\n"
        + "".join(f"Measles,2025,\"{name}\",1,1.0\n" for name in DHB_JURISDICTIONS)
    ).encode("utf-8")

    calls = []

    class FakeCrawler:
        def get(self, url, **kwargs):
            calls.append((url, kwargs))
            if url == DHB_TOTAL_CSV_MIRRORS[0]:
                raise requests.Timeout("raw.githubusercontent.com timed out")
            if url == DHB_TOTAL_CSV_MIRRORS[1]:
                return SimpleNamespace(content=b"<html>bad mirror</html>")
            return SimpleNamespace(content=valid_csv)

    now = datetime(2026, 12, 12, 1, 0, tzinfo=timezone.utc)
    payload1, url1 = _fetch_verified_dhb_csv(FakeCrawler(), cache_directory=tmp_path, now=now)
    assert payload1 == valid_csv
    assert url1 == DHB_CONTENTS_API_URL
    assert calls[-1][1].get("headers") == {"Accept": "application/vnd.github.raw"}
    assert len(calls) == 3

    # Subsequent DHB job within TTL reuses verified cached bytes without HTTP calls.
    payload2, url2 = _fetch_verified_dhb_csv(
        FakeCrawler(), cache_directory=tmp_path, now=now + timedelta(minutes=5)
    )
    assert payload2 == valid_csv
    assert url2 == DHB_CONTENTS_API_URL
    assert len(calls) == 3
