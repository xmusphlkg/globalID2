"""Switzerland FOPH IDD updater.

IDD case series are public API snapshots and can be revised after publication.
The updater therefore treats every fetched row as authoritative for its
``(time, disease, country)`` key and upserts it into ``disease_records``.
"""

from __future__ import annotations

import csv
import json
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from src.services.ingestion.snapshot_merge import merge_snapshot_rows
from src.core import get_logger
from src.data.processors.mapping_lookup import (
    load_country_mapping_dict,
    normalize_mapping_key,
)
from src.core.country_library import get_country_bootstrap_config
from src.data.crawlers.ch import (
    DEFAULT_HISTORY_START_YEAR,
    DEFAULT_SOURCE_NAME,
    CHFetchSummary,
    SwitzerlandIDDCrawler,
    idd_geography_key,
    parse_idd_period,
)

logger = get_logger(__name__)

MAPPING_SOURCE_ID = "SRC_CH_FOPH_IDD"

ROOT = Path(__file__).resolve().parents[3]
DEFAULT_OUTPUT_CSV = ROOT / "data/current/ch/switzerland_idd_cases.csv"


@dataclass
class CHUpdateFetchResult:
    rows: List[Dict[str, str]]
    source_latest_date: Optional[date]
    source_csv: Path
    script_logs: List[str]
    version: Optional[str] = None
    source_audit: List[dict] = field(default_factory=list)


@dataclass
class CHUpdateImportResult:
    inserted_or_updated: int
    skipped_unmapped: int
    db_latest_date: Optional[date]
    source_latest_date: Optional[date]
    imported_new_data: bool


def _norm_text(value: object) -> str:
    if value is None:
        return ""
    return " ".join(str(value).replace("\ufeff", "").split()).strip()


def _parse_int(value: object) -> Optional[int]:
    text = _norm_text(value).replace(",", "")
    if not text or text in {"-", "—", "N/A", "na", "null", "None"}:
        return None
    try:
        return int(float(text))
    except ValueError:
        return None


def _parse_date(row: Dict[str, str]) -> Optional[date]:
    date_text = _norm_text(row.get("Date"))
    if date_text:
        try:
            return datetime.strptime(date_text, "%Y-%m-%d").date()
        except ValueError:
            pass
    return parse_idd_period(row.get("PeriodValue"), _norm_text(row.get("PeriodType")))


class CHMonthlyUpdater:
    """Read Switzerland FOPH IDD national rows and import them."""

    series_registered_rows_only = True
    series_geography_from_rows = True
    series_country_code = "CH"

    def __init__(
        self,
        *,
        country_code: str = "CH",
        source_name: str = DEFAULT_SOURCE_NAME,
        output_csv: Path = DEFAULT_OUTPUT_CSV,
    ) -> None:
        self.country_code = country_code.upper()
        if self.country_code != "CH" and not self.country_code.startswith("CH-"):
            raise ValueError(f"Unsupported Switzerland subdivision code: {self.country_code}")
        self.source_name = source_name
        self.is_subdivision = self.country_code.startswith("CH-")
        self.canton_code = self.country_code.split("-", 1)[1] if self.is_subdivision else None
        self.output_csv = Path(output_csv) if not self.is_subdivision else (
            Path(output_csv).parent / "subdivisions" / f"{self.country_code.lower()}_idd_annual.csv"
        )
        cfg = get_country_bootstrap_config("CH")
        crawler_cfg = cfg.get("crawler_config", {}) if isinstance(cfg, dict) else {}
        self.full_history_start_year = int(
            crawler_cfg.get("full_history_start_year") or DEFAULT_HISTORY_START_YEAR
        )
        self.refresh_recent_months = int(crawler_cfg.get("refresh_recent_months") or 6)

    def history_months(
        self,
        *,
        start_year: Optional[int] = None,
        end_date: Optional[date] = None,
    ) -> List[Tuple[int, int]]:
        upper = end_date or datetime.now().date()
        start = int(start_year or self.full_history_start_year)
        months: List[Tuple[int, int]] = []
        for year in range(start, upper.year + 1):
            last_month = 12 if year < upper.year else upper.month
            for month in range(1, last_month + 1):
                months.append((year, month))
        return months

    @staticmethod
    def _filter_rows_for_months(
        rows: List[Dict[str, str]],
        months: List[Tuple[int, int]],
    ) -> List[Dict[str, str]]:
        requested = set(months)
        return [
            row
            for row in rows
            if (parsed := _parse_date(row)) is not None
            and (parsed.year, parsed.month) in requested
        ]

    @staticmethod
    def _filter_rows_for_years(
        rows: List[Dict[str, str]], years: Set[int]
    ) -> List[Dict[str, str]]:
        return [row for row in rows if (parsed := _parse_date(row)) is not None and parsed.year in years]

    def refresh_source(
        self,
        *,
        source: str = "foph_idd",
        run_external: bool = False,
        force: bool = False,
        months: Optional[List[Tuple[int, int]]] = None,
        history: bool = False,
        start_year: Optional[int] = None,
        save_raw: bool = False,
        raw_dir: Optional[Path] = None,
    ) -> CHUpdateFetchResult:
        """Fetch Switzerland FOPH IDD data and prepare import rows."""
        logs: List[str] = []
        actual_raw_dir = (
            Path(raw_dir) if raw_dir is not None else ROOT / "data/raw" / self.country_code.lower()
        )

        prior_rows: List[Dict[str, str]] = []
        if self.output_csv.exists():
            try:
                prior_rows = self._load_rows(self.output_csv)
                logs.append(f"[cache] loaded {len(prior_rows)} rows from existing CSV")
            except Exception as exc:
                logs.append(f"[cache] unable to read existing CSV: {type(exc).__name__}: {exc}")

        crawler = SwitzerlandIDDCrawler(save_raw=save_raw, raw_dir=actual_raw_dir)
        live_rows: List[Dict[str, str]] = []
        live_error: Optional[Exception] = None
        version: Optional[str] = None
        try:
            if self.is_subdivision:
                requested_years = {year for year, _month in (months or [])}
                if not requested_years and not (history or force):
                    current_year = datetime.now(timezone.utc).year
                    requested_years = {current_year - 1, current_year}
                fetch_summary = crawler.crawl_canton(
                    self.output_csv,
                    canton_code=self.canton_code or "",
                    history=history or force,
                    years=None if history or force or not requested_years else requested_years,
                    start_year=start_year or self.full_history_start_year,
                )
            else:
                fetch_summary = crawler.crawl_national(
                    self.output_csv,
                    history=history or force,
                    months=months,
                    start_year=start_year,
                )
            version = fetch_summary.version
            logs.append(
                f"[crawler] prepared {fetch_summary.row_count} rows; "
                f"series={fetch_summary.series_fetched}; latest={fetch_summary.latest_date}; "
                f"version={fetch_summary.version}"
            )
            if save_raw:
                logs.append(f"[crawler] raw JSON archived under {actual_raw_dir}")
            loaded_live_rows = self._load_rows(self.output_csv)
            if months is not None and self.is_subdivision:
                live_rows = self._filter_rows_for_years(loaded_live_rows, {year for year, _ in months})
            elif months is not None:
                live_rows = self._filter_rows_for_months(loaded_live_rows, months)
            else:
                live_rows = loaded_live_rows
        except Exception as exc:
            live_error = exc
            logs.append(f"[crawler] live fetch failed: {type(exc).__name__}: {exc}")

        prior_candidate: List[Dict[str, str]] = []
        if prior_rows:
            if months is not None and self.is_subdivision:
                prior_candidate = self._filter_rows_for_years(prior_rows, {year for year, _ in months})
            elif months is not None:
                prior_candidate = self._filter_rows_for_months(prior_rows, months)
            else:
                prior_candidate = prior_rows

        rows, audit = merge_snapshot_rows(live_rows, prior_candidate, dimensions=("PeriodType", "PeriodValue", "GeographyKey", "Group"))
        if not rows:
            if live_error is not None:
                raise live_error
            raise RuntimeError("CH IDD crawler produced no usable rows")
        if not live_rows:
            logs.append(f"[recovery] using previous CSV snapshot with {len(rows)} rows")

        return CHUpdateFetchResult(
            rows=rows,
            source_latest_date=self._latest_row_date(rows),
            source_csv=self.output_csv,
            script_logs=logs,
            source_audit=[audit],
            version=version,
        )

    def _load_rows(self, csv_path: Path) -> List[Dict[str, str]]:
        if not csv_path.exists():
            raise FileNotFoundError(
                f"CH crawler output not found: {csv_path}. Please run the CH crawler first."
            )

        rows: List[Dict[str, str]] = []
        today = datetime.now(timezone.utc).date()
        with csv_path.open("r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            for row in reader:
                disease = _norm_text(row.get("Disease") or row.get("RawDiseaseLabel"))
                report_date = _parse_date(row)
                cases = _parse_int(row.get("Cases"))
                if not disease or report_date is None or cases is None:
                    continue

                data_complete = _norm_text(row.get("DataComplete"))
                explicitly_incomplete = data_complete.casefold() in {
                    "false", "0", "no"
                }
                open_month_without_completion = (
                    _norm_text(row.get("PeriodType")).casefold() == "month"
                    and (report_date.year, report_date.month)
                    == (today.year, today.month)
                    and data_complete.casefold() not in {"true", "1", "yes"}
                )
                is_provisional = explicitly_incomplete or open_month_without_completion
                rows.append(
                    {
                        "Date": report_date.isoformat(),
                        "RawDiseaseLabel": disease,
                        "DiseaseCode": _norm_text(row.get("DiseaseCode")),
                        "Year": str(report_date.year),
                        "Month": str(report_date.month),
                        "ISOWeek": _norm_text(row.get("ISOWeek")),
                        "PeriodType": _norm_text(row.get("PeriodType")),
                        "PeriodValue": _norm_text(row.get("PeriodValue")),
                        "Cases": str(max(0, cases)),
                        "Geography": _norm_text(row.get("Geography")),
                        "GeographyKey": idd_geography_key(
                            _norm_text(row.get("Geography")),
                            explicit=_norm_text(row.get("GeographyKey")),
                        ),
                        "Geocode": _norm_text(row.get("Geocode")),
                        "ReportingArea": _norm_text(row.get("ReportingArea")),
                        "ParentCountryCode": (
                            "" if _norm_text(row.get("Geography")).upper() == "CHFL"
                            else _norm_text(row.get("ParentCountryCode")) or "CH"
                        ),
                        "LocationType": (
                            "country_group" if _norm_text(row.get("Geography")).upper() == "CHFL"
                            else _norm_text(row.get("LocationType")) or "country"
                        ),
                        "Group": _norm_text(row.get("Group")),
                        "DataComplete": data_complete,
                        "Trend": _norm_text(row.get("Trend")),
                        "SourceDate": _norm_text(row.get("SourceDate")),
                        "Version": _norm_text(row.get("Version")),
                        "Source": _norm_text(row.get("Source")) or self.source_name,
                        "SourceURL": _norm_text(row.get("SourceURL")),
                        "DatasetStatus": (
                            "provisional" if is_provisional else "closed_revisable"
                        ),
                        "IsProvisional": "true" if is_provisional else "false",
                    }
                )

        rows.sort(key=lambda r: (r["Date"], r["RawDiseaseLabel"], r["PeriodType"]))
        return rows

    @staticmethod
    def _latest_row_date(rows: List[Dict[str, str]]) -> Optional[date]:
        latest: Optional[date] = None
        for row in rows:
            parsed = _parse_date(row)
            if parsed is not None and (latest is None or parsed > latest):
                latest = parsed
        return latest

    async def get_db_latest_date(self, db: AsyncSession) -> Optional[date]:
        result = await db.execute(
            text(
                """
                SELECT MAX(dr.time)
                FROM disease_records dr
                JOIN countries c ON c.id = dr.country_id
                WHERE c.code = :code
                """
            ),
            {"code": self.country_code},
        )
        max_time = result.scalar()
        if max_time is None:
            return None
        return max_time.date()

    async def get_db_months(self, db: AsyncSession) -> Set[Tuple[int, int]]:
        result = await db.execute(
            text(
                """
                SELECT DISTINCT
                    EXTRACT(YEAR  FROM dr.time)::int AS yr,
                    EXTRACT(MONTH FROM dr.time)::int AS mo
                FROM disease_records dr
                JOIN countries c ON c.id = dr.country_id
                WHERE c.code = :code
                """
            ),
            {"code": self.country_code},
        )
        return {(int(row[0]), int(row[1])) for row in result.fetchall()}

    async def _get_country_id(self, db: AsyncSession) -> int:
        result = await db.execute(
            text("SELECT id FROM countries WHERE code = :code"),
            {"code": self.country_code},
        )
        row = result.fetchone()
        if row is None:
            raise ValueError(f"Country not found in database: {self.country_code}")
        return int(row[0])

    async def _load_mapping_dict(self, db: AsyncSession) -> Dict[str, int]:
        return await load_country_mapping_dict(
            db, self.country_code, source_id=MAPPING_SOURCE_ID
        )

    async def import_rows(
        self,
        db: AsyncSession,
        rows: List[Dict[str, str]],
        *,
        db_latest_date: Optional[date],
        source_latest_date: Optional[date],
        force: bool = False,
    ) -> CHUpdateImportResult:
        """Upsert Switzerland FOPH IDD rows into ``disease_records``."""
        if self.is_subdivision:
            # Subnational rows are persisted by CrawlService's source-series
            # store with their ISO geography key; they do not map to the
            # national legacy disease_records table.
            return CHUpdateImportResult(0, 0, db_latest_date, source_latest_date, False)
        # The legacy table has only a CH country foreign key. Combined CHFL
        # rows must remain in the source-series store at their own geography.
        rows = [row for row in rows if _norm_text(row.get("Geography")).upper() == "CH"]
        if not rows:
            return CHUpdateImportResult(0, 0, db_latest_date, source_latest_date, False)

        country_id = await self._get_country_id(db)
        mapping_dict = await self._load_mapping_dict(db)

        grouped: Dict[Tuple[datetime, int, int], Dict[str, object]] = {}
        skipped_unmapped = 0

        for row in rows:
            parsed_date = _parse_date(row)
            if parsed_date is None:
                continue
            day = datetime.combine(parsed_date, datetime.min.time()).replace(tzinfo=timezone.utc)

            label = _norm_text(row.get("RawDiseaseLabel", ""))
            code = _norm_text(row.get("DiseaseCode", ""))
            disease_id = mapping_dict.get(
                normalize_mapping_key(label)
            ) or mapping_dict.get(normalize_mapping_key(code))
            if disease_id is None:
                skipped_unmapped += 1
                continue

            cases = _parse_int(row.get("Cases")) or 0
            key = (day, disease_id, country_id)
            bucket = grouped.setdefault(
                key,
                {
                    "time": day,
                    "disease_id": disease_id,
                    "country_id": country_id,
                    "cases": 0,
                    "deaths": None,
                    "data_source": row.get("Source", self.source_name),
                    "raw_disease_labels": [],
                    "disease_codes": [],
                    "period_types": [],
                    "period_values": [],
                    "geographies": [],
                    "source_dates": [],
                    "versions": [],
                    "source_urls": [],
                    "raw_rows": [],
                },
            )
            bucket["cases"] = int(bucket["cases"]) + max(0, cases)
            for value, bucket_key in (
                (label, "raw_disease_labels"),
                (code, "disease_codes"),
                (_norm_text(row.get("PeriodType")), "period_types"),
                (_norm_text(row.get("PeriodValue")), "period_values"),
                (_norm_text(row.get("Geography")), "geographies"),
                (_norm_text(row.get("SourceDate")), "source_dates"),
                (_norm_text(row.get("Version")), "versions"),
                (_norm_text(row.get("SourceURL")), "source_urls"),
            ):
                if value and value not in bucket[bucket_key]:
                    bucket[bucket_key].append(value)
            bucket["raw_rows"].append(row)

        upsert_rows: List[Dict[str, object]] = []
        for bucket in grouped.values():
            metadata_obj = {
                "raw_disease_labels": bucket["raw_disease_labels"],
                "disease_codes": bucket["disease_codes"],
                "period_types": bucket["period_types"],
                "period_values": bucket["period_values"],
                "geographies": bucket["geographies"],
                "source_dates": bucket["source_dates"],
                "versions": bucket["versions"],
                "source_urls": bucket["source_urls"],
                "death_reporting": "not_provided_by_source",
                "death_reporting_note": "Swiss IDD extract used here reports cases, not death counts.",
            }
            upsert_rows.append(
                {
                    "time": bucket["time"],
                    "disease_id": bucket["disease_id"],
                    "country_id": bucket["country_id"],
                    "cases": bucket["cases"],
                    "deaths": bucket["deaths"],
                    "data_source": bucket["data_source"],
                    "metadata": json.dumps(metadata_obj, ensure_ascii=False),
                    "raw_data": json.dumps(bucket["raw_rows"], ensure_ascii=False),
                    "allow_overwrite": all(
                        row.get("SourceFreshness") != "cache_fallback" for row in bucket["raw_rows"]
                    ),
                }
            )

        imported = 0
        if upsert_rows:
            result = await db.execute(
                text(
                    """
                    INSERT INTO disease_records (
                        time, disease_id, country_id, cases, deaths,
                        data_source, metadata, raw_data,
                        new_cases, new_deaths, recoveries, active_cases, new_recoveries
                    ) VALUES (
                        :time, :disease_id, :country_id, :cases, :deaths,
                        :data_source, :metadata, :raw_data,
                        0, 0, 0, 0, 0
                    )
                    ON CONFLICT (time, disease_id, country_id) DO UPDATE SET
                        cases = EXCLUDED.cases,
                        deaths = EXCLUDED.deaths,
                        data_source = EXCLUDED.data_source,
                        metadata = EXCLUDED.metadata,
                        raw_data = EXCLUDED.raw_data
                    WHERE :allow_overwrite
                    """
                ),
                upsert_rows,
            )

            rowcount = getattr(result, "rowcount", None)
            imported = rowcount if isinstance(rowcount, int) and rowcount >= 0 else len(upsert_rows)
        logger.info(
            "CH IDD import complete: upserted {} rows, skipped_unmapped {}",
            imported,
            skipped_unmapped,
        )
        return CHUpdateImportResult(
            inserted_or_updated=imported,
            skipped_unmapped=skipped_unmapped,
            db_latest_date=db_latest_date,
            source_latest_date=source_latest_date,
            imported_new_data=imported > 0,
        )
