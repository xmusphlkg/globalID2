"""Latest complete MMWR-year counts for the selected national CDC series."""

from datetime import date, timedelta
from functools import lru_cache

from src.data.processors.us import (
    NNDSS_US_RESIDENTS_REPORTING_AREA,
    _canonical_nndss_reporting_area,
    _mmwr_week_end_date,
)
from src.services.disease_series_policy import is_case_count_series


@lru_cache(maxsize=128)
def _year_bounds(year: int) -> tuple[date, date, int]:
    start = _mmwr_week_end_date(year, 1) - timedelta(days=6)
    end = _mmwr_week_end_date(year + 1, 1) - timedelta(days=6)
    return start, end, (end - start).days // 7


def annual_case_totals(rows: list[dict], selected_series_codes: list[str]) -> list[dict]:
    """Select by report date, including later downward revisions.

    Cumulative values from different surveillance definitions cannot be added.
    Only the published curve's unambiguous source can supply its annual value.
    """
    if len(selected_series_codes) != 1:
        return []
    latest = {}
    for row in rows:
        raw = row.get("nndss_year_end")
        if not raw or row.get("source_system") != "SRC_US_NNDSS":
            continue
        if (row.get("series_code") != selected_series_codes[0]
                or row.get("dimension_key") != "all"
                or row.get("geography_key") != "country:US:national"
                or not is_case_count_series(row)
                or _canonical_nndss_reporting_area(raw.get("ReportingArea")) != NNDSS_US_RESIDENTS_REPORTING_AREA):
            continue
        try:
            year, week = int(raw["MMWRYear"]), int(raw["MMWRWeek"])
        except (KeyError, ValueError, TypeError):
            continue
        if not 1900 <= year <= 9998 or not 52 <= week <= _year_bounds(year)[2]:
            continue
        report_date = _mmwr_week_end_date(year, week).isoformat()
        for target, field in ((year, "CumulativeYTDCurrentYear"), (year - 1, "CumulativeYTDPreviousYear")):
            start, end, final_week = _year_bounds(target)
            if week < final_week or (target in latest and latest[target]["as_of"] > report_date):
                continue
            value = str(raw[field]).strip() if raw.get(field) is not None else ""
            flag = raw.get(field + "Flag")
            if flag in {"U", "N", "NN", "NC", "NP"}:
                # A newer explicitly unavailable cell supersedes the older count.
                cases = None
            elif value.isdecimal():
                cases = int(value)
            elif value in ("", "-") and flag == "-":
                cases = 0
            else:
                continue
            latest[target] = {"year": target, "cases": cases, "as_of": report_date,
                              "start": start.isoformat(), "end_exclusive": end.isoformat()}
    return [latest[year] for year in sorted(latest)]
