from __future__ import annotations

from datetime import datetime, timezone

import pytest
from sqlalchemy.dialects import postgresql

from src.data.storage.series_observation_store import (
    SeriesObservationQualityError,
    SeriesObservationQualityPolicy,
    SeriesObservationQuarantinedError,
    SeriesObservationStore,
    _holding_series_code,
    _persist_observation_revisions,
    _quality_status,
)
from src.domain import DiseaseSurveillanceSeries, SourceDiseaseCategory


@pytest.fixture(autouse=True)
def _stub_shared_mutation_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _noop(_db, _country_code) -> None:
        return None

    monkeypatch.setattr(
        "src.data.storage.series_observation_store."
        "acquire_country_data_mutation_lock",
        _noop,
    )


def _quality_observation(
    series_code: str,
    report_time: str,
    value: float,
    *,
    frequency: str = "monthly",
) -> dict:
    return {
        "time": datetime.fromisoformat(report_time).replace(tzinfo=timezone.utc),
        "series_code": series_code,
        "geography_key": "country:ZZ:national",
        "dimension_key": "all",
        "value": value,
        "unit": "count",
        "suppressed": False,
        "metadata": {"frequency": frequency},
    }


def test_quality_history_does_not_need_raw_provenance_to_detect_destructive_refresh():
    """Compact database history retains the same blocking quality decisions."""
    store = SeriesObservationStore()
    history = []
    incoming = []
    for number in range(6):
        code = f"SER_ZZ_{number}"
        for month in (1, 2, 3):
            history.append({
                **_quality_observation(code, f"2025-{month:02d}-01", 10),
                "raw_data": {"source_artifact": "large-historical-payload", "AuthoritativeRevision": True},
            })
        incoming.append(_quality_observation(code, "2025-03-01", 0))
    full = store.assess_quality(incoming, country_code="ZZ", existing_observations=history)
    compact = store.assess_quality(
        incoming, country_code="ZZ",
        existing_observations=[{key: value for key, value in row.items() if key != "raw_data"} for row in history],
    )
    assert compact.to_dict() == full.to_dict()
    assert {issue.code for issue in compact.issues} >= {
        "cross_series_zero_overwrites_positive", "single_series_positive_overwritten_by_zero",
    }


@pytest.mark.asyncio
async def test_revision_capture_seeds_existing_state_and_appends_only_changes() -> None:
    point_time = datetime(2025, 1, 1, tzinfo=timezone.utc)
    first_seen = datetime(2025, 2, 1, tzinfo=timezone.utc)
    changed_at = datetime(2025, 3, 1, tzinfo=timezone.utc)
    current = {
        "time": point_time,
        "series_code": "SER_ZZ_CASES",
        "geography_key": "country:ZZ:national",
        "dimension_key": "all",
        "value": 10,
        "unit": "count",
        "suppressed": False,
        "suppression_reason": None,
        "quality_status": "validated",
        "dimensions": {},
        "raw_data": {"artifact": "source.json"},
        "metadata": {"frequency": "monthly"},
        "created_at": first_seen,
        "updated_at": first_seen,
    }
    revisions: list[dict] = []

    class Result:
        def __init__(self, rows=None, rowcount=0):
            self.rows = rows or []
            self.rowcount = rowcount

        def mappings(self):
            return self

        def scalars(self):
            return self

        def all(self):
            return self.rows

    class FakeDB:
        async def execute(self, statement, *params):
            sql = str(statement)
            if getattr(statement, "is_select", False):
                rows = (
                    sorted(revisions, key=lambda row: row["recorded_at"], reverse=True)
                    if "disease_series_observation_revisions" in sql
                    else [current]
                )
                return Result(rows)
            statement.compile(dialect=postgresql.dialect())
            batch = params[0] if params else statement._multi_values[0]
            inserted = []
            for row in batch:
                key = tuple(row[column] for column in ("time", "series_code", "geography_key", "dimension_key", "recorded_at"))
                if not any(
                    tuple(existing[column] for column in ("time", "series_code", "geography_key", "dimension_key", "recorded_at")) == key
                    for existing in revisions
                ):
                    revisions.append(dict(row))
                    inserted.append(row)
            return Result([row["time"] for row in inserted], rowcount=len(inserted))

    observation = {
        key: current[key]
        for key in ("time", "series_code", "geography_key", "dimension_key")
    }
    db = FakeDB()
    assert await _persist_observation_revisions(
        db, [observation], recorded_at=first_seen, seed_current_state=True
    ) == 1
    assert revisions[0]["value"] == 10
    current["value"] = 12
    current["quality_status"] = "revised"
    current["updated_at"] = changed_at
    assert await _persist_observation_revisions(
        db, [observation], recorded_at=changed_at, seed_current_state=False
    ) == 1
    current["raw_data"] = {"artifact": "source-new.json"}
    current["metadata"] = {"frequency": "monthly", "retrieved_at": "later"}
    assert await _persist_observation_revisions(
        db, [observation], recorded_at=datetime(2025, 4, 1, tzinfo=timezone.utc), seed_current_state=False
    ) == 0
    assert [row["value"] for row in revisions] == [10, 12]
    assert [row["recorded_at"] for row in revisions] == [first_seen, changed_at]


@pytest.mark.asyncio
async def test_revision_capture_reuses_accepted_rows_without_current_lookup() -> None:
    point_time = datetime(2025, 1, 1, tzinfo=timezone.utc)
    base = {
        "time": point_time,
        "series_code": "HOLD_CO_TEST",
        "geography_key": "country:CO:source-municipality:11001",
        "dimension_key": "all",
        "value": 10,
        "unit": "count",
        "suppressed": False,
        "suppression_reason": None,
        "quality_status": "raw",
        "dimensions": {},
        "raw_data": {"SourceURL": "https://example.test/co.csv"},
        "metadata": {"frequency": "weekly"},
        "created_at": point_time,
        "updated_at": point_time,
    }
    revisions = []

    class Result:
        def __init__(self, rows=()):
            self.rows = rows

        def mappings(self):
            return self

        def scalars(self):
            return self

        def all(self):
            return self.rows

    class FakeDB:
        def __init__(self):
            self.current_selects = 0

        async def execute(self, statement, *params):
            if getattr(statement, "is_select", False):
                if "disease_series_observation_revisions" not in str(statement):
                    self.current_selects += 1
                    raise AssertionError("Accepted upsert rows must replace the current lookup")
                return Result(sorted(revisions, key=lambda row: row["recorded_at"], reverse=True))
            batch = params[0] if params else statement._multi_values[0]
            inserted = []
            for row in batch:
                key = tuple(row[column] for column in (
                    "time", "series_code", "geography_key", "dimension_key", "recorded_at",
                ))
                if not any(tuple(old[column] for column in (
                    "time", "series_code", "geography_key", "dimension_key", "recorded_at",
                )) == key for old in revisions):
                    revisions.append(dict(row))
                    inserted.append(row["time"])
            return Result(inserted)

    db = FakeDB()
    first_seen = datetime(2025, 2, 1, tzinfo=timezone.utc)
    changed_at = datetime(2025, 3, 1, tzinfo=timezone.utc)
    assert await _persist_observation_revisions(
        db, [base], recorded_at=first_seen,
        seed_current_state=False, current_rows=[base],
    ) == 1
    assert await _persist_observation_revisions(
        db, [base], recorded_at=changed_at,
        seed_current_state=False, current_rows=[base],
    ) == 0
    changed = {**base, "value": 12, "updated_at": changed_at}
    assert await _persist_observation_revisions(
        db, [changed], recorded_at=changed_at,
        seed_current_state=False, current_rows=[changed],
    ) == 1
    # A quality-ranked upsert that returns no accepted row creates no revision.
    assert await _persist_observation_revisions(
        db, [], recorded_at=changed_at,
        seed_current_state=False, current_rows=[],
    ) == 0
    assert [row["value"] for row in revisions] == [10, 12]
    assert db.current_selects == 0


@pytest.mark.asyncio
async def test_revision_capture_batches_large_source_refresh() -> None:
    point_time = datetime(2025, 1, 1, tzinfo=timezone.utc)
    observations = [
        {
            "time": point_time,
            "series_code": f"SER_ZZ_{index}",
            "geography_key": "country:ZZ:national",
            "dimension_key": "all",
        }
        for index in range(1001)
    ]

    class Result:
        def __init__(self, rows=(), rowcount=0):
            self.rows = rows
            self.rowcount = rowcount

        def mappings(self):
            return self

        def scalars(self):
            return self

        def all(self):
            return self.rows

    class FakeDB:
        def __init__(self):
            self.lookup_sizes = []
            self.insert_sizes = []

        async def execute(self, statement, *params):
            if getattr(statement, "is_select", False):
                keys = statement._where_criteria[0].right.value
                self.lookup_sizes.append(len(keys))
                if "disease_series_observation_revisions" in str(statement):
                    return Result()
                return Result([
                    {
                        **dict(zip(("time", "series_code", "geography_key", "dimension_key"), key)),
                        "value": 1,
                        "unit": "count",
                        "suppressed": False,
                        "suppression_reason": None,
                        "quality_status": "validated",
                        "dimensions": {},
                        "raw_data": {},
                        "metadata": {},
                        "created_at": point_time,
                        "updated_at": point_time,
                    }
                    for key in keys
                ])
            rows = params[0] if params else statement._multi_values[0]
            self.insert_sizes.append(len(rows))
            assert len(statement.compile(dialect=postgresql.dialect()).params) < 32767
            return Result([row["time"] for row in rows], rowcount=len(rows))

    db = FakeDB()
    assert await _persist_observation_revisions(
        db, observations, recorded_at=point_time, seed_current_state=True
    ) == 1001
    assert db.lookup_sizes == [500, 500, 500, 500, 1, 1]
    assert db.insert_sizes == [500, 500, 1]


def test_series_resolution_reuses_source_identity_across_months(monkeypatch) -> None:
    store = SeriesObservationStore()
    original = store.ontology.series_lookup
    calls = []

    def counted(**kwargs):
        calls.append(kwargs)
        return original(**kwargs)

    monkeypatch.setattr(store.ontology, "series_lookup", counted)
    rows = [
        {
            "Date": month,
            "DiseaseCode": "AIDA",
            "Cases": "7",
            "GeographyKey": f"country:{code}:national",
        }
        for code in ("BR-SP", "BR-RJ")
        for month in ("2025-01-01", "2025-02-01")
    ]
    result = store.build_observations(rows, "BR", source_id="SRC_BR_SINAN")
    assert len(result.observations) == 4
    assert len(calls) == 1
    assert len({row["geography_key"] for row in result.observations}) == 2


def test_registry_selection_forwards_nonblank_unknown_rows_to_holding() -> None:
    row = {
        "Date": "2026-08-01",
        "SourceDiseaseCode": "NEW-001",
        "RawDiseaseLabel": "Newly reported condition",
        "Cases": "7",
    }

    result = SeriesObservationStore().select_registry_rows(
        [row],
        "ZZ",
        source_id="SRC_ZZ_TEST",
    )

    assert result.rows == []
    assert result.skipped_unregistered == 1
    assert result.skipped_missing == 0
    assert result.unregistered_rows == (row,)


@pytest.mark.parametrize("status", ["source_missing", "source_unreadable", "not_applicable"])
def test_unmapped_source_missing_observation_survives_selection_without_creating_blank_facts(status) -> None:
    explicit = {
        "Date": "2026-08-01", "SourceDiseaseCode": "NEW-001",
        "RawDiseaseLabel": "Newly reported condition", "Cases": "",
        "MissingValueStatus": status,
    }
    blank = {**explicit, "SourceDiseaseCode": "NEW-002", "MissingValueStatus": ""}
    result = SeriesObservationStore().select_registry_rows(
        [explicit, blank], "ZZ", source_id="SRC_ZZ_TEST",
    )
    assert result.rows == []
    assert result.unregistered_rows == (explicit,)
    assert result.skipped_unregistered == 2


def test_registry_identity_enrichment_uses_reviewed_code_and_version() -> None:
    row = {
        "Date": "2026-07-01",
        "DiseaseCode": "2801",
        "RawDiseaseLabel": "Coronavirus SARS-CoV-2",
        "Cases": "7",
    }

    enriched = SeriesObservationStore().enrich_registry_identities(
        [row],
        "FI",
        source_id="SRC_FI_THL_TTR",
    )

    assert enriched[0]["SourceDiseaseCode"] == "2801"
    assert enriched[0]["DefinitionVersion"] == "FI_THL_TTR_reporting_group"
    assert "DefinitionVersion" not in row


def test_registry_identity_enrichment_resolves_label_only_series() -> None:
    enriched = SeriesObservationStore().enrich_registry_identities(
        [
            {
                "Date": "2026-07-01",
                "Diseases": "COVID-19",
                "Cases": "3",
            }
        ],
        "NZ",
        source_id="SRC_NZ_PHS",
    )

    assert enriched[0]["SourceDiseaseCode"] == "SER_NZ_COVID19_MONTHLY"
    assert enriched[0]["DefinitionVersion"] == "NZ_PHS_current"


def test_registry_identity_enrichment_leaves_unknown_category_unversioned() -> None:
    row = {
        "Date": "2026-07-01",
        "RawDiseaseLabel": "Newly reported condition",
        "Cases": "2",
    }

    enriched = SeriesObservationStore().enrich_registry_identities(
        [row],
        "ZZ",
        source_id="SRC_ZZ_TEST",
    )

    assert enriched == [row]


@pytest.mark.asyncio
@pytest.mark.parametrize("value,status,expected", [("7", "", 7), ("0", "", 0), ("", "source_missing", None), ("", "source_unreadable", None), ("", "not_applicable", None)])
async def test_unknown_category_builds_nonprojectable_holding_observation(value, status, expected) -> None:
    now = datetime.now(timezone.utc)
    category = SourceDiseaseCategory(
        id=41,
        category_key="CAT_SRC_ZZ_TEST_NEW_001",
        country_code="ZZ",
        source_id="SRC_ZZ_TEST",
        source_code="NEW-001",
        canonical_source_label="Newly reported condition",
        normalized_label="newly reported condition",
        definition_version="source-current",
        status="discovered",
        first_seen_at=now,
        last_seen_at=now,
        occurrence_count=1,
        ai_status="pending",
        metadata_={},
        is_active=True,
    )

    class ScalarResult:
        def __init__(self, value):
            self.value = value

        def scalar_one_or_none(self):
            return self.value

    class FakeDB:
        def __init__(self):
            self.results = iter((category, None))
            self.added = []

        async def execute(self, _statement, *params):
            return ScalarResult(next(self.results))

        def add(self, value):
            self.added.append(value)

        async def flush(self):
            return None

    db = FakeDB()
    rows = [
        {
            "Date": "2026-08-01",
            "SourceDiseaseCode": "NEW-001",
            "RawDiseaseLabel": "Newly reported condition",
            "Cases": value,
            "MissingValueStatus": status,
            "Frequency": "monthly",
        }
    ]

    observations, handled = await SeriesObservationStore()._build_holding_observations(
        db,
        [*rows, {**rows[0], "Date": "2026-09-01"}],
        "ZZ",
        source_id="SRC_ZZ_TEST",
        value_field="Cases",
        geography_key=None,
    )

    assert handled == 2
    assert len(observations) == 2
    assert observations[0]["value"] == expected
    assert observations[0]["metadata"]["missing_value_status"] == (
        "source_missing" if status == "source_unreadable" else status or None)
    assert observations[0]["metadata"].get("missing_value_reason") == (
        "source_unreadable" if status == "source_unreadable" else None)
    assert observations[0]["raw_data"]["MissingValueStatus"] == status
    assert observations[0]["metadata"]["dynamic_holding"] is True
    assert observations[0]["metadata"]["local_code"] == "NEW-001"
    holding_series = next(
        item for item in db.added if isinstance(item, DiseaseSurveillanceSeries)
    )
    assert holding_series.target_group_code == "G_UNMAPPED_SOURCE_CATEGORIES"
    assert holding_series.mapping_relation == "unmapped"
    assert holding_series.comparability == "not_comparable"


@pytest.mark.asyncio
async def test_japan_sentinel_holding_series_preserves_reporting_basis() -> None:
    now = datetime.now(timezone.utc)
    category = SourceDiseaseCategory(
        id=42,
        category_key="CAT_SRC_JP_NIID_PHARYNGOCONJUNCTIVAL",
        country_code="JP",
        source_id="SRC_JP_NIID",
        source_code="label:test-pharyngoconjunctival",
        canonical_source_label="Pharyngoconjunctival fever",
        normalized_label="pharyngoconjunctival fever",
        definition_version="source-current",
        status="discovered",
        first_seen_at=now,
        last_seen_at=now,
        occurrence_count=1,
        ai_status="pending",
        metadata_={},
        is_active=True,
    )
    existing = DiseaseSurveillanceSeries(
        series_code="HOLD_JP_PHARYNGOCONJUNCTIVAL",
        disease_id=None,
        target_group_code="G_UNMAPPED_SOURCE_CATEGORIES",
        country_code="JP",
        source_system="SRC_JP_NIID",
        source_series_code=category.source_code,
        source_label=category.canonical_source_label,
        definition_version="source-current",
        metric_type="case_notifications",
        reporting_basis="notification",
        temporal_granularity="unknown",
        unit="count",
        mapping_relation="unmapped",
        comparability="not_comparable",
        aggregation_policy="non_additive",
        availability_status="active",
        missing_value_policy="missing_is_unknown",
        is_active=True,
        metadata_={"dynamic_holding": True},
    )

    class ScalarResult:
        def __init__(self, value):
            self.value = value

        def scalar_one_or_none(self):
            return self.value

    class FakeDB:
        def __init__(self):
            self.results = iter((category, existing))

        async def execute(self, _statement, *params):
            return ScalarResult(next(self.results))

        async def flush(self):
            return None

    observations, handled = await SeriesObservationStore()._build_holding_observations(
        FakeDB(),
        [{
            "MMWRYear": "2026",
            "MMWRWeek": "40",
            "RawDiseaseLabel": category.canonical_source_label,
            "SourceDiseaseCode": category.source_code,
            "SurveillanceType": "sentinel",
            "Cases": "12",
            "GeographyKey": "country:JP-01:national",
        }],
        "JP",
        source_id="SRC_JP_NIID",
        value_field="Cases",
        geography_key=None,
    )

    assert handled == 1
    assert existing.metric_type == "sentinel_case_notifications"
    assert existing.reporting_basis == "sentinel_surveillance"
    assert existing.temporal_granularity == "weekly"
    assert existing.metadata_["surveillance_type"] == "sentinel"
    assert observations[0]["metadata"]["measure"] == "sentinel_case_notifications"
    assert observations[0]["metadata"]["frequency"] == "weekly"


@pytest.mark.asyncio
async def test_japan_mixed_surveillance_keeps_legacy_series_on_stored_majority() -> None:
    now = datetime.now(timezone.utc)
    category = SourceDiseaseCategory(
        id=43,
        category_key="CAT_SRC_JP_NIID_PERTUSSIS",
        country_code="JP",
        source_id="SRC_JP_NIID",
        source_code="label:pertussis",
        canonical_source_label="Pertussis (Whooping cough)",
        normalized_label="pertussis (whooping cough)",
        definition_version="source-current",
        status="discovered",
        first_seen_at=now,
        last_seen_at=now,
        occurrence_count=1,
        ai_status="pending",
        metadata_={},
        is_active=True,
    )
    existing = DiseaseSurveillanceSeries(
        series_code="HOLD_JP_PERTUSSIS_LEGACY",
        disease_id=None,
        target_group_code="G_UNMAPPED_SOURCE_CATEGORIES",
        country_code="JP",
        source_system="SRC_JP_NIID",
        source_series_code=category.source_code,
        source_label=category.canonical_source_label,
        definition_version="source-current",
        metric_type="case_notifications",
        reporting_basis="notification",
        temporal_granularity="unknown",
        unit="count",
        mapping_relation="unmapped",
        comparability="not_comparable",
        aggregation_policy="non_additive",
        availability_status="active",
        missing_value_policy="missing_is_unknown",
        is_active=True,
        metadata_={"dynamic_holding": True},
    )
    sentinel_code = _holding_series_code(
        "JP", category.category_key, "sentinel"
    )

    class Result:
        def __init__(self, value=None, rows=None):
            self.value = value
            self.rows = rows or []

        def scalar_one_or_none(self):
            return self.value

        def all(self):
            return self.rows

    class FakeDB:
        def __init__(self):
            self.added = []
            self.series_lookups = 0
            self.updates = []

        async def execute(self, statement, *params):
            del params
            sql = str(statement).lower()
            statement.compile(dialect=postgresql.dialect())
            if sql.startswith("update"):
                self.updates.append(sql)
                return Result()
            if "count(" in sql and "disease_series_observations" in sql:
                return Result(rows=[("all_case", 21627), ("sentinel", 3175)])
            if "disease_surveillance_series" in sql:
                self.series_lookups += 1
                return Result(existing if self.series_lookups == 1 else None)
            if "source_disease_categories" in sql:
                return Result(category)
            raise AssertionError(f"unexpected statement: {sql}")

        def add(self, value):
            self.added.append(value)

        async def flush(self):
            return None

    db = FakeDB()
    observations, handled = await SeriesObservationStore()._build_holding_observations(
        db,
        [
            {
                "MMWRYear": "2026",
                "MMWRWeek": "40",
                "RawDiseaseLabel": category.canonical_source_label,
                "SourceDiseaseCode": category.source_code,
                "SurveillanceType": "sentinel",
                "Cases": "4",
                "GeographyKey": "country:JP-01:national",
            },
            {
                "MMWRYear": "2026",
                "MMWRWeek": "40",
                "RawDiseaseLabel": category.canonical_source_label,
                "SourceDiseaseCode": category.source_code,
                "SurveillanceType": "all_case",
                "Cases": "90",
                "GeographyKey": "country:JP-01:national",
            },
        ],
        "JP",
        source_id="SRC_JP_NIID",
        value_field="Cases",
        geography_key=None,
    )

    assert handled == 2
    by_type = {
        item["metadata"]["measure"]: item["series_code"] for item in observations
    }
    assert by_type["case_notifications"] == existing.series_code
    assert by_type["sentinel_case_notifications"] == sentinel_code
    assert existing.metadata_["surveillance_type"] == "all_case"
    assert existing.metric_type == "case_notifications"
    sibling = next(item for item in db.added if isinstance(item, DiseaseSurveillanceSeries))
    assert sibling.series_code == sentinel_code
    assert sibling.metadata_["surveillance_type"] == "sentinel"
    assert any("disease_series_observations" in sql for sql in db.updates)
    assert any("disease_series_observation_revisions" in sql for sql in db.updates)


def test_quality_guard_keeps_an_isolated_reported_zero() -> None:
    report = SeriesObservationStore.assess_quality(
        [_quality_observation("SER_ONE", "2026-01-01", 0)],
        country_code="ZZ",
    )

    assert not any("zero" in issue.code for issue in report.issues)


def test_japan_mixed_holding_profiles_span_write_batches() -> None:
    store = SeriesObservationStore()
    common = {
        "MMWRYear": "2026", "MMWRWeek": "40", "Cases": "4",
        "RawDiseaseLabel": "Unmapped test condition", "SourceDiseaseCode": "test-condition",
    }
    all_case = {**common, "SurveillanceType": "all_case"}
    sentinel = {**common, "SurveillanceType": "sentinel"}
    assert store._jp_mixed_holding_profiles([all_case], "JP", "SRC_JP_NIID", "Cases") == {}
    profiles = store._jp_mixed_holding_profiles([all_case, sentinel], "JP", "SRC_JP_NIID", "Cases")
    assert len(profiles) == 1
    assert set(next(iter(profiles.values()))) == {"all_case", "sentinel"}


def test_quality_guard_quarantines_cross_series_all_zero_tail() -> None:
    observations = [
        _quality_observation(f"SER_{series}", f"2026-0{month}-01", 0)
        for month in range(1, 4)
        for series in range(5)
    ]
    history = [
        _quality_observation(f"SER_{series}", "2025-12-01", series + 1)
        for series in range(5)
    ]
    policy = SeriesObservationQualityPolicy(mode="quarantine")
    report = SeriesObservationStore.assess_quality(
        observations,
        country_code="ZZ",
        existing_observations=history,
        policy=policy,
    )

    issue = next(
        issue for issue in report.issues if issue.code == "cross_series_all_zero_tail"
    )
    assert issue.severity == "critical"
    assert issue.details["tail_period_count"] == 3
    assert issue.details["prior_stage"] == "stored_history"
    with pytest.raises(SeriesObservationQuarantinedError) as exc:
        SeriesObservationStore.enforce_quality(report, policy)
    assert exc.value.report is report


def test_quality_guard_fail_closed_rejects_short_zero_tail_but_report_mode_allows_it() -> (
    None
):
    observations = [
        _quality_observation(f"SER_{series}", f"2026-0{month}-01", 0)
        for month in range(1, 3)
        for series in range(5)
    ]
    fail_policy = SeriesObservationQualityPolicy(mode="fail_closed")
    report = SeriesObservationStore.assess_quality(
        observations,
        country_code="ZZ",
        policy=fail_policy,
    )

    assert any(
        issue.code == "cross_series_all_zero_tail_short" and issue.severity == "error"
        for issue in report.issues
    )
    with pytest.raises(SeriesObservationQualityError):
        SeriesObservationStore.enforce_quality(report, fail_policy)
    SeriesObservationStore.enforce_quality(
        report, SeriesObservationQualityPolicy(mode="report")
    )


def test_quality_guard_reports_batch_and_projected_series_gaps() -> None:
    observations = [
        _quality_observation("SER_GAPPED", "2026-01-01", 2),
        _quality_observation("SER_GAPPED", "2026-03-01", 3),
    ]
    report = SeriesObservationStore.assess_quality(
        observations,
        country_code="ZZ",
    )

    by_code = {issue.code: issue for issue in report.issues}
    assert by_code["incoming_batch_period_gap"].stage == "pre_save"
    projected = by_code["projected_series_time_gap"]
    assert projected.stage == "projected_post_save"
    assert projected.details["missing_period_count"] == 1
    assert projected.details["gap_examples"][0]["time"].startswith("2026-02-01")


def test_required_registry_coverage_fails_closed_for_one_unmatched_row() -> None:
    policy = SeriesObservationQualityPolicy(
        mode="quarantine", registry_coverage="required"
    )
    report = SeriesObservationStore.assess_quality(
        [],
        country_code="ZZ",
        source_row_count=1,
        skipped_unmatched=1,
        policy=policy,
    )

    issue = next(
        item
        for item in report.issues
        if item.code == "required_registry_coverage_incomplete"
    )
    assert issue.severity == "critical"
    assert issue.details["skipped_unmatched"] == 1
    with pytest.raises(SeriesObservationQuarantinedError):
        SeriesObservationStore.enforce_quality(report, policy)


def test_required_registry_coverage_fails_closed_for_one_invalid_row() -> None:
    policy = SeriesObservationQualityPolicy(
        mode="quarantine", registry_coverage="required"
    )
    report = SeriesObservationStore.assess_quality(
        [_quality_observation("SER_VALID", "2026-01-01", 2)],
        country_code="ZZ",
        source_row_count=2,
        skipped_invalid=1,
        policy=policy,
    )

    issue = next(
        item
        for item in report.issues
        if item.code == "required_registry_coverage_incomplete"
    )
    assert issue.severity == "critical"
    assert issue.details["skipped_invalid"] == 1
    with pytest.raises(SeriesObservationQuarantinedError):
        SeriesObservationStore.enforce_quality(report, policy)


def test_legacy_only_source_is_explicitly_exempt_from_registry_coverage() -> None:
    policy = SeriesObservationQualityPolicy(
        mode="quarantine", registry_coverage="legacy_only"
    )
    report = SeriesObservationStore.assess_quality(
        [],
        country_code="ZZ",
        source_row_count=1,
        skipped_unmatched=1,
        policy=policy,
    )

    assert report.issues == ()
    SeriesObservationStore.enforce_quality(report, policy)


def test_single_series_destructive_revision_is_quarantined_unless_authoritative() -> None:
    history = [_quality_observation("SER_ONE", "2026-01-01", 100)]
    incoming = [_quality_observation("SER_ONE", "2026-01-01", 0)]
    policy = SeriesObservationQualityPolicy(mode="quarantine")
    report = SeriesObservationStore.assess_quality(
        incoming,
        country_code="ZZ",
        existing_observations=history,
        policy=policy,
    )

    assert any(
        item.code == "single_series_positive_overwritten_by_zero"
        and item.severity == "critical"
        for item in report.issues
    )
    with pytest.raises(SeriesObservationQuarantinedError):
        SeriesObservationStore.enforce_quality(report, policy)

    incoming[0]["metadata"]["authoritative_revision"] = True
    authoritative = SeriesObservationStore.assess_quality(
        incoming,
        country_code="ZZ",
        existing_observations=history,
        policy=policy,
    )
    assert not any(
        "revision" in item.code or "overwritten" in item.code
        for item in authoritative.issues
    )


def test_us_case_status_components_keep_distinct_series_identities() -> None:
    store = SeriesObservationStore()
    rows = [
        {
            "Date": "2026-07-04",
            "DiseaseCode": "10105",
            "RawDiseaseLabel": "Hepatitis B, chronic, Confirmed",
            "ReportingArea": "US RESIDENTS",
            "Cases": "4",
        },
        {
            "Date": "2026-07-04",
            "DiseaseCode": "10105",
            "RawDiseaseLabel": "Hepatitis B, chronic, Probable",
            "ReportingArea": "US RESIDENTS",
            "Cases": "2",
        },
    ]

    result = store.build_observations(rows, "US", source_id="SRC_US_NNDSS")

    assert result.skipped_ambiguous == 0
    assert {row["series_code"] for row in result.observations} == {
        "SER_US_CHRONIC_HEPATITIS_B_CONFIRMED",
        "SER_US_CHRONIC_HEPATITIS_B_PROBABLE",
    }
    assert {
        (row["time"], row["series_code"], row["geography_key"], row["dimension_key"])
        for row in result.observations
    } == {
        (
            row["time"],
            row["series_code"],
            "country:US:national",
            "all",
        )
        for row in result.observations
    }


def test_code_without_case_status_is_rejected_as_ambiguous() -> None:
    result = SeriesObservationStore().build_observations(
        [{"Date": "2026-07-04", "DiseaseCode": "10105", "Cases": "4"}],
        "US",
        source_id="SRC_US_NNDSS",
    )

    assert result.observations == []
    assert result.skipped_ambiguous == 1


def test_au_acquisition_series_and_suppression_are_preserved() -> None:
    rows = [
        {
            "Date": "2026-06-01",
            "RawDiseaseLabel": "Hepatitis C (newly acquired)",
            "Cases": "12",
            "DatasetStatus": "preliminary",
        },
        {
            "Date": "2026-06-01",
            "RawDiseaseLabel": "Hepatitis C (unspecified)",
            "Cases": "*",
        },
    ]

    result = SeriesObservationStore().build_observations(
        rows, "AU", source_id="SRC_AU_NINDSS"
    )

    assert [row["series_code"] for row in result.observations] == [
        "SER_AU_HEPATITIS_C_NEW",
        "SER_AU_HEPATITIS_C_UNSPECIFIED",
    ]
    assert result.observations[0]["quality_status"] == "provisional"
    assert result.observations[1]["suppressed"] is True
    assert result.observations[1]["value"] is None


def test_numeric_threshold_suppression_is_not_treated_as_invalid() -> None:
    result = SeriesObservationStore().build_observations(
        [
            {
                "Date": "2026-06-01",
                "RawDiseaseLabel": "Hepatitis C (unspecified)",
                "Cases": "<10",
            }
        ],
        "AU",
        source_id="SRC_AU_NINDSS",
    )

    assert result.skipped_invalid == 0
    assert len(result.observations) == 1
    assert result.observations[0]["suppressed"] is True
    assert result.observations[0]["value"] is None
    assert result.observations[0]["raw_data"]["Cases"] == "<10"


def test_revised_quality_outranks_provisional_marker() -> None:
    result = SeriesObservationStore().build_observations(
        [
            {
                "Date": "2026-06-01",
                "RawDiseaseLabel": "Hepatitis C (newly acquired)",
                "Cases": "12",
                "DatasetStatus": "revised preliminary release",
            }
        ],
        "AU",
        source_id="SRC_AU_NINDSS",
    )

    assert result.observations[0]["quality_status"] == "revised"
    assert result.observations[0]["metadata"]["authoritative_revision"] is True


def test_source_data_status_marks_open_month_provisional() -> None:
    assert _quality_status({"DataStatus": "provisional"}) == "provisional"


def test_cn_code_and_local_label_resolve_reported_aggregate_and_subtype() -> None:
    result = SeriesObservationStore().build_observations(
        [
            {
                "Date": "2023-08-01",
                "Diseases": "Hepatitis",
                "DiseasesCN": "病毒性肝炎",
                "Cases": "100",
            },
            {
                "Date": "2023-08-01",
                "Diseases": "Hepatitis B",
                "DiseasesCN": "乙型肝炎",
                "Cases": "60",
            },
            {
                "Date": "2023-08-01",
                "Diseases": "Other hepatitis",
                "DiseasesCN": "肝炎（未分型）",
                "Cases": "4",
            },
        ],
        "CN",
        source_id="SRC_CN_CDC",
    )

    assert [item["series_code"] for item in result.observations] == [
        "SER_CN_VIRAL_HEPATITIS",
        "SER_CN_HEPATITIS_B_UNSPECIFIED_COURSE",
        "SER_CN_UNSPECIFIED_VIRAL_HEPATITIS",
    ]


def test_jp_week_fields_generate_utc_week_end_and_national_geography() -> None:
    result = SeriesObservationStore().build_observations(
        [
            {
                "MMWRYear": "2025",
                "MMWRWeek": "1",
                "ReportingArea": "総数",
                "RawDiseaseLabel": "AIDS",
                "Current week": "2",
            },
            {
                "Current MMWR Year": "2025",
                "MMWR WEEK": "2",
                "Reporting Area": "全国",
                "Disease": "AIDS",
                "Current week": "3",
            },
        ],
        "JP",
        source_id="SRC_JP_NIID",
        value_field="Current week",
    )

    assert result.skipped_invalid == 0
    assert [row["time"] for row in result.observations] == [
        datetime(2025, 1, 5, tzinfo=timezone.utc),
        datetime(2025, 1, 12, tzinfo=timezone.utc),
    ]
    assert {row["series_code"] for row in result.observations} == {"SER_JP_AIDS_WEEKLY"}
    assert {row["geography_key"] for row in result.observations} == {
        "country:JP:national"
    }
    assert [row["value"] for row in result.observations] == [2.0, 3.0]


def test_jp_iso_week_year_boundary_does_not_collapse_week_53_and_week_1() -> None:
    result = SeriesObservationStore().build_observations(
        [
            {
                "Current MMWR Year": "2015",
                "MMWR WEEK": "53",
                "Disease": "AIDS",
                "Current week": "18",
            },
            {
                "Current MMWR Year": "2016",
                "MMWR WEEK": "1",
                "Disease": "AIDS",
                "Current week": "11",
            },
        ],
        "JP",
        source_id="SRC_JP_NIID",
        value_field="Current week",
        geography_key="country:JP:national",
    )

    assert result.skipped_invalid == 0
    assert [row["time"] for row in result.observations] == [
        datetime(2016, 1, 3, tzinfo=timezone.utc),
        datetime(2016, 1, 10, tzinfo=timezone.utc),
    ]


def test_us_hiv_source_absence_does_not_become_a_zero_observation() -> None:
    result = SeriesObservationStore().build_observations(
        [
            {
                "Date": "2026-06-01",
                "RawDiseaseLabel": "HIV infection",
                "Cases": "0",
            }
        ],
        "US",
        source_id="SRC_US_NNDSS",
    )

    assert result.observations == []
    assert result.skipped_unmatched == 1


def test_historical_aids_series_is_bounded_and_numeric_zero_is_retained() -> None:
    store = SeriesObservationStore()
    in_range = store.build_observations(
        [
            {
                "Date": "2022-12-31",
                "RawDiseaseLabel": "AIDS classifications",
                "Cases": 0,
            }
        ],
        "US",
        source_id="SRC_US_NHSS",
    )
    out_of_range = store.build_observations(
        [
            {
                "Date": "2023-12-31",
                "RawDiseaseLabel": "AIDS classifications",
                "Cases": 1,
            }
        ],
        "US",
        source_id="SRC_US_NHSS",
    )

    assert in_range.observations[0]["value"] == 0.0
    assert out_of_range.observations == []
    assert out_of_range.skipped_unmatched == 1


def test_dimensions_use_bounded_hash_and_source_geography() -> None:
    result = SeriesObservationStore().build_observations(
        [
            {
                "Date": "2026-07-04",
                "RawDiseaseLabel": "Hepatitis C (newly acquired)",
                "Cases": "2",
                "ReportingArea": "Queensland",
                "Geocode": "QLD",
                "Dimensions": '{"sex":"female","age":"20-29"}',
            }
        ],
        "AU",
        source_id="SRC_AU_NINDSS",
    )

    observation = result.observations[0]
    assert observation["geography_key"] == "country:AU:source-area:QLD"
    assert observation["dimension_key"].startswith("sha256:")
    assert len(observation["dimension_key"]) == 71
    assert observation["dimensions"] == {"sex": "female", "age": "20-29"}


@pytest.mark.parametrize("reporting_area", ["US RESIDENTS", "U.S. Residents"])
def test_us_resident_aliases_are_resolved_as_national_for_nndss(
    reporting_area: str,
) -> None:
    result = SeriesObservationStore().build_observations(
        [
            {
                "Date": "2026-07-04",
                "Source": "US CDC NNDSS",
                "RawDiseaseLabel": "Hepatitis A, Confirmed",
                "ReportingArea": reporting_area,
                "Cases": "2",
            }
        ],
        "US",
        source_id={
            "US CDC NNDSS": "SRC_US_NNDSS",
            "US CDC NHSS": "SRC_US_NHSS",
        },
    )

    assert result.observations[0]["geography_key"] == "country:US:national"


def test_nndss_total_and_us_residents_have_distinct_natural_keys() -> None:
    result = SeriesObservationStore().build_observations(
        [
            {
                "Date": "2026-07-04",
                "Source": "US CDC NNDSS",
                "RawDiseaseLabel": "Hepatitis A, Confirmed",
                "ReportingArea": "TOTAL",
                "PopulationScope": (
                    "nndss_total_including_us_residents_territories_"
                    "and_non_us_residents"
                ),
                "Cases": "3",
            },
            {
                "Date": "2026-07-04",
                "Source": "US CDC NNDSS",
                "RawDiseaseLabel": "Hepatitis A, Confirmed",
                "ReportingArea": "US RESIDENTS",
                "PopulationScope": "us_residents_excluding_territories",
                "Cases": "2",
            },
        ],
        "US",
        source_id={
            "US CDC NNDSS": "SRC_US_NNDSS",
            "US CDC NHSS": "SRC_US_NHSS",
        },
    )

    assert len(result.observations) == 2
    assert {
        (observation["geography_key"], observation["value"])
        for observation in result.observations
    } == {
        ("source:SRC_US_NNDSS:reporting-area:total", 3.0),
        ("country:US:national", 2.0),
    }
    assert {
        observation["metadata"]["population_scope"]
        for observation in result.observations
    } == {
        "nndss_total_including_us_residents_territories_and_non_us_residents",
        "us_residents_excluding_territories",
    }


def test_registry_row_selection_omits_unregistered_and_blank_but_keeps_invalid() -> None:
    rows = [
        {
            "Date": "2026-07-04",
            "RawDiseaseLabel": "Hepatitis A, Confirmed",
            "ReportingArea": "US RESIDENTS",
            "Cases": "2",
        },
        {
            "Date": "2026-07-04",
            "RawDiseaseLabel": "Hepatitis A, Confirmed",
            "ReportingArea": "TOTAL",
            "Cases": "",
        },
        {
            "Date": "2026-07-04",
            "RawDiseaseLabel": "Hepatitis A, Confirmed",
            "ReportingArea": "TOTAL",
            "Cases": "not-a-number",
        },
        {
            "Date": "2026-07-04",
            "RawDiseaseLabel": "An unregistered NNDSS condition",
            "ReportingArea": "US RESIDENTS",
            "Cases": "7",
        },
    ]

    selected = SeriesObservationStore().select_registry_rows(
        rows,
        "US",
        source_id="SRC_US_NNDSS",
    )

    assert selected.rows == [rows[0], rows[2]]
    assert selected.skipped_missing == 1
    assert selected.skipped_unregistered == 1
    built = SeriesObservationStore().build_observations(
        selected.rows, "US", source_id="SRC_US_NNDSS"
    )
    assert built.skipped_invalid == 1


def test_unknown_nndss_reporting_area_fails_closed() -> None:
    with pytest.raises(ValueError, match="Unsupported SRC_US_NNDSS ReportingArea"):
        SeriesObservationStore().build_observations(
            [
                {
                    "Date": "2026-07-04",
                    "RawDiseaseLabel": "Hepatitis A, Confirmed",
                    "ReportingArea": "UNKNOWN AGGREGATE",
                    "Cases": "2",
                }
            ],
            "US",
            source_id="SRC_US_NNDSS",
        )


@pytest.mark.parametrize(
    ("reporting_area", "conflicting_key"),
    [
        ("TOTAL", "country:US:national"),
        ("U.S. Residents", "source:SRC_US_NNDSS:reporting-area:total"),
    ],
)
def test_explicit_geography_cannot_override_nndss_source_scope(
    reporting_area: str,
    conflicting_key: str,
) -> None:
    with pytest.raises(ValueError, match="Explicit geography_key conflicts"):
        SeriesObservationStore().build_observations(
            [
                {
                    "Date": "2026-07-04",
                    "RawDiseaseLabel": "Hepatitis A, Confirmed",
                    "ReportingArea": reporting_area,
                    "GeographyKey": conflicting_key,
                    "Cases": "2",
                }
            ],
            "US",
            source_id="SRC_US_NNDSS",
        )


def test_batch_geography_cannot_override_nndss_source_scope() -> None:
    with pytest.raises(ValueError, match="Batch geography_key conflicts"):
        SeriesObservationStore().build_observations(
            [
                {
                    "Date": "2026-07-04",
                    "RawDiseaseLabel": "Hepatitis A, Confirmed",
                    "ReportingArea": "TOTAL",
                    "Cases": "2",
                }
            ],
            "US",
            source_id="SRC_US_NNDSS",
            geography_key="country:US:national",
        )


def test_nhss_total_remains_us_national() -> None:
    result = SeriesObservationStore().build_observations(
        [
            {
                "Date": "2024-12-31",
                "Source": "US CDC NHSS",
                "RawDiseaseLabel": (
                    "HIV diagnoses among persons aged 13 years and older"
                ),
                "ReportingArea": "TOTAL",
                "Cases": "38434",
            }
        ],
        "US",
        source_id={
            "US CDC NNDSS": "SRC_US_NNDSS",
            "US CDC NHSS": "SRC_US_NHSS",
        },
    )

    assert result.observations[0]["geography_key"] == "country:US:national"


def test_conflicting_duplicate_natural_key_fails_closed() -> None:
    with pytest.raises(ValueError, match="Conflicting source rows"):
        SeriesObservationStore().build_observations(
            [
                {
                    "Date": "2026-07-04",
                    "RawDiseaseLabel": "Hepatitis A, Confirmed",
                    "ReportingArea": "US RESIDENTS",
                    "Cases": "2",
                },
                {
                    "Date": "2026-07-04",
                    "RawDiseaseLabel": "Hepatitis A, Confirmed",
                    "ReportingArea": "US RESIDENTS",
                    "Cases": "3",
                },
            ],
            "US",
            source_id="SRC_US_NNDSS",
        )


def test_same_value_series_aliases_share_one_observation() -> None:
    result = SeriesObservationStore().build_observations(
        [
            {
                "Date": "2023-11-11",
                "RawDiseaseLabel": "Hepatitis A, Confirmed",
                "ReportingArea": "US RESIDENTS",
                "Cases": "15",
                "SortOrder": "20234503081",
            },
            {
                "Date": "2023-11-11",
                "RawDiseaseLabel": "Hepatitis, A, acute",
                "ReportingArea": "US RESIDENTS",
                "Cases": "15",
                "SortOrder": "20234503710",
            },
        ],
        "US",
        source_id="SRC_US_NNDSS",
    )

    assert len(result.observations) == 1
    assert result.observations[0]["value"] == 15
    assert result.observations[0]["geography_key"] == "country:US:national"


def test_non_finite_values_are_not_written_to_numeric_or_json_fields() -> None:
    store = SeriesObservationStore()
    invalid_value = store.build_observations(
        [
            {
                "Date": "2026-07-04",
                "RawDiseaseLabel": "Hepatitis A, Confirmed",
                "Cases": "NaN",
            }
        ],
        "US",
        source_id="SRC_US_NNDSS",
    )
    valid_value = store.build_observations(
        [
            {
                "Date": "2026-07-04",
                "RawDiseaseLabel": "Hepatitis A, Confirmed",
                "ReportingArea": "US RESIDENTS",
                "Cases": "2",
                "Deaths": float("nan"),
            }
        ],
        "US",
        source_id="SRC_US_NNDSS",
    )

    assert invalid_value.observations == []
    assert invalid_value.skipped_invalid == 1
    assert valid_value.observations[0]["raw_data"]["Deaths"] is None


@pytest.mark.asyncio
async def test_save_rows_builds_metadata_safe_postgresql_upsert(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class ScalarResult:
        @staticmethod
        def scalars():
            return ["SER_US_NHSS_HIV_ANNUAL"]

        class _Mappings:
            @staticmethod
            def all():
                return []

        @staticmethod
        def mappings():
            return ScalarResult._Mappings()

    class FakeDB:
        def __init__(self) -> None:
            self.upserts = []

        async def execute(self, statement, *params):
            if getattr(statement, "is_select", False):
                return ScalarResult()
            # Compilation catches the DeclarativeBase.metadata collision that
            # previously made this path fail before reaching PostgreSQL.
            statement.compile(dialect=postgresql.dialect())
            self.upserts.append(statement)

            class WriteResult:
                @staticmethod
                def scalars():
                    class Values:
                        @staticmethod
                        def all():
                            return ["SER_US_NHSS_HIV_ANNUAL"]

                    return Values()

            return WriteResult()

    db = FakeDB()
    locked_sessions = []

    async def acquire_lock(session, country_code) -> None:
        locked_sessions.append(session)

    monkeypatch.setattr(
        "src.data.storage.series_observation_store."
        "acquire_country_data_mutation_lock",
        acquire_lock,
    )
    result = await SeriesObservationStore().save_rows(
        db,
        [
            {
                "Date": "2024-12-31",
                "RawDiseaseLabel": (
                    "HIV diagnoses among persons aged 13 years and older"
                ),
                "Cases": "38434",
            }
        ],
        "US",
        source_id="SRC_US_NHSS",
    )

    assert result.upserted == 1
    assert locked_sessions == [db]
    assert len(db.upserts) == 1
    compiled = str(db.upserts[0].compile(dialect=postgresql.dialect()))
    assert "DO UPDATE" in compiled
    assert "WHERE" in compiled
    assert "quality_status" in compiled


@pytest.mark.asyncio
async def test_save_rows_reuses_accepted_upsert_snapshot_for_revision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    revision_calls = []
    upserts = []

    async def capture_revisions(_db, observations, **options):
        revision_calls.append((list(observations), options))
        return 0

    monkeypatch.setattr(
        "src.data.storage.series_observation_store._persist_observation_revisions",
        capture_revisions,
    )

    class Result:
        def __init__(self, values=()):
            self.values = values

        def __iter__(self):
            return iter(self.values)

        def scalars(self):
            return self

        def mappings(self):
            return self

        def all(self):
            return self.values

    class FakeDB:
        async def execute(self, statement, *params):
            if getattr(statement, "is_select", False):
                return Result(["SER_US_NHSS_HIV_ANNUAL"])
            upserts.append(statement)
            accepted = dict(params[0][0])
            return Result([accepted])

    result = await SeriesObservationStore().save_rows(
        FakeDB(),
        [{
            "Date": "2024-12-31",
            "RawDiseaseLabel": "HIV diagnoses among persons aged 13 years and older",
            "Cases": "38434",
        }],
        "US", source_id="SRC_US_NHSS",
        quality_policy=SeriesObservationQualityPolicy(mode="off"),
        reuse_upsert_rows_for_revisions=True,
    )

    assert result.upserted == 1
    assert len(upserts[0]._returning) > 1
    assert len(revision_calls) == 2
    assert revision_calls[0][1]["seed_current_state"] is True
    post_rows, post_options = revision_calls[1]
    assert post_options["seed_current_state"] is False
    assert post_rows == post_options["current_rows"]
    assert post_rows[0]["value"] == 38434


@pytest.mark.asyncio
@pytest.mark.parametrize("reuse_upsert_rows", [False, True])
async def test_save_rows_reports_only_rows_postgres_actually_affected(reuse_upsert_rows) -> None:
    class Result:
        def __init__(self, values):
            self.values = values

        def scalars(self):
            return self

        def __iter__(self):
            return iter(self.values)

        def all(self):
            return self.values

        def mappings(self):
            return Result([])

    class FakeDB:
        async def execute(self, statement, *params):
            if getattr(statement, "is_select", False):
                return Result(["SER_US_NHSS_HIV_ANNUAL"])
            # Simulate ON CONFLICT ... DO UPDATE WHERE rejecting a lower-quality
            # incoming row: PostgreSQL RETURNING contains no affected row.
            return Result([])

    result = await SeriesObservationStore().save_rows(
        FakeDB(),
        [
            {
                "Date": "2024-12-31",
                "RawDiseaseLabel": (
                    "HIV diagnoses among persons aged 13 years and older"
                ),
                "Cases": "38434",
            }
        ],
        "US",
        source_id="SRC_US_NHSS",
        quality_policy=SeriesObservationQualityPolicy(mode="off"),
        reuse_upsert_rows_for_revisions=reuse_upsert_rows,
    )

    assert result.upserted == 0


@pytest.mark.parametrize("value,status,expected", [("0", "", 0), ("", "source_missing", None), ("", "source_unreadable", None), ("", "not_applicable", None)])
def test_registered_explicit_null_status_survives_without_creating_blank_facts(value, status, expected):
    row = {"Date": "2026-07-01", "DiseaseCode": "2801", "Cases": value,
           "RawDiseaseLabel": "Coronavirus SARS-CoV-2", "MissingValueStatus": status}
    store = SeriesObservationStore()
    selected = store.select_registry_rows([row, {**row, "Cases": "", "MissingValueStatus": ""}],
                                           "FI", source_id="SRC_FI_THL_TTR")
    assert selected.rows == [row]
    assert selected.skipped_missing == 1
    built = store.build_observations(selected.rows, "FI", source_id="SRC_FI_THL_TTR")
    assert len(built.observations) == 1
    assert built.observations[0]["value"] == expected
    assert built.observations[0]["metadata"]["missing_value_status"] == (
        "source_missing" if status == "source_unreadable" else status or None)
    assert built.observations[0]["metadata"].get("missing_value_reason") == (
        "source_unreadable" if status == "source_unreadable" else None)
    assert built.observations[0]["raw_data"]["MissingValueStatus"] == status


@pytest.mark.asyncio
async def test_save_rows_allows_all_superseded_cache_fallback_batch_under_required_coverage() -> None:
    store = SeriesObservationStore()
    row = {
        "Date": "2024-12-31",
        "RawDiseaseLabel": "HIV diagnoses among persons aged 13 years and older",
        "Cases": "38434",
        "SourceFreshness": "cache_fallback",
    }
    built = store.build_observations([row], "US", source_id="SRC_US_NHSS")
    assert len(built.observations) == 1
    obs = built.observations[0]
    existing_identity = (
        obs["time"],
        obs["series_code"],
        obs["geography_key"],
        obs["dimension_key"],
        None,
    )

    class Result:
        def __init__(self, values):
            self.values = values

        def scalars(self):
            return self

        def __iter__(self):
            return iter(self.values)

        def all(self):
            return self.values

    writes = []

    class FakeDB:
        def __init__(self):
            self.select_calls = 0

        async def execute(self, statement, *params):
            if getattr(statement, "is_select", False):
                self.select_calls += 1
                if self.select_calls == 1:
                    return Result([obs["series_code"]])
                return Result([existing_identity])
            writes.append(statement)
            return Result([])

    policy = SeriesObservationQualityPolicy(
        mode="quarantine", registry_coverage="required"
    )
    result = await store.save_rows(
        FakeDB(),
        [row],
        "US",
        source_id="SRC_US_NHSS",
        quality_policy=policy,
    )

    assert result.upserted == 0
    assert result.publication_changes == ()
    assert result.quality_report.issues == ()
    assert writes == []


def test_required_registry_coverage_still_fails_when_unmatched_rows_accompany_superseded_rows() -> None:
    policy = SeriesObservationQualityPolicy(
        mode="quarantine", registry_coverage="required"
    )
    report = SeriesObservationStore.assess_quality(
        [],
        country_code="JP",
        source_row_count=2,
        resolved_observation_count=1,
        skipped_unmatched=1,
        policy=policy,
    )

    assert any(
        issue.code == "required_registry_coverage_incomplete"
        for issue in report.issues
    )
    with pytest.raises(SeriesObservationQuarantinedError):
        SeriesObservationStore.enforce_quality(report, policy)
