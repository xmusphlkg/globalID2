"""Source-only national measles onset weeks reported by PHAC."""
from pathlib import Path

from src.data.crawlers.ca_measles_weekly import DEFAULT_SCOPE, ONTOLOGY_SOURCE_ID
from src.data.processors.ecdc_respiratory import ECDCRespiratoryUpdater


class CAMeaslesWeeklyUpdater(ECDCRespiratoryUpdater):
    country_code = "CA"
    source_scope = DEFAULT_SCOPE
    ontology_source_id = ONTOLOGY_SOURCE_ID
    series_geography_key = "country:CA:national"
    public_release_enabled = False
    license_review_status = "source_terms_pending_review"

    def __init__(self, *, output_csv=None, full_history_start_year=2026):
        self.output_csv = Path(output_csv or "data/current/ca/phac_measles_weekly.csv")
        self.full_history_start_year = int(full_history_start_year)

    def normalize_source(self, source):
        if source != self.source_scope:
            raise ValueError(f"Unknown PHAC measles source {source}")

    def prepare_rows(self, rows, *, source=DEFAULT_SCOPE, source_audit, **options):
        year = source_audit["report_year"]
        if ((options.get("start_year") is not None and int(options["start_year"]) > year)
                or (options.get("end_year") is not None and int(options["end_year"]) < year)):
            raise ValueError(f"PHAC measles curve covers epidemiological year {year}")
        return super().prepare_rows(rows, source=source, source_audit=source_audit, **options)
