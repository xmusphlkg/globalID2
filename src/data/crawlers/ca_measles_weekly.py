"""PHAC national weekly measles cases by epidemiological week of rash onset."""

import csv
from datetime import date, timedelta
import io
import re


DEFAULT_SCOPE = "ca_phac_measles_weekly"
ONTOLOGY_SOURCE_ID = "SRC_CA_PHAC_MEASLES"
SERIES_ID = "SER_CA_PHAC_MEASLES_RASH_ONSET_WEEKLY"
SOURCE_CODE = "measles_rash_onset"
RAW_LABEL = "Measles cases by epidemiological week of rash onset"
DEFINITION_VERSION = "ca_phac_measles_onset_weekly_v1"

LANDING_URL = "https://health-infobase.canada.ca/measles-rubella/"
SCRIPT_URL = "https://health-infobase.canada.ca/src/js/measles-rubella/data-loader.js"
DATA_URL = "https://health-infobase.canada.ca/src/data/measles-rubella/figure2A-EpiCurvePT.csv"
METADATA_URL = "https://health-infobase.canada.ca/src/data/measles-rubella/global_variables.csv"
WEEK_FIELD = "Epidemiological week of rash onset"
CANADA_FIELD = "01: Canada"
CLASSIFICATION = "Confirmed cases and probable cases reported at provincial/territorial discretion"
ONSET_DEFINITION = (
    "Rash onset, or the earliest available symptom onset, specimen collection, public health "
    "investigation, local notification or PHAC notification date when rash onset is unavailable"
)
RELEASE_FIELDS = {
    "report_year", "report_week", "week_start", "week_end", "measles_annual_total",
    "measles_annual_confirm", "measles_annual_probable",
}


def _reader(payload):
    reader = csv.DictReader(io.StringIO(payload.decode("utf-8-sig"), newline=""), strict=True)
    if not reader.fieldnames or len(set(reader.fieldnames)) != len(reader.fieldnames):
        raise ValueError("Missing or duplicate PHAC CSV headers")
    return reader


def _count(value):
    if value is None or not re.fullmatch(r"[0-9]+", value):
        raise ValueError(f"Invalid PHAC nonnegative integer: {value!r}")
    return int(value)


def _first_week(year):
    # PHAC starts weeks on Sunday. Week one contains January 4.
    jan_four = date(year, 1, 4)
    return jan_four - timedelta(days=(jan_four.weekday() + 1) % 7)


def _release(metadata):
    reader = _reader(metadata)
    if not {"Variable name", "Value"}.issubset(reader.fieldnames):
        raise ValueError("PHAC release-variable CSV schema changed")
    values = {}
    for raw in reader:
        name = raw["Variable name"]
        if name in RELEASE_FIELDS:
            if name in values or None in raw:
                raise ValueError("Duplicate or malformed PHAC release variable")
            values[name] = raw["Value"]
    if values.keys() != RELEASE_FIELDS:
        raise ValueError("Incomplete PHAC measles release metadata")
    year = _count(values["report_year"])
    week = _count(values["report_week"])
    start = date.fromisoformat(values["week_start"])
    end = date.fromisoformat(values["week_end"])
    if (not 1 <= week <= 53 or start != _first_week(year) + timedelta(weeks=week - 1)
            or start >= _first_week(year + 1) or end != start + timedelta(days=6)):
        raise ValueError("PHAC report year/week and published date interval conflict")
    confirmed = _count(values["measles_annual_confirm"])
    probable = _count(values["measles_annual_probable"])
    if _count(values["measles_annual_total"]) != confirmed + probable:
        raise ValueError("PHAC classified counts do not reconcile with the national release total")
    return year, week, end, confirmed, probable


def parse_weekly(data: bytes, metadata: bytes):
    """Parse the two captured PHAC CSVs from the same weekly release."""
    year, last_week, report_end, confirmed, probable = _release(metadata)
    curve = _reader(data)
    if not {WEEK_FIELD, CANADA_FIELD}.issubset(curve.fieldnames):
        raise ValueError("PHAC rash-onset curve lacks the national column or week header")
    provinces = [name for name in curve.fieldnames if name not in {WEEK_FIELD, CANADA_FIELD}]
    if not provinces or not all(re.fullmatch(r"[0-9]{2}: .+", name) for name in provinces):
        raise ValueError("PHAC epi curve lacks recognized geographic columns")

    rows, weeks, summary_total = [], set(), None
    future_weeks = 0
    for index, raw in enumerate(curve, start=1):
        if None in raw or None in raw.values():
            raise ValueError("PHAC measles curve row width changed")
        week_text = raw[WEEK_FIELD]
        if week_text == "TOTAL":
            if summary_total is not None:
                raise ValueError("Multiple national totals in PHAC curve")
            summary_total = _count(raw[CANADA_FIELD])
            continue
        week = _count(week_text)
        if not 1 <= week <= 53 or week in weeks:
            raise ValueError("Invalid or duplicate PHAC curve week")
        weeks.add(week)
        has_provincial_data = any(raw[name] != "" for name in provinces)
        if week > last_week:
            if raw[CANADA_FIELD] not in {"", "0"} or has_provincial_data:
                raise ValueError("PHAC curve contains observations after the release cutoff")
            future_weeks += 1
            continue
        if not has_provincial_data:
            raise ValueError("Unpublished PHAC placeholder inside the report interval")
        cases = _count(raw[CANADA_FIELD])
        end = report_end - timedelta(weeks=last_week - week)
        rows.append({
            "Date": end.isoformat(), "Year": str(end.year), "Month": str(end.month),
            "PeriodStart": (end - timedelta(days=6)).isoformat(), "PeriodEnd": end.isoformat(),
            "SourceYear": str(year), "SourceWeek": str(week), "Calendar": "PHAC_source_epiweek",
            "SourceReportYear": str(year), "SourceReportWeek": str(last_week),
            "SourceReportDate": report_end.isoformat(), "TimeBasis": "source_week_ending_saturday",
            "Frequency": "weekly", "PeriodType": "weekly", "Measure": "case_notifications",
            "Unit": "count", "ReportingBasis": "rash_onset", "PopulationScope": "national",
            "Source": "Canada PHAC Measles and Rubella Weekly Monitoring Report",
            "SourceDiseaseCode": SOURCE_CODE, "RawDiseaseLabel": RAW_LABEL, "SourceSeriesID": SERIES_ID,
            "DiseaseCode": "__source_native__", "Cases": str(cases), "SourceReportedValue": raw[CANADA_FIELD],
            "MissingValueStatus": "reported", "CaseClassification": CLASSIFICATION,
            "OnsetDefinition": ONSET_DEFINITION, "DefinitionVersion": DEFINITION_VERSION,
            "Geography": "Canada", "GeographyKey": "country:CA:national",
            "SourceGeography": CANADA_FIELD, "SourceURL": DATA_URL, "SourceMetadataURL": METADATA_URL,
            "SourceRecordIndex": index, "IsProvisional": "true", "DatasetStatus": "reported_revisable",
            "RevisionSemantics": "authoritative_revision", "AuthoritativeRevision": "true",
            "AggregationPolicy": "non_additive", "PublicReleaseEnabled": "false",
        })
    if len(rows) != last_week:
        raise ValueError("Incomplete PHAC national onset-week curve")
    if sum(int(row["Cases"]) for row in rows) != summary_total or summary_total != confirmed + probable:
        raise ValueError("PHAC weekly counts do not reconcile with curve and release totals")
    rows.sort(key=lambda row: row["Date"])
    return rows, {
        "status": "validated", "coverage_complete": True,
        "coverage_definition": "Published year-to-date national measles rash-onset weeks in this release",
        "report_year": year, "report_week": last_week, "as_of": report_end.isoformat(),
        "period_start": rows[0]["PeriodStart"], "period_end": report_end.isoformat(),
        "source_records": len(weeks) + 1, "observations": len(rows), "numeric_observations": len(rows),
        "excluded_future_weeks": future_weeks, "confirmed": confirmed, "probable": probable,
        "national_total": summary_total, "classification": CLASSIFICATION, "onset_definition": ONSET_DEFINITION,
    }
