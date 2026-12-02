"""JP weekly updater.

This updater only handles incremental updates from the crawler's current-output
CSV. Historical backfill files live under ``data/history`` and are imported
only by the dedicated history scripts.
"""

from __future__ import annotations

import csv
import json
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from src.core import get_logger
from src.data.processors.mapping_lookup import (
    load_country_mapping_dict,
    normalize_mapping_key,
)
from src.data.crawlers import JapanIDWRCrawler

logger = get_logger(__name__)

MAPPING_SOURCE_ID = "SRC_JP_NIID"

ROOT = Path(__file__).resolve().parents[3]
DEFAULT_OUTPUT_CSV = ROOT / "data/current/jp/weekly_cases_standardized.csv"
DEFAULT_REPORTING_AREA = "総数"
DEFAULT_SOURCE_NAME = "Japan JIHS IDWR Weekly"


@dataclass
class JPUpdateFetchResult:
    rows: List[Dict[str, str]]
    source_latest_date: Optional[date]
    source_csv: Path
    script_logs: List[str]


@dataclass
class JPUpdateImportResult:
    inserted_or_updated: int
    skipped_unmapped: int
    db_latest_date: Optional[date]
    source_latest_date: Optional[date]
    imported_new_data: bool


def _norm_text(value: object) -> str:
    if value is None:
        return ""
    return " ".join(str(value).replace("\ufeff", "").split())


def _parse_int(value: object) -> Optional[int]:
    txt = _norm_text(value)
    if not txt:
        return None
    try:
        return int(float(txt))
    except ValueError:
        return None


def _mmwr_week_end_date(year: int, week: int) -> date:
    """Return the Sunday ending the Japanese IDWR ISO epidemiological week."""

    return date.fromisocalendar(year, week, 7)


class JPWeeklyUpdater:
    """Read JP current weekly rows from crawler output and import."""

    # Japan's legacy disease mapping is intentionally broader than the new
    # series registry during the migration period.  Preserve every mapped row
    # in the legacy table, but only dual-write rows whose series is registered.
    # This mirrors the US/KR migration strategy and prevents partial registry
    # coverage from rejecting an otherwise valid source refresh.
    series_registered_rows_only = True
    # IDWR rows carry their own geography. The national row remains the legacy
    # projection; every prefecture row is persisted through the series store.
    series_geography_from_rows = True

    def __init__(
        self,
        *,
        country_code: str = "JP",
        reporting_area: str = DEFAULT_REPORTING_AREA,
        source_name: str = DEFAULT_SOURCE_NAME,
        output_csv: Path = DEFAULT_OUTPUT_CSV,
        series_country_code: str = "JP",
    ) -> None:
        self.country_code = country_code.upper()
        self.series_country_code = series_country_code.upper()
        self.reporting_area = reporting_area
        self.source_name = source_name
        self.output_csv = output_csv
    def refresh_source(
        self,
        *,
        source: str = "jp_weekly",
        run_external: bool = False,
        force: bool = False,
        fill_missing: bool = False,
        save_raw: bool = False,
        raw_dir: Optional[Path] = None,
    ) -> JPUpdateFetchResult:
        logs: List[str] = []
        source_key = (source or "jp_weekly").strip().lower()
        crawler = JapanIDWRCrawler(save_raw=save_raw, raw_dir=raw_dir)

        if source_key == "local":
            logs.append(f"[local] using existing standardized CSV: {self.output_csv}")
        else:
            try:
                fetch_summary = crawler.crawl_standardized_csv(
                    self.output_csv,
                    reporting_area="ALL",
                    force=force,
                    fill_missing=fill_missing,
                )
                logs.append(
                    f"[crawler] fetched {fetch_summary.row_count} rows from {fetch_summary.csv_url}; latest={fetch_summary.latest_date}"
                )
                logs.extend(fetch_summary.debug_logs)
            except Exception as exc:
                raise RuntimeError(
                    "JP source refresh failed. "
                    f"Entry page: {crawler.page_url}. "
                    f"Reason: {exc}"
                ) from exc

        rows = self._load_standardized_rows(self.output_csv)
        if source_key == "local" or not fetch_summary.csv_url:
            for row in rows:
                row["SourceFreshness"] = "cache_fallback"
                row.pop("AuthoritativeRevision", None)
        if self.country_code != self.series_country_code:
            target_geography = f"country:{self.country_code}:national"
            rows = [
                row for row in rows
                if row.get("GeographyKey") == target_geography
            ]
        latest = self._latest_row_date(rows)

        return JPUpdateFetchResult(
            rows=rows,
            source_latest_date=latest,
            source_csv=self.output_csv,
            script_logs=logs,
        )

    def _load_standardized_rows(self, csv_path: Path) -> List[Dict[str, str]]:
        if not csv_path.exists():
            raise FileNotFoundError(
                f"JP crawler output not found: {csv_path}. "
                "Please run the JP crawler in globalID2 first."
            )
        with csv_path.open("r", encoding="utf-8-sig", newline="") as handle:
            return self.normalize_standardized_rows(csv.DictReader(handle), source_name=csv_path.name)

    def normalize_standardized_rows(self, source_rows, *, source_name):
        """Normalize collected standardized rows without filesystem or HTTP I/O."""
        rows = []
        for row in source_rows:
            area = _norm_text(row.get("Reporting Area", ""))
            if not area:
                continue

            disease = _norm_text(row.get("Disease", ""))
            year = _parse_int(row.get("Current MMWR Year", ""))
            week = _parse_int(row.get("MMWR WEEK", ""))
            cases = _parse_int(row.get("Current week", ""))

            if not disease or year is None or week is None or cases is None:
                continue
            if week <= 0 or week > 53:
                continue

            rows.append(
                {
                    "ReportingArea": area,
                    "Geography": "JP:national" if area == "総数" else f"JP:prefecture:{area}",
                    "GeographyKey": _norm_text(row.get("GeographyKey")) or (
                        "country:JP:national" if area == "総数" else f"country:JP:source-region:{area}"
                    ),
                    "MMWRYear": str(year),
                    "MMWRWeek": str(week),
                    "RawDiseaseLabel": disease,
                    "SurveillanceType": _norm_text(row.get("SurveillanceType", "")),
                    **({"SourceFreshness": row["SourceFreshness"]} if row.get("SourceFreshness") else {}),
                    **({"AuthoritativeRevision": "true"} if row.get("SourceFreshness") == "live" else {}),
                    "Cases": str(max(0, cases)),
                    "CurrentWeekFlag": _norm_text(row.get("Current week, flag", "")),
                    "Source": self.source_name,
                    # The JIHS endpoint is the IDWR preliminary/rapid table;
                    # delayed reports and discarded cases revise prior weeks.
                    "DatasetStatus": "provisional",
                    "IsProvisional": "true",
                    "__source_file": source_name,
                }
            )
        rows.sort(key=lambda r: (r["MMWRYear"], r["MMWRWeek"], r["RawDiseaseLabel"]))
        return rows

    @staticmethod
    def _latest_row_date(rows: List[Dict[str, str]]) -> Optional[date]:
        latest: Optional[date] = None
        for row in rows:
            year = _parse_int(row.get("MMWRYear"))
            week = _parse_int(row.get("MMWRWeek"))
            if year is None or week is None:
                continue
            day = _mmwr_week_end_date(year, week)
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

    async def import_rows(
        self,
        db: AsyncSession,
        rows: List[Dict[str, str]],
        *,
        db_latest_date: Optional[date],
        source_latest_date: Optional[date],
        force: bool = False,
    ) -> JPUpdateImportResult:
        if not rows:
            return JPUpdateImportResult(0, 0, db_latest_date, source_latest_date, False)

        country_id = await self._get_country_id(db)
        mapping_dict = await self._load_mapping_dict(db)

        upsert_rows: List[Dict[str, object]] = []
        skipped_unmapped = 0
        seen_keys: set[Tuple[datetime, int, int]] = set()

        for row in sorted(rows, key=lambda item: item.get("SourceFreshness") == "cache_fallback"):
            # disease_records has no region dimension. The parent-country run
            # writes only its national aggregate; child runs are series-only.
            if self.country_code == self.series_country_code:
                if _norm_text(row.get("ReportingArea")) != "総数":
                    continue
            else:
                continue
            year = _parse_int(row.get("MMWRYear"))
            week = _parse_int(row.get("MMWRWeek"))
            if year is None or week is None:
                continue

            day = datetime.combine(_mmwr_week_end_date(year, week), time.min).replace(tzinfo=timezone.utc)
            if (not force and not row.get("SourceFreshness")
                    and db_latest_date is not None and day.date() <= db_latest_date):
                continue

            label = _norm_text(row.get("RawDiseaseLabel", ""))
            disease_id = mapping_dict.get(normalize_mapping_key(label))
            if disease_id is None:
                skipped_unmapped += 1
                continue

            cases = _parse_int(row.get("Cases", ""))
            metadata_obj = {
                "raw_disease_label": label,
                "reporting_area": row.get("ReportingArea", ""),
                "mmwr_year": row.get("MMWRYear", ""),
                "mmwr_week": row.get("MMWRWeek", ""),
                "current_week_flag": row.get("CurrentWeekFlag", ""),
                "surveillance_type": row.get("SurveillanceType", ""),
                "source_file": row.get("__source_file", ""),
                "death_reporting": "not_provided_by_source",
                "death_reporting_note": "Japan IDWR weekly feed used here reports cases only.",
            }

            key = (day, disease_id, country_id)
            if key in seen_keys:
                continue
            seen_keys.add(key)

            upsert_rows.append(
                {
                    "time": day,
                    "disease_id": disease_id,
                    "country_id": country_id,
                    "cases": cases if cases is not None else 0,
                    "deaths": None,
                    "data_source": row.get("Source", self.source_name),
                    "metadata": json.dumps(metadata_obj),
                    "raw_data": json.dumps(row),
                    "allow_overwrite": row.get("SourceFreshness") != "cache_fallback",
                    "report_year": str(year), "report_week": str(week),
                }
            )

        imported = 0
        if upsert_rows:
            # Historical IDWR imports persisted the same reporting week at
            # a different UTC timestamp. Match the publisher's explicit week
            # before upserting, so reopening old weeks cannot add a second row.
            stamps = [entry["time"] for entry in upsert_rows]
            existing = await db.execute(text("""
                SELECT time, disease_id,
                    COALESCE(raw_data ->> 'MMWRYear', raw_data ->> 'Current MMWR Year') AS report_year,
                    COALESCE(raw_data ->> 'MMWRWeek', raw_data ->> 'MMWR WEEK') AS report_week
                FROM disease_records
                WHERE country_id = :country_id AND time BETWEEN :first AND :last
                  AND data_source IN (:current_source, 'Japan NIID Weekly Sentinel')
                  AND COALESCE(raw_data ->> 'ReportingArea', raw_data ->> 'Reporting Area') = '総数'
            """), {"country_id": country_id, "first": min(stamps) - timedelta(days=6),
                   "last": max(stamps), "current_source": self.source_name})
            source_times = {(disease, str(year), str(week)): stamp
                            for stamp, disease, year, week in existing}
            for entry in upsert_rows:
                key = (entry["disease_id"], entry.pop("report_year"), entry.pop("report_week"))
                entry["time"] = source_times.get(key, entry["time"])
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
            "JP weekly import complete: upserted {} rows, skipped_unmapped {}",
            imported,
            skipped_unmapped,
        )

        return JPUpdateImportResult(
            inserted_or_updated=imported,
            skipped_unmapped=skipped_unmapped,
            db_latest_date=db_latest_date,
            source_latest_date=source_latest_date,
            imported_new_data=imported > 0,
        )
