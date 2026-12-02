"""Brazil SINAN / DATASUS monthly updater.

The crawler aggregates annual SINAN DBC microdata to national monthly rows.
This updater keeps a local current CSV snapshot and upserts mapped rows into
``disease_records`` at the existing country/month/disease grain.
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

from src.core import get_logger
from src.core.country_library import get_country_bootstrap_config
from src.data.crawlers.br import (
    DEFAULT_SOURCE_NAME,
    DEFAULT_HISTORY_START_YEAR,
    BRFetchSummary,
    BrazilSINANCrawler,
    SINANAliasConflictError,
)
from src.data.processors.mapping_lookup import (
    load_country_mapping_dict,
    normalize_mapping_key,
)

logger = get_logger(__name__)

MAPPING_SOURCE_ID = "SRC_BR_SINAN"

ROOT = Path(__file__).resolve().parents[3]
DEFAULT_OUTPUT_CSV = ROOT / "data/current/br/brazil_national_monthly.csv"
NTRA_PREFIX = "NTRA"
NTRA_STANDARD_DISEASE_ID = "D200"


@dataclass
class BRUpdateFetchResult:
    rows: List[Dict[str, str]]
    source_latest_date: Optional[date]
    source_csv: Path
    script_logs: List[str]
    source_audit: List[dict] = field(default_factory=list)


@dataclass
class BRUpdateImportResult:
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
    txt = _norm_text(value).replace(",", "")
    if not txt:
        return None
    try:
        return int(float(txt))
    except ValueError:
        return None


def _parse_date(row: Dict[str, str]) -> Optional[date]:
    date_text = _norm_text(row.get("Date"))
    if date_text:
        for fmt in ("%Y-%m-%d", "%Y/%m/%d"):
            try:
                return datetime.strptime(date_text, fmt).date()
            except ValueError:
                pass

    year = _parse_int(row.get("Year"))
    month = _parse_int(row.get("Month"))
    if year is not None and month is not None and 1 <= month <= 12:
        return date(year, month, 1)
    return None


def discard_superseded_paralysis_snapshot_rows(prior, live):
    """A verified current PFAN row replaces the cached PFA filename alias too.

    Uncovered cached dates remain available for explicit recovery. This never
    combines notifications from overlapping releases or fabricates missing dates.
    """
    current_dates = {row.get("Date") for row in live if row.get("DiseaseCode") == "PFAN"}
    return [row for row in prior
            if not (row.get("DiseaseCode") == "PFA" and row.get("Date") in current_dates)]


class BRMonthlyUpdater:
    """Read Brazil SINAN national monthly rows and import them."""

    series_registered_rows_only = True

    def __init__(
        self,
        *,
        country_code: str = "BR",
        source_name: str = DEFAULT_SOURCE_NAME,
        output_csv: Path = DEFAULT_OUTPUT_CSV,
    ) -> None:
        self.country_code = country_code.upper()
        self.series_country_code = "BR"
        self.series_geography_key = f"country:{self.country_code}:national"
        self.source_name = source_name
        self.output_csv = output_csv
        cfg = get_country_bootstrap_config(self.country_code)
        crawler_cfg = cfg.get("crawler_config", {}) if isinstance(cfg, dict) else {}
        self.refresh_recent_months = int(crawler_cfg.get("refresh_recent_months") or 3)
        self.full_history_start_year = int(
            crawler_cfg.get("full_history_start_year") or DEFAULT_HISTORY_START_YEAR
        )
        self.history_batch_months = int(
            crawler_cfg.get("history_batch_months")
            or crawler_cfg.get("backfill_batch_months")
            or 0
        )

    def _default_recent_months(self) -> List[Tuple[int, int]]:
        now = datetime.now()
        months_to_fetch: List[Tuple[int, int]] = []
        for delta in range(max(1, self.refresh_recent_months)):
            month = now.month - delta
            year = now.year
            if month <= 0:
                month += 12
                year -= 1
            months_to_fetch.append((year, month))
        return sorted(set(months_to_fetch))

    def history_months(
        self,
        *,
        start_year: Optional[int] = None,
        end_date: Optional[date] = None,
    ) -> List[Tuple[int, int]]:
        """Return all target months in the configured BR historical window."""
        upper = end_date or datetime.now().date()
        start = int(start_year or self.full_history_start_year)
        if start > upper.year:
            start = upper.year

        months: List[Tuple[int, int]] = []
        for year in range(start, upper.year + 1):
            last_month = 12 if year < upper.year else upper.month
            for month in range(1, last_month + 1):
                months.append((year, month))
        return months

    def _resolve_requested_months(
        self,
        months: Optional[List[Tuple[int, int]]],
    ) -> List[Tuple[int, int]]:
        return sorted(set(months)) if months is not None else self._default_recent_months()

    def _rows_cover_months(
        self,
        rows: List[Dict[str, str]],
        months: List[Tuple[int, int]],
    ) -> bool:
        requested = set(months)
        present = {
            (parsed.year, parsed.month)
            for row in rows
            if (parsed := _parse_date(row)) is not None
        }
        return requested.issubset(present)

    def _prior_rows_candidate(
        self,
        rows: List[Dict[str, str]],
        months: List[Tuple[int, int]],
    ) -> Tuple[List[Dict[str, str]], Optional[date], int]:
        if not rows:
            return [], None, 0

        if self._rows_cover_months(rows, months):
            return (
                self._filter_rows_for_months(rows, months),
                self._latest_row_date(rows),
                len(months),
            )

        latest = self._latest_row_date(rows)
        if latest is None:
            return [], None, 0

        covered_request = [
            (year, month)
            for year, month in months
            if date(year, month, 1) <= latest
        ]
        if not covered_request or not self._rows_cover_months(rows, covered_request):
            return [], latest, 0

        return self._filter_rows_for_months(rows, covered_request), latest, len(covered_request)

    def _filter_rows_for_months(
        self,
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
    def _prefixes_from_source(source: str) -> Optional[List[str]]:
        source_text = (source or "").strip()
        if not source_text or source_text.lower() in {
            "all",
            "sinan",
            "sinan_datasus",
            "datasus",
        }:
            return None
        return [
            token.strip().upper()
            for token in source_text.split(",")
            if token.strip()
        ]

    def refresh_source(
        self,
        *,
        source: str = "sinan_datasus",
        run_external: bool = False,
        force: bool = False,
        months: Optional[List[Tuple[int, int]]] = None,
        save_raw: bool = False,
        raw_dir: Optional[Path] = None,
        load_csv_fallback: bool = True,
        write_csv: bool = True,
        crawler: Optional["BrazilSINANCrawler"] = None,
    ) -> BRUpdateFetchResult:
        """Fetch SINAN DBC files and prepare national monthly rows."""
        logs: List[str] = []
        requested_months = self._resolve_requested_months(months)
        actual_raw_dir = (
            Path(raw_dir) if raw_dir is not None else ROOT / "data/raw" / self.country_code.lower()
        )
        requested_prefixes = self._prefixes_from_source(source)
        active_crawler = crawler or BrazilSINANCrawler(
            save_raw=save_raw,
            raw_dir=actual_raw_dir,
        )

        prior_rows: List[Dict[str, str]] = []
        if load_csv_fallback and self.output_csv.exists():
            try:
                prior_rows = self._load_rows(self.output_csv)
                logs.append(f"[cache] loaded {len(prior_rows)} rows from existing CSV")
            except Exception as exc:
                logs.append(f"[cache] unable to read existing CSV: {type(exc).__name__}: {exc}")

        live_rows: List[Dict[str, str]] = []
        live_error: Optional[Exception] = None
        try:
            fetch_summary: BRFetchSummary = active_crawler.crawl_monthly_national(
                self.output_csv,
                months=requested_months,
                prefixes=requested_prefixes,
                write_csv=write_csv,
            )
            crawler_rows = list(fetch_summary.rows) if fetch_summary.rows else []
            logs.append(
                f"[crawler] fetched {fetch_summary.row_count} rows; "
                f"files={fetch_summary.files_fetched}; "
                f"months={len(requested_months)}; latest={fetch_summary.latest_date}"
            )
            if requested_prefixes is not None:
                logs.append(f"[crawler] prefix filter: {', '.join(requested_prefixes)}")
            if save_raw:
                logs.append(f"[crawler] raw DBCs archived under {actual_raw_dir}")
            if crawler_rows:
                source_rows = crawler_rows
            elif load_csv_fallback:
                source_rows = self._load_rows(self.output_csv)
            else:
                source_rows = []
            live_rows = self._filter_rows_for_months(source_rows, requested_months)
        except SINANAliasConflictError:
            raise
        except Exception as exc:
            live_error = exc
            logs.append(f"[crawler] live fetch failed: {type(exc).__name__}: {exc}")

        prior_candidate, prior_latest, prior_months_covered = self._prior_rows_candidate(
            prior_rows,
            requested_months,
        )

        if not live_rows and not prior_candidate:
            if live_error is not None:
                raise live_error
            raise RuntimeError("BR crawler produced no usable rows")

        from src.services.ingestion.snapshot_merge import merge_snapshot_rows

        prior_candidate = discard_superseded_paralysis_snapshot_rows(prior_candidate, live_rows)
        if prior_candidate:
            rows, merge_audit = merge_snapshot_rows(live_rows, prior_candidate)
        else:
            # Preserve the live-source contract when there is no snapshot to
            # merge; source quality validation remains the importer's job.
            rows = live_rows
            merge_audit = {"policy": "live_source_without_snapshot_merge",
                           "live_rows": len(rows), "prior_rows": 0}
        if not live_rows:
            logs.append(f"[recovery] using previous CSV snapshot with {len(rows)} rows")
            if prior_latest is not None and prior_months_covered < len(requested_months):
                logs.append(
                    f"[recovery] previous CSV covers {prior_months_covered}/{len(requested_months)} "
                    f"requested months through {prior_latest.isoformat()}; later months treated as unavailable"
                )

        return BRUpdateFetchResult(
            rows=rows,
            source_latest_date=self._latest_row_date(rows),
            source_csv=self.output_csv,
            script_logs=logs,
            source_audit=[merge_audit],
        )

    def _write_rows_to_output_csv(self, rows: List[Dict[str, str]]) -> None:
        ordered_rows = sorted(
            rows,
            key=lambda row: (row.get("Date", ""), row.get("RawDiseaseLabel", "")),
        )
        self.output_csv.parent.mkdir(parents=True, exist_ok=True)
        fieldnames = [
            "",
            "Disease",
            "DiseaseCode",
            "Year",
            "Month",
            "Date",
            "Cases",
            "DatasetStatus",
            "SourceFiles",
            "SourceURLs",
            "Source",
        ]

        with self.output_csv.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=fieldnames, lineterminator="\n")
            writer.writeheader()
            for idx, row in enumerate(ordered_rows, start=1):
                parsed_date = _parse_date(row)
                if parsed_date is None:
                    continue
                writer.writerow(
                    {
                        "": str(idx),
                        "Disease": row.get("RawDiseaseLabel", ""),
                        "DiseaseCode": row.get("DiseaseCode", ""),
                        "Year": str(parsed_date.year),
                        "Month": str(parsed_date.month),
                        "Date": parsed_date.isoformat(),
                        "Cases": str(max(0, _parse_int(row.get("Cases")) or 0)),
                        "DatasetStatus": row.get("DatasetStatus", ""),
                        "SourceFiles": row.get("SourceFiles", ""),
                        "SourceURLs": row.get("SourceURLs", ""),
                        "Source": row.get("Source", self.source_name),
                    }
                )

    def _load_rows(self, csv_path: Path) -> List[Dict[str, str]]:
        if not csv_path.exists():
            raise FileNotFoundError(
                f"BR crawler output not found: {csv_path}. Please run the BR crawler first."
            )

        rows: List[Dict[str, str]] = []
        with csv_path.open("r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            for row in reader:
                disease = _norm_text(row.get("Disease"))
                report_date = _parse_date(row)
                cases = _parse_int(row.get("Cases"))
                if not disease or report_date is None or cases is None:
                    continue

                rows.append(
                    {
                        "Date": report_date.isoformat(),
                        "RawDiseaseLabel": disease,
                        "DiseaseCode": _norm_text(row.get("DiseaseCode")),
                        "Year": str(report_date.year),
                        "Month": str(report_date.month),
                        "Cases": str(max(0, cases)),
                        "DatasetStatus": _norm_text(row.get("DatasetStatus")),
                        "SourceFiles": _norm_text(row.get("SourceFiles")),
                        "SourceURLs": _norm_text(row.get("SourceURLs")),
                        "Source": _norm_text(row.get("Source")) or self.source_name,
                    }
                )

        rows.sort(key=lambda r: (r["Date"], r["RawDiseaseLabel"]))
        return rows

    @staticmethod
    def _latest_row_date(rows: List[Dict[str, str]]) -> Optional[date]:
        latest: Optional[date] = None
        for row in rows:
            try:
                day = datetime.strptime(row["Date"], "%Y-%m-%d").date()
            except ValueError:
                continue
            if latest is None or day > latest:
                latest = day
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
            db, self.series_country_code, source_id=MAPPING_SOURCE_ID
        )

    async def _get_standard_disease_db_id(
        self,
        db: AsyncSession,
        standard_disease_id: str,
    ) -> Optional[int]:
        result = await db.execute(
            text("SELECT id FROM diseases WHERE name = :disease_name"),
            {"disease_name": standard_disease_id},
        )
        row = result.fetchone()
        return int(row[0]) if row is not None else None

    async def import_rows(
        self,
        db: AsyncSession,
        rows: List[Dict[str, str]],
        *,
        db_latest_date: Optional[date],
        source_latest_date: Optional[date],
        force: bool = False,
    ) -> BRUpdateImportResult:
        """Upsert Brazil national monthly rows into ``disease_records``."""
        if not rows:
            return BRUpdateImportResult(0, 0, db_latest_date, source_latest_date, False)

        country_id = await self._get_country_id(db)
        mapping_dict = await self._load_mapping_dict(db)
        has_ntra_rows = any(
            _norm_text(row.get("DiseaseCode")).upper() == NTRA_PREFIX
            for row in rows
        )
        ntra_disease_id = (
            await self._get_standard_disease_db_id(db, NTRA_STANDARD_DISEASE_ID)
            if has_ntra_rows
            else None
        )

        grouped: Dict[Tuple[datetime, int, int], Dict[str, object]] = {}
        skipped_unmapped = 0

        for row in rows:
            try:
                day = datetime.strptime(row.get("Date", ""), "%Y-%m-%d").replace(tzinfo=timezone.utc)
            except ValueError:
                continue

            label = _norm_text(row.get("RawDiseaseLabel"))
            code = _norm_text(row.get("DiseaseCode"))
            if code.upper() == NTRA_PREFIX:
                # Older BR mappings classified NTRA as a work-related disorder
                # (D193). It is actually the trachoma survey aggregate and must
                # resolve to the trachoma concept, or fail closed if that concept
                # has not been seeded yet.
                disease_id = ntra_disease_id
            else:
                disease_id = mapping_dict.get(
                    normalize_mapping_key(label)
                ) or mapping_dict.get(
                    normalize_mapping_key(code)
                )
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
                    "dataset_statuses": [],
                    "source_files": [],
                    "source_urls": [],
                    "raw_rows": [],
                },
            )
            bucket["cases"] = int(bucket["cases"]) + max(0, cases)
            if label and label not in bucket["raw_disease_labels"]:
                bucket["raw_disease_labels"].append(label)
            if code and code not in bucket["disease_codes"]:
                bucket["disease_codes"].append(code)
            for status in _norm_text(row.get("DatasetStatus")).split("|"):
                if status and status not in bucket["dataset_statuses"]:
                    bucket["dataset_statuses"].append(status)
            for source_file in _norm_text(row.get("SourceFiles")).split("|"):
                if source_file and source_file not in bucket["source_files"]:
                    bucket["source_files"].append(source_file)
            for source_url in _norm_text(row.get("SourceURLs")).split("|"):
                if source_url and source_url not in bucket["source_urls"]:
                    bucket["source_urls"].append(source_url)
            bucket["raw_rows"].append(row)

        upsert_rows: List[Dict[str, object]] = []
        for bucket in grouped.values():
            metadata_obj = {
                "raw_disease_labels": bucket["raw_disease_labels"],
                "disease_codes": bucket["disease_codes"],
                "dataset_statuses": bucket["dataset_statuses"],
                "source_files": bucket["source_files"],
                "source_urls": bucket["source_urls"],
                "case_definition": "SINAN notification records aggregated by notification month",
                "geography_basis": "residence" if self.country_code.startswith("BR-") else "national",
                "death_reporting": "not_provided_by_source",
                "death_reporting_note": "Brazil SINAN notification extract used here is case-count based.",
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
            "BR monthly import complete: upserted {} rows, skipped_unmapped {}",
            imported,
            skipped_unmapped,
        )
        return BRUpdateImportResult(
            inserted_or_updated=imported,
            skipped_unmapped=skipped_unmapped,
            db_latest_date=db_latest_date,
            source_latest_date=source_latest_date,
            imported_new_data=imported > 0,
        )
