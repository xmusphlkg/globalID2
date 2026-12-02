"""Korea KDCA monthly updater.

KDCA's source rows can come from the data.go.kr PeriodRegion OpenAPI or from
KDCA dportal/KOSIS exports.  Imports upsert every fetched national monthly row,
mirroring the Taiwan NIDSS updater because historical rows may be revised.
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
from src.data.crawlers.kr import (
    DEFAULT_HISTORY_START_YEAR,
    DEFAULT_SOURCE_NAME,
    KRFetchSummary,
    KoreaKDCAOpenAPICrawler,
    validate_kdca_national_rows,
)

logger = get_logger(__name__)

MAPPING_SOURCE_ID = "SRC_KR_KDCA"

ROOT = Path(__file__).resolve().parents[3]
DEFAULT_OUTPUT_CSV = ROOT / "data/current/kr/korea_national_monthly.csv"


@dataclass
class KRUpdateFetchResult:
    rows: List[Dict[str, str]]
    source_latest_date: Optional[date]
    source_csv: Path
    script_logs: List[str]
    source_audit: List[dict] = field(default_factory=list)


@dataclass
class KRUpdateImportResult:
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
    if not txt or txt in {"-", "—", "N/A", "na", "null", "None"}:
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


class KRMonthlyUpdater:
    """Read Korea KDCA national monthly rows and import them."""

    # The KDCA table covers dozens of conditions, while the lossless Registry
    # currently models only an explicitly reviewed subset. Legacy projections
    # still receive every mapped condition; source-series dual writes must
    # select only those declared Registry rows before enforcing full coverage.
    ontology_source_id = MAPPING_SOURCE_ID
    series_registered_rows_only = True

    def __init__(
        self,
        *,
        country_code: str = "KR",
        source_name: str = DEFAULT_SOURCE_NAME,
        output_csv: Path = DEFAULT_OUTPUT_CSV,
    ) -> None:
        self.country_code = country_code.upper()
        self.source_name = source_name
        self.output_csv = output_csv
        cfg = get_country_bootstrap_config(self.country_code)
        crawler_cfg = cfg.get("crawler_config", {}) if isinstance(cfg, dict) else {}
        self.refresh_recent_months = int(crawler_cfg.get("refresh_recent_months") or 3)
        self.full_history_start_year = int(
            crawler_cfg.get("full_history_start_year") or DEFAULT_HISTORY_START_YEAR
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
        """Return all target months in the configured KR historical window."""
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

    def refresh_source(
        self,
        *,
        source: str = "kdca_open_api",
        run_external: bool = False,
        force: bool = False,
        months: Optional[List[Tuple[int, int]]] = None,
        save_raw: bool = False,
        raw_dir: Optional[Path] = None,
        source_file: Optional[Path] = None,
        source_dir: Optional[Path] = None,
    ) -> KRUpdateFetchResult:
        """Fetch KDCA monthly rows and prepare national monthly rows."""
        logs: List[str] = []
        requested_months = self._resolve_requested_months(months)
        actual_raw_dir = (
            Path(raw_dir) if raw_dir is not None else ROOT / "data/raw" / self.country_code.lower()
        )

        prior_rows: List[Dict[str, str]] = []
        if self.output_csv.exists():
            try:
                prior_rows = self._load_rows(self.output_csv)
                logs.append(f"[cache] loaded {len(prior_rows)} rows from existing CSV")
            except Exception as exc:
                logs.append(
                    f"[cache] unable to read existing CSV: {type(exc).__name__}: {exc}"
                )

        crawler = KoreaKDCAOpenAPICrawler(save_raw=save_raw, raw_dir=actual_raw_dir)
        live_rows: List[Dict[str, str]] = []
        live_error: Optional[Exception] = None
        try:
            fetch_summary: KRFetchSummary = crawler.crawl_monthly_national(
                self.output_csv,
                months=requested_months,
                source_file=source_file,
                source_dir=source_dir,
            )
            logs.append(
                f"[crawler] prepared {fetch_summary.row_count} rows; "
                f"kind={fetch_summary.source_kind}; "
                f"years={fetch_summary.years_fetched}; months={len(requested_months)}; "
                f"latest={fetch_summary.latest_date}"
            )
            if save_raw:
                logs.append(f"[crawler] raw JSON pages archived under {actual_raw_dir}")
            if source_file:
                logs.append(f"[download] source_file={source_file}")
            if source_dir:
                logs.append(f"[download] source_dir={source_dir}")
            live_rows = self._filter_rows_for_months(
                self._load_rows(self.output_csv),
                requested_months,
            )
        except Exception as exc:
            live_error = exc
            logs.append(f"[crawler] live fetch failed: {type(exc).__name__}: {exc}")

        prior_candidate = (
            self._filter_rows_for_months(prior_rows, requested_months)
            if prior_rows and self._rows_cover_months(prior_rows, requested_months)
            else []
        )

        if prior_candidate:
            try:
                validate_kdca_national_rows(
                    prior_candidate,
                    target_months=set(requested_months),
                )
            except ValueError as exc:
                logs.append(f"[cache] rejected previous CSV snapshot: {exc}")
                prior_candidate = []

        rows, audit = merge_snapshot_rows(live_rows, prior_candidate)
        if not rows:
            if live_error is not None:
                raise live_error
            raise RuntimeError("KR crawler produced no usable rows")
        if not live_rows:
            logs.append(f"[recovery] using previous CSV snapshot with {len(rows)} rows")

        return KRUpdateFetchResult(
            rows=rows,
            source_latest_date=self._latest_row_date(rows),
            source_csv=self.output_csv,
            script_logs=logs,
            source_audit=[audit],
        )

    def _load_rows(self, csv_path: Path) -> List[Dict[str, str]]:
        if not csv_path.exists():
            raise FileNotFoundError(
                f"KR crawler output not found: {csv_path}. Please run the KR crawler first."
            )

        rows: List[Dict[str, str]] = []
        with csv_path.open("r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            for row in reader:
                disease = _norm_text(row.get("Disease") or row.get("RawDiseaseLabel"))
                report_date = _parse_date(row)
                cases = _parse_int(row.get("Cases"))
                if not disease or report_date is None or cases is None:
                    continue

                local_cases = _parse_int(row.get("LocalCases")) or 0
                imported_cases = _parse_int(row.get("ImportedCases")) or 0
                rows.append(
                    {
                        "Date": report_date.isoformat(),
                        "RawDiseaseLabel": disease,
                        "DiseaseCode": _norm_text(row.get("DiseaseCode")),
                        "DiseaseGroup": _norm_text(row.get("DiseaseGroup")),
                        "Year": str(report_date.year),
                        "Month": str(report_date.month),
                        "Cases": str(max(0, cases)),
                        "LocalCases": str(max(0, local_cases)),
                        "ImportedCases": str(max(0, imported_cases)),
                        "Source": _norm_text(row.get("Source")) or self.source_name,
                        "SourceURL": _norm_text(row.get("SourceURL")),
                        # KDCA labels each year's portal statistics as
                        # changeable provisional statistics.
                        "DatasetStatus": "provisional",
                        "IsProvisional": "true",
                        "RevisionSemantics": "authoritative_revision",
                        "AuthoritativeRevision": "true",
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
    ) -> KRUpdateImportResult:
        """Upsert Korea national monthly rows into ``disease_records``."""
        if not rows:
            return KRUpdateImportResult(0, 0, db_latest_date, source_latest_date, False)

        validate_kdca_national_rows(rows)

        country_id = await self._get_country_id(db)
        mapping_dict = await self._load_mapping_dict(db)

        grouped: Dict[Tuple[datetime, int, int], Dict[str, object]] = {}
        skipped_unmapped = 0

        for row in rows:
            try:
                day = datetime.strptime(row.get("Date", ""), "%Y-%m-%d").replace(tzinfo=timezone.utc)
            except ValueError:
                continue

            label = _norm_text(row.get("RawDiseaseLabel", ""))
            code = _norm_text(row.get("DiseaseCode", ""))
            disease_id = mapping_dict.get(
                normalize_mapping_key(label)
            ) or mapping_dict.get(normalize_mapping_key(code))
            if disease_id is None:
                skipped_unmapped += 1
                continue

            cases = _parse_int(row.get("Cases")) or 0
            local_cases = _parse_int(row.get("LocalCases")) or 0
            imported_cases = _parse_int(row.get("ImportedCases")) or 0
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
                    "local_cases": 0,
                    "imported_cases": 0,
                    "raw_disease_labels": [],
                    "disease_codes": [],
                    "disease_groups": [],
                    "source_urls": [],
                    "raw_rows": [],
                },
            )
            bucket["cases"] = int(bucket["cases"]) + max(0, cases)
            bucket["local_cases"] = int(bucket["local_cases"]) + max(0, local_cases)
            bucket["imported_cases"] = int(bucket["imported_cases"]) + max(0, imported_cases)
            if label and label not in bucket["raw_disease_labels"]:
                bucket["raw_disease_labels"].append(label)
            if code and code not in bucket["disease_codes"]:
                bucket["disease_codes"].append(code)
            group = _norm_text(row.get("DiseaseGroup"))
            if group and group not in bucket["disease_groups"]:
                bucket["disease_groups"].append(group)
            source_url = _norm_text(row.get("SourceURL"))
            if source_url and source_url not in bucket["source_urls"]:
                bucket["source_urls"].append(source_url)
            bucket["raw_rows"].append(row)

        upsert_rows: List[Dict[str, object]] = []
        for bucket in grouped.values():
            metadata_obj = {
                "raw_disease_labels": bucket["raw_disease_labels"],
                "disease_codes": bucket["disease_codes"],
                "disease_groups": bucket["disease_groups"],
                "local_cases": bucket["local_cases"],
                "imported_cases": bucket["imported_cases"],
                "source_urls": bucket["source_urls"],
                "death_reporting": "not_provided_by_source",
                "death_reporting_note": "Korea KDCA case feed used here reports cases, not death counts.",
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
            "KR monthly import complete: upserted {} rows, skipped_unmapped {}",
            imported,
            skipped_unmapped,
        )
        return KRUpdateImportResult(
            inserted_or_updated=imported,
            skipped_unmapped=skipped_unmapped,
            db_latest_date=db_latest_date,
            source_latest_date=source_latest_date,
            imported_new_data=imported > 0,
        )


class KRDeathAnnualUpdater:
    """Prepare and persist KDCA annual death notifications as source series.

    Annual deaths have a different reporting cadence and meaning from the
    monthly case feed.  This updater therefore has no legacy ``disease_records``
    projection.  The crawl service still calls ``import_rows`` as part of its
    atomic dual-write contract, where the no-op result is intentional.
    """

    country_code = "KR"
    series_country_code = "KR"
    ontology_source_id = "SRC_KR_KDCA_DEATH"
    source_scope = "kdca_death_annual"
    series_geography_key = "country:KR:national"
    series_registered_rows_only = True
    source_name = "Korea KDCA EID Death API"
    output_csv = ROOT / "data/current/kr/korea_deaths_annual.csv"

    def __init__(self, *, output_csv: Optional[Path] = None) -> None:
        self.output_csv = Path(output_csv) if output_csv is not None else self.output_csv

    async def get_db_latest_date(self, db: AsyncSession) -> Optional[date]:
        """Annual source-native feeds have no legacy disease-record cursor."""
        return None

    def refresh_source(
        self,
        *,
        start_year: int,
        end_year: int,
        save_raw: bool = False,
        raw_dir: Optional[Path] = None,
    ) -> KRUpdateFetchResult:
        from src.data.crawlers.kr import (
            DEFAULT_DEATH_SOURCE_NAME,
            normalize_kdca_death_rows,
            validate_kdca_death_rows,
        )

        crawler = KoreaKDCAOpenAPICrawler(save_raw=save_raw, raw_dir=raw_dir)
        try:
            payload_rows = crawler.fetch_death_annual(
                start_year=int(start_year), end_year=int(end_year)
            )
            rows = normalize_kdca_death_rows(
                payload_rows,
                source_url=crawler.doc_url,
                source_name=DEFAULT_DEATH_SOURCE_NAME,
            )
            validate_kdca_death_rows(rows)
        finally:
            crawler.session.close()

        self.output_csv.parent.mkdir(parents=True, exist_ok=True)
        fields = sorted({key for row in rows for key in row})
        with self.output_csv.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=fields)
            writer.writeheader()
            writer.writerows(rows)
        latest = self._latest_row_date(rows)
        return KRUpdateFetchResult(rows, latest, self.output_csv, [], [])

    @staticmethod
    def _latest_row_date(rows: List[Dict[str, str]]) -> Optional[date]:
        dates = []
        for row in rows:
            try:
                dates.append(datetime.strptime(row["Date"], "%Y-%m-%d").date())
            except (KeyError, ValueError):
                continue
        return max(dates) if dates else None

    async def import_rows(
        self,
        db: AsyncSession,
        rows: List[Dict[str, str]],
        *,
        db_latest_date: Optional[date],
        source_latest_date: Optional[date],
        force: bool = False,
    ) -> KRUpdateImportResult:
        """Return a no-op legacy result while source-series storage persists facts."""
        return KRUpdateImportResult(
            inserted_or_updated=0,
            skipped_unmapped=0,
            db_latest_date=db_latest_date,
            source_latest_date=source_latest_date,
            imported_new_data=False,
        )


class KRRegionAnnualUpdater(KRDeathAnnualUpdater):
    """Persist KDCA Region01 annual province observations as source facts."""

    ontology_source_id = "SRC_KR_KDCA_REGION_ANNUAL"
    source_scope = "kdca_region_annual"
    series_geography_key = None
    series_geography_from_rows = True
    source_name = "Korea KDCA EID Regional Annual API"
    output_csv = ROOT / "data/current/kr/korea_region_annual.csv"

    def refresh_source(
        self,
        *,
        start_year: int,
        end_year: int,
        save_raw: bool = False,
        raw_dir: Optional[Path] = None,
    ) -> KRUpdateFetchResult:
        from src.data.crawlers.kr import aggregate_region_annual_rows

        crawler = KoreaKDCAOpenAPICrawler(save_raw=save_raw, raw_dir=raw_dir)
        try:
            payload_rows = crawler.fetch_region_annual(
                start_year=int(start_year), end_year=int(end_year)
            )
            rows = aggregate_region_annual_rows(
                payload_rows,
                years=set(range(int(start_year), int(end_year) + 1)),
                source_url=crawler.doc_url,
            )
        finally:
            crawler.session.close()
        if not rows:
            raise ValueError("KDCA Region01 returned no annual observations")
        self.output_csv.parent.mkdir(parents=True, exist_ok=True)
        fields = sorted({key for row in rows for key in row})
        with self.output_csv.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=fields)
            writer.writeheader()
            writer.writerows(rows)
        latest = self._latest_row_date(rows)
        return KRUpdateFetchResult(rows, latest, self.output_csv, [], [])
