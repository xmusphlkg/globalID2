"""Database-to-filesystem orchestration for the static site data export."""

import asyncio
import json
import time
from collections import defaultdict
from pathlib import Path

from src.generation.site_export import countries as _country_exports

from src.core.config import get_config
from src.core.country_library import expand_country_scopes, get_standard_country_codes
from src.core.data_share import (
    derive_github_raw_base_url,
    get_data_share_repo_branch,
    get_data_share_repo_url,
)
from src.core.database import get_db
from src.generation.direct_download_files import (
    DEFAULT_TARGET_FILE_BYTES,
    build_direct_download_files,
)
from src.generation.site_data_about import (
    build_about_snapshot,
    build_country_source_info,
    resolve_snapshot_version,
)
from src.generation.site_data_catalogue import (
    enrich_diseases_with_ontology,
    load_standard_diseases,
    validate_record_catalogue_coverage,
)
from src.generation.site_data_database import (
    ensure_site_export_database_ready as _ensure_site_export_database_ready,
)
from src.generation.site_data_knowledge import (
    apply_country_brief_fields,
    build_disease_knowledge_fields,
)
from src.generation.site_data_literature import (
    attach_surveillance_evidence,
    collect_literature_export,
    write_literature_artifacts,
)
from src.generation.site_data_queries import (
    fetch_countries,
    fetch_country_briefs,
    fetch_country_frequency_meta,
    fetch_disease_export_layers,
    fetch_disease_knowledge_briefs,
    fetch_report_detail,
    fetch_reports,
    has_population_table,
    has_table,
)
from src.generation.site_data_views import (
    _country_series_data_layer_summary,
    _data_layer_summary,
    build_country_data,
    build_country_data_from_published_series,
    build_country_site_data,
    build_country_source_series_data,
    build_disease_data,
    build_disease_data_from_country_series,
    build_disease_site_data,
    frequency_meta_from_granularities,
    resolve_country_display_names,
)
from src.generation.site_data_writer import (
    existing_site_export_has_content,
    prepare_site_output_dirs,
    remove_stale_json_files,
    write_compact_json,
    write_pretty_json,
)
from src.generation.surveillance_data_export import country_summary, disease_summary
from src.generation.site_data_dependencies import (
    changed_diseases as _changed_dependency_diseases,
    country_inputs as _country_dependency_inputs,
    load_receipt as _load_dependency_receipt,
    save_receipt as _save_dependency_receipt,
)
from src.generation.site_subdivision_maps import (
    fetch_map_populations, parent_code as subdivision_parent_code, write_subdivision_maps,
)
from src.generation.country_projection_inputs import (
    attach_inputs as _attach_country_projection_inputs,
    merge_country_diseases as _merge_country_diseases,
    precise_disease_scope as _precise_disease_scope,
)
from src.knowledge.catalogue import should_generate_public_disease_page
from src.ontology import load_disease_ontology
from src.services.situation_notices.snapshot import latest_situation_snapshot

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_OUTPUT = ROOT / "astro-site" / "src" / "data"
DEFAULT_PUBLIC_SITE_DATA_OUTPUT = ROOT / "astro-site" / "public" / "site-data"
DEFAULT_DIRECT_DOWNLOAD_OUTPUT = ROOT / "exports" / "site-downloads"
DEFAULT_DOWNLOAD_MANIFEST = ROOT / "astro-site" / "src" / "data" / "downloads.json"
DEFAULT_DOWNLOAD_REPO_URL = get_data_share_repo_url()
PUBLISH_HASH_MANIFEST = "publish-hashes.json"
DEFAULT_DIRECT_DOWNLOAD_BRANCH = get_data_share_repo_branch()
DEFAULT_DIRECT_DOWNLOAD_URL_BASE = derive_github_raw_base_url(
    DEFAULT_DOWNLOAD_REPO_URL,
    DEFAULT_DIRECT_DOWNLOAD_BRANCH,
)

_ICELAND_SCOPE_MARKERS = {
    "is_doh_annual": ("annual:", "ser_is_doh_annual"),
    "is_doh_sti": ("sti:", "ser_is_doh_sti"),
    "is_doh_respiratory": ("respiratory:", "ser_is_doh_respiratory"),
    "is_doh_history": ("ser_is_history", "is_history_"),
    "is_doh_legacy_icd": ("ser_is_legacy_icd", "is_legacy_icd_"),
}


def _group_records_by_disease(
    records_by_country: dict[str, list],
) -> dict[str, dict[str, list]]:
    return _country_exports._group_records_by_disease(
        records_by_country,
    )


def _records_for_disease(
    grouped_by_country: dict[str, dict[str, list]],
    disease_id: str,
) -> dict[str, list]:
    return _country_exports._records_for_disease(
        grouped_by_country, disease_id,
    )


def _release_projected_country_rows(result: dict) -> dict:
    return _country_exports._release_projected_country_rows(
        result,
    )


def _retain_observed_iceland_sources(
    source_info: dict,
    country_data: dict,
) -> dict:
    return _country_exports._retain_observed_iceland_sources(
        source_info, country_data,
        scope_markers=_ICELAND_SCOPE_MARKERS,
    )


def _read_publish_hash_manifest(output_dir: Path) -> dict[str, str] | None:
    payload = _read_json_file(output_dir / PUBLISH_HASH_MANIFEST, None)
    if not isinstance(payload, dict) or not isinstance(payload.get("countries"), dict):
        return None
    from src.generation.public_series_store import PROJECTION_VERSION

    if payload.get("projection_version") != PROJECTION_VERSION:
        return None
    return {
        str(code): str(value)
        for code, value in payload["countries"].items()
        if value
    }


def _country_hash_from_snapshot(output_dir: Path, country_code: str) -> str | None:
    country_data = _read_json_file(
        output_dir / "countries" / f"{country_code.lower()}.json",
        None,
    )
    if not isinstance(country_data, dict):
        return None
    stamped = country_data.get("publish_content_hash")
    if isinstance(stamped, str) and len(stamped) == 64:
        return stamped
    from src.generation.public_series_store import country_hash_from_disease_series

    try:
        return country_hash_from_disease_series(
            country_code,
            country_data.get("disease_series") or {},
        )
    except ValueError:
        return None


def _local_publish_hashes(output_dir: Path, country_codes: list[str]) -> dict[str, str] | None:
    """Return snapshot curve hashes, or None when there is no snapshot to compare."""

    if not (output_dir / "meta.json").is_file():
        return None
    hashes = dict(_read_publish_hash_manifest(output_dir) or {})
    missing = [code for code in country_codes if code not in hashes]
    if not missing:
        return hashes
    print(
        f"  Comparing published curve hashes with {len(missing)} country snapshots…",
        flush=True,
    )
    for index, code in enumerate(missing, start=1):
        hashed = _country_hash_from_snapshot(output_dir, code)
        if hashed is not None:
            hashes[code] = hashed
        if index % 25 == 0 or index == len(missing):
            print(
                f"  Snapshot curve hashes {index}/{len(missing)}",
                flush=True,
            )
    return hashes


def _report_update_marker(report: dict) -> str | None:
    return str(report.get("updated_at") or report.get("created_at") or "") or None


async def _collect_report_exports(
    session,
    output_dir: Path,
    public_site_data_dir: Path,
    *,
    incremental: bool,
) -> tuple[list[dict], dict[int, dict]]:
    """Refresh the report index each release and fetch only changed details."""

    reports = await fetch_reports(session)
    if not isinstance(reports, list):
        reports = []
    cached_index = _read_json_file(output_dir / "reports" / "index.json", [])
    if not isinstance(cached_index, list):
        cached_index = []
    cached_by_id = {
        str(item.get("id")): item
        for item in cached_index
        if isinstance(item, dict) and item.get("id") is not None
    }
    details: dict[int, dict] = {}
    for report in reports:
        if not isinstance(report, dict) or report.get("id") is None:
            continue
        report_id = int(report["id"])
        detail_path = output_dir / "reports" / f"{report_id}.json"
        public_detail_path = public_site_data_dir / "reports" / f"{report_id}.json"
        previous = cached_by_id.get(str(report_id)) or {}
        changed = (
            not incremental
            or not detail_path.is_file()
            or not public_detail_path.is_file()
            or _report_update_marker(previous) != _report_update_marker(report)
        )
        if not changed:
            continue
        detail = await fetch_report_detail(session, report_id)
        if isinstance(detail, dict):
            details[report_id] = detail
    return reports, details


async def export_reports_only(
    output_dir: Path = DEFAULT_OUTPUT,
    public_site_data_dir: Path = DEFAULT_PUBLIC_SITE_DATA_OUTPUT,
) -> None:
    """Refresh report artifacts without querying/rebuilding other data sources."""
    async with get_db() as session:
        reports, details = await _collect_report_exports(
            session, output_dir, public_site_data_dir, incremental=True,
        )
    write_pretty_json(output_dir / "reports" / "index.json", reports)
    write_compact_json(public_site_data_dir / "reports" / "index.json", reports)
    for report_id, detail in details.items():
        write_pretty_json(output_dir / "reports" / f"{report_id}.json", detail)
        write_compact_json(public_site_data_dir / "reports" / f"{report_id}.json", detail)
    expected = {"index.json", *(f"{report['id']}.json" for report in reports)}
    remove_stale_json_files(output_dir / "reports", expected)
    remove_stale_json_files(public_site_data_dir / "reports", expected)
    print(f"Reports export: {len(reports)} indexed, {len(details)} changed details", flush=True)


def _write_publish_hash_manifest(output_dir: Path, context: dict) -> None:
    hashes = context.get("publish_hashes")
    if not isinstance(hashes, dict):
        return
    from src.generation.public_series_store import PROJECTION_VERSION

    write_pretty_json(
        output_dir / PUBLISH_HASH_MANIFEST,
        {
            "projection_version": PROJECTION_VERSION,
            "countries": dict(sorted((str(code), str(value)) for code, value in hashes.items())),
        },
    )


def _empty_layer_summary() -> dict:
    return _data_layer_summary({})


def _unchanged_published_country_result(
    country: dict,
    *,
    summary: dict | None,
    publish_hash: str | None,
    country_name_by_code: dict[str, str],
    country_name_zh_by_code: dict[str, str],
) -> dict:
    return _country_exports._unchanged_published_country_result(
        country, summary=summary,
        publish_hash=publish_hash, country_name_by_code=country_name_by_code,
        country_name_zh_by_code=country_name_zh_by_code, empty_layer_summary=_empty_layer_summary,
    )


async def _fetch_publish_states(session) -> dict[str, dict] | None:
    from sqlalchemy import select

    from src.domain.public_series import CountryPublishState
    from src.generation.public_series_store import PROJECTION_VERSION

    rows = (
        await session.execute(
            select(
                CountryPublishState.country_code,
                CountryPublishState.content_hash,
                CountryPublishState.point_count,
                CountryPublishState.series_count,
            ).where(CountryPublishState.projection_version == PROJECTION_VERSION)
        )
    ).all()
    if not rows:
        return None
    return {
        country_code: {
            "content_hash": content_hash,
            "point_count": int(point_count or 0),
            "series_count": int(series_count or 0),
        }
        for country_code, content_hash, point_count, series_count in rows
    }


async def _fetch_published_rows_by_country(session, country_codes: list[str]) -> dict[str, list[dict]]:
    if not country_codes:
        return {}
    from sqlalchemy import select

    from src.domain.public_series import PublicDiseaseSeries

    rows = (
        await session.execute(
            select(PublicDiseaseSeries).where(
                PublicDiseaseSeries.country_code.in_(tuple(country_codes))
            )
        )
    ).scalars().all()
    grouped: dict[str, list[dict]] = defaultdict(list)
    for row in rows:
        grouped[row.country_code].append(
            {
                "country_code": row.country_code,
                "disease_id": row.disease_id,
                "period_starts": list(row.period_starts or []),
                "official_annual_cases": row.official_annual_cases,
                "cases": list(row.cases or []),
                "deaths": list(row.deaths or []),
                "incidence": list(row.incidence or []),
                "granularity": row.granularity,
                "data_layer": row.data_layer,
                "source_series_code": row.source_series_code,
                "point_count": row.point_count,
                "total_cases": row.total_cases,
                "total_deaths": row.total_deaths,
                "content_hash": row.content_hash,
            }
        )
    return grouped


async def _published_country_codes_by_disease(session) -> dict[str, set[str]]:
    from sqlalchemy import select

    from src.domain.public_series import PublicDiseaseSeries

    rows = (
        await session.execute(
            select(PublicDiseaseSeries.disease_id, PublicDiseaseSeries.country_code).distinct()
        )
    ).all()
    grouped: dict[str, set[str]] = defaultdict(set)
    for disease_id, country_code in rows:
        grouped[str(disease_id)].add(str(country_code))
    return grouped


def _published_country_result(
    country: dict,
    rows: list[dict],
    *,
    publish_hash: str,
    country_name_by_code: dict[str, str],
    country_name_zh_by_code: dict[str, str],
    diseases_by_id: dict,
    country_briefs: dict,
) -> dict:
    return _country_exports._published_country_result(
        country, rows,
        publish_hash=publish_hash, country_name_by_code=country_name_by_code,
        country_name_zh_by_code=country_name_zh_by_code, diseases_by_id=diseases_by_id,
        country_briefs=country_briefs, frequency_meta_from_granularities=frequency_meta_from_granularities,
        build_country_source_info=build_country_source_info, build_country_data_from_published_series=build_country_data_from_published_series,
        retain_observed_iceland_sources=_retain_observed_iceland_sources, apply_country_brief_fields=apply_country_brief_fields,
    )


async def _build_published_country_results(
    session,
    *,
    countries: list[dict],
    countries_to_refresh: list[dict],
    incremental: bool,
    publish_states: dict[str, dict],
    output_dir: Path,
    country_name_by_code: dict[str, str],
    country_name_zh_by_code: dict[str, str],
    diseases_by_id: dict,
    catalogue_ids: set[str],
    country_briefs: dict,
    population_enabled: bool,
    registry_tables_exist: bool | None,
    recorded_at_as_of,
) -> tuple[list[dict], set[str] | None]:
    return await _country_exports._build_published_country_results(
        session, countries=countries,
        countries_to_refresh=countries_to_refresh, incremental=incremental,
        publish_states=publish_states, output_dir=output_dir,
        country_name_by_code=country_name_by_code, country_name_zh_by_code=country_name_zh_by_code,
        diseases_by_id=diseases_by_id, catalogue_ids=catalogue_ids,
        country_briefs=country_briefs, population_enabled=population_enabled,
        registry_tables_exist=registry_tables_exist, recorded_at_as_of=recorded_at_as_of,
        local_publish_hashes=_local_publish_hashes, fetch_published_rows_by_country=_fetch_published_rows_by_country,
        published_country_result=_published_country_result, collect_country_export=_collect_country_export,
    )


async def _collect_country_export(
    country: dict,
    *,
    country_name_by_code: dict[str, str],
    country_name_zh_by_code: dict[str, str],
    diseases_by_id: dict[str, dict],
    catalogue_ids: set[str],
    country_briefs: dict[str, dict[str, dict]],
    population_enabled: bool,
    registry_tables_exist: bool | None = None,
    recorded_at_as_of=None,
    session=None,
    disease_ids: set[str] | None = None,
    baseline: dict | None = None,
    retain_projection_inputs: bool = False,
) -> dict:
    """Fetch and project one country using an isolated database session."""

    code = country["code"]
    country_name_en = country_name_by_code.get(code) or country["name"]
    if session is None:
        async with get_db() as country_session:
            return await _collect_country_export(
                country,
                country_name_by_code=country_name_by_code,
                country_name_zh_by_code=country_name_zh_by_code,
                diseases_by_id=diseases_by_id,
                catalogue_ids=catalogue_ids,
                country_briefs=country_briefs,
                population_enabled=population_enabled,
                registry_tables_exist=registry_tables_exist,
                recorded_at_as_of=recorded_at_as_of,
                session=country_session,
                disease_ids=disease_ids, baseline=baseline,
                retain_projection_inputs=retain_projection_inputs,
            )

    projection_started = time.perf_counter()
    frequency_meta = await fetch_country_frequency_meta(
        session, code, registry_tables_exist=registry_tables_exist
    )
    country_source_info = build_country_source_info(
        code,
        frequency_meta,
        database_config=country,
    )
    if disease_ids is not None and (
        baseline is None or baseline.get("source_info") != country_source_info
    ):
        # Changed source/display configuration invalidates all country disease
        # inputs even when the observation marker itself was precise.
        disease_ids, baseline = None, None
    read_started = time.perf_counter()
    records, source_records = await fetch_disease_export_layers(
        session,
        code,
        population_enabled,
        recorded_at_as_of=recorded_at_as_of,
        registry_tables_exist=registry_tables_exist,
        **({"disease_ids": disease_ids} if disease_ids is not None else {}),
    )

    aggregate_started = time.perf_counter()
    validate_record_catalogue_coverage(
        [*records, *source_records],
        catalogue_ids,
        set(diseases_by_id),
    )
    country_data = build_country_data(
        code,
        country_name_en,
        records,
        diseases_by_id,
        frequency_meta,
        source_records,
    )
    if disease_ids is not None and baseline is not None:
        country_data = _merge_country_diseases(baseline, country_data, disease_ids, records)
    elif retain_projection_inputs:
        _attach_country_projection_inputs(country_data, records)
    if recorded_at_as_of is not None:
        country_data["recorded_at_as_of"] = recorded_at_as_of.isoformat()
        country_data["recorded_history_complete"] = bool(source_records) and all(
            record.get("recorded_history_complete") is True
            for record in source_records
        )
        for entry in (country_data.get("disease_series") or {}).values():
            entry["recorded_at_as_of"] = country_data["recorded_at_as_of"]
            entry["recorded_history_complete"] = country_data[
                "recorded_history_complete"
            ]
    country_metadata = (
        country.get("metadata") if isinstance(country.get("metadata"), dict) else {}
    )
    country_data["country_name_zh"] = country_name_zh_by_code.get(code)
    country_data["location_type"] = country_metadata.get(
        "location_type"
    ) or ("subdivision" if "-" in code else "country")
    country_data["parent_code"] = subdivision_parent_code(country)
    if code.upper() == "IS":
        country_source_info = _retain_observed_iceland_sources(
            country_source_info,
            country_data,
        )
    country_data["source_info"] = country_source_info
    country_data = apply_country_brief_fields(
        country_data, country_briefs.get(code.upper())
    )
    finished = time.perf_counter()
    print(
        f"SITE_EXPORT_PROJECTION country={code} "
        f"scope={'full' if disease_ids is None else len(disease_ids)} "
        f"metadata_seconds={read_started - projection_started:.3f} "
        f"read_and_select_seconds={aggregate_started - read_started:.3f} "
        f"aggregate_seconds={finished - aggregate_started:.3f} "
        f"records={len(records)} source_records={len(source_records)}",
        flush=True,
    )
    return {
        "code": code,
        "country_name": country_name_en,
        "country_name_zh": country_name_zh_by_code.get(code),
        "records": records,
        "source_records": source_records,
        "country_data": country_data,
        "source_info": country_source_info,
        "projected_disease_ids": sorted(disease_ids) if disease_ids is not None else None,
    }


def _read_json_file(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        return default


def _static_surveillance_coverage(output_dir: Path, public_dir: Path, diseases: list[dict]) -> tuple[dict[str, set[str]], dict]:
    """Read frozen local coverage, never a newer database publication table."""
    from .site_data_dependencies import file_identity
    identities = {item["disease_id"]: file_identity(public_dir / "diseases" / f"{item['disease_id'].lower()}.json") for item in diseases}
    if any(identity is None for identity in identities.values()):
        raise RuntimeError("Content-only export requires a complete frozen browser surveillance baseline")
    cached = _read_json_file(output_dir / "static-surveillance-coverage.json", {})
    if isinstance(cached, dict) and cached.get("schema_version") == 1 and cached.get("files") == identities and isinstance(cached.get("coverage"), dict):
        return {did: set(codes) for did, codes in cached["coverage"].items()}, cached
    coverage = {}
    for item in diseases:
        did = item["disease_id"]
        data = _read_json_file(public_dir / "diseases" / f"{did.lower()}.json", None)
        if not isinstance(data, dict) or not isinstance(data.get("series"), list):
            raise RuntimeError(f"Content-only export has an invalid frozen disease baseline: {did}")
        coverage[did] = sorted({str(series["cc"]) for series in data["series"] if isinstance(series, dict) and series.get("cc")})
    return {did: set(codes) for did, codes in coverage.items()}, {"schema_version": 1, "files": identities, "coverage": coverage}


def _merge_incremental_disease_snapshot(
    existing: dict,
    *,
    disease_id: str,
    updated_country_data: dict[str, dict],
    jurisdiction_codes: list[str] | None = None,
) -> dict:
    """Replace changed country slices while retaining the existing snapshot."""

    merged = dict(existing)
    allowed_codes = set(jurisdiction_codes) if jurisdiction_codes is not None else None
    country_series = {
        str(code): dict(series)
        for code, series in (existing.get("country_series") or {}).items()
        if isinstance(series, dict) and (allowed_codes is None or str(code) in allowed_codes)
    }
    for country_code, country_data in updated_country_data.items():
        if allowed_codes is not None and country_code not in allowed_codes:
            country_series.pop(country_code, None)
            continue
        series = (country_data.get("disease_series") or {}).get(disease_id)
        if series:
            country_series[country_code] = series
        else:
            country_series.pop(country_code, None)

    for obsolete_key in ("global_monthly", "total_cases", "total_deaths", "aggregation_scope"):
        merged.pop(obsolete_key, None)
    merged.update(
        {
            "country_series": country_series,
            "subdivision_country_codes": sorted(
                code for code in country_series if "-" in code
            ),
            "data_layer_summary": _country_series_data_layer_summary(country_series),
        }
    )
    return merged


async def ensure_site_export_database_ready() -> None:
    """Validate migrated site-export schema without importing or seeding data."""
    country_count = await _ensure_site_export_database_ready()
    print(f"  ✓ database schema ready ({country_count} countries)")


async def collect_site_export_context(
    output_dir: Path,
    allow_empty_export: bool = False,
    incremental_country_codes: list[str] | tuple[str, ...] | None = None,
    *,
    public_site_data_dir: Path = DEFAULT_PUBLIC_SITE_DATA_OUTPUT,
    recorded_at_as_of=None,
    incremental_site: bool = False,
    country_scopes_exact: bool = False,
    surveillance_only: bool = False,
    static_content_only: bool = False,
    reuse_published_research: bool = False,
    publication_changes: list[dict] | None = None,
    country_workers: int = 1,
) -> dict:
    """Read and project all database-backed data without writing artifacts."""
    # Validate before readiness helpers can auto-create missing tables. A site
    # export must never hide an unapplied control-plane migration.
    if static_content_only and (surveillance_only or incremental_country_codes or recorded_at_as_of is not None):
        raise ValueError("Content-only export cannot refresh or re-date surveillance facts")
    if reuse_published_research and not static_content_only:
        raise ValueError("Published research reuse requires a content-only export")
    if not isinstance(country_workers, int) or not 1 <= country_workers <= 8:
        raise ValueError("Surveillance country workers must be between 1 and 8")
    frozen_meta = _read_json_file(output_dir / "meta.json", None) if static_content_only else None
    if static_content_only and (not isinstance(frozen_meta, dict) or not isinstance(frozen_meta.get("countries"), list)):
        raise RuntimeError("Content-only export requires an existing frozen surveillance snapshot")
    if not static_content_only:
        async with get_db() as session:
            missing_publication_tables = [
                name for name in ("country_publish_state", "public_disease_series")
                if not await has_table(session, name)
            ]
            if missing_publication_tables:
                raise RuntimeError(
                    "Site export requires the migrated publication schema; missing "
                    + ", ".join(missing_publication_tables)
                    + ". Apply database migrations before exporting."
                )
        await ensure_site_export_database_ready()
    incremental_codes = {
        str(code).strip().upper() for code in incremental_country_codes or ()
        if str(code).strip()
    }
    incremental = bool(incremental_codes) or incremental_site or static_content_only
    if incremental and recorded_at_as_of is not None:
        raise ValueError(
            "Historical site exports must be complete builds, not incremental merges."
        )
    if incremental and not (output_dir / "meta.json").is_file():
        raise RuntimeError(
            "Incremental site export requires an existing snapshot; run one full export first."
        )
    generated_at = ""

    # Load the stable catalogue and the independently versioned ontology.
    csv_path = ROOT / "configs" / "standard_diseases.csv"
    catalogue_diseases = load_standard_diseases(csv_path)
    catalogue_ids = {disease["disease_id"] for disease in catalogue_diseases}
    ontology = load_disease_ontology()
    ontology_document = ontology.to_dict()
    diseases = [
        disease
        for disease in catalogue_diseases
        if should_generate_public_disease_page(disease)
    ]
    enrich_diseases_with_ontology(diseases, ontology)
    diseases_by_id = {d["disease_id"]: d for d in diseases}
    disease_knowledge_briefs: dict[str, dict[str, dict]] = {}
    country_briefs: dict[str, dict[str, dict]] = {}
    countries_simple: list[dict] = []
    country_exports: list[dict] = []
    disease_exports: list[dict] = []
    reports: list[dict] = []
    report_details: dict[int, dict] = {}
    literature_export: dict = {}
    map_population_rows: list[dict] = []

    async with get_db() as session:
        population_enabled = False if static_content_only else await has_population_table(session)
        if population_enabled:
            map_population_rows = await fetch_map_populations(session)
        if population_enabled:
            print(
                "  Population table detected: incidence will use jurisdiction-specific annual population"
            )
        else:
            print(
                "  Population table not found: incidence falls back to database values"
            )

        disease_knowledge_briefs = (
            {} if surveillance_only else await fetch_disease_knowledge_briefs(session)
        )
        country_briefs = {} if static_content_only else await fetch_country_briefs(session)
        if disease_knowledge_briefs:
            print(
                f"  Knowledge briefs detected: {len(disease_knowledge_briefs)} diseases"
            )
        else:
            print("  Knowledge briefs not found: disease profiles will remain blocked")
        if country_briefs:
            print(f"  Country briefs detected: {len(country_briefs)} countries")
        else:
            print(
                "  Country briefs not found: using generated country context fallback"
            )

        # ── Countries ──
        countries = [{**country, "language": country.get("language") or "en"} for country in frozen_meta["countries"]] if static_content_only else await fetch_countries(session)
        registry_tables_exist = False if static_content_only else await has_table(
            session, "disease_surveillance_series"
        ) and await has_table(session, "disease_series_observations")
        countries_simple = []
        for country in countries:
            name_en, name_zh = resolve_country_display_names(country["code"], country)
            countries_simple.append(
                {
                    "code": country["code"],
                    "name": name_en,
                    "name_en": name_en,
                    "name_zh": name_zh,
                    "language": country["language"],
                    "location_type": (
                        (country.get("metadata") or {}).get("location_type")
                        if isinstance(country.get("metadata"), dict)
                        else None
                    ) or ("subdivision" if "-" in country["code"] else "country"),
                    "parent_code": subdivision_parent_code(country),
                }
            )

        all_records_by_country: dict[str, list] = {}
        all_source_records_by_country: dict[str, list] = {}
        country_sources_by_code: dict[str, dict] = {}
        country_name_by_code = {c["code"]: c["name"] for c in countries_simple}
        country_name_zh_by_code = {c["code"]: c["name_zh"] for c in countries_simple}
        country_download_entries: list[dict] = []
        disease_download_entries: list[dict] = []
        available_country_codes = {country["code"] for country in countries}
        # A parent scope includes only subdivisions present in this database.
        # A migrated database need not have seeded every registered subdivision.
        missing_incremental_codes = incremental_codes - available_country_codes
        registered_codes = set(get_standard_country_codes())
        missing_incremental_codes = {
            code for code in missing_incremental_codes
            if not (
                not country_scopes_exact
                and
                "-" in code and code.split("-", 1)[0] in incremental_codes
                and code in registered_codes
            )
        }
        if not country_scopes_exact:
            incremental_codes = set(expand_country_scopes(
                incremental_codes, available_codes=available_country_codes
            ))
        incremental_codes &= available_country_codes
        countries_to_refresh = (
            [country for country in countries if country["code"] in incremental_codes]
            if incremental
            else countries
        )
        disease_scopes: dict[str, set[str]] = {}
        country_baselines: dict[str, dict] = {}
        if surveillance_only and incremental and publication_changes:
            from .surveillance_data_export import _generation_version, country_projection_versions
            generation = _read_json_file(output_dir / "completed-generation.json", {})
            prior_versions = country_projection_versions(generation)
            writer_version = _generation_version()
            for country in countries_to_refresh:
                code = country["code"]
                # A previous writer's private inputs cannot attest a partial
                # disease merge under today's rules. Refresh this country only.
                if prior_versions.get(code) != writer_version:
                    continue
                baseline = _read_json_file(output_dir / "countries" / f"{code.lower()}.json", {})
                scope = _precise_disease_scope(code, publication_changes, baseline, set(diseases_by_id))
                if scope is not None:
                    disease_scopes[code] = scope
                    country_baselines[code] = baseline
                    print(f"  Country projection scope: {code} {len(scope)} precise diseases", flush=True)

        def projection_options(code: str) -> dict:
            if not surveillance_only:
                return {}
            return {
                "retain_projection_inputs": True,
                **({"disease_ids": disease_scopes[code], "baseline": country_baselines[code]} if code in disease_scopes else {}),
            }
        if missing_incremental_codes:
            raise RuntimeError(
                "Incremental site export requested unknown country scope(s): "
                + ", ".join(sorted(missing_incremental_codes))
            )

        publish_states = None
        publish_coverage = None
        static_coverage_receipt = None
        if static_content_only:
            publish_coverage, static_coverage_receipt = _static_surveillance_coverage(output_dir, public_site_data_dir, diseases)
        curve_refresh_codes: set[str] | None = None
        # A literature-only release has no surveillance curves to refresh.
        # Reuse published coverage instead of scanning every disease artifact.
        # public-series-v1 is a curve cache, not a lossless export: it omits
        # source observations, quality and provenance. Never reconstruct a data
        # download from that cache, regardless of how the export was invoked.
        literature_only = incremental and not incremental_codes
        if recorded_at_as_of is None and literature_only and not static_content_only:
            publish_states = await _fetch_publish_states(session)
            if publish_states is not None:
                publish_states = {
                    code: state for code, state in publish_states.items()
                    if code in available_country_codes
                } or None
        use_publish_read = publish_states is not None
        if use_publish_read:
            assert publish_states is not None
            publish_coverage = await _published_country_codes_by_disease(session)
            country_results, curve_refresh_codes = await _build_published_country_results(
                session,
                countries=countries,
                countries_to_refresh=countries_to_refresh,
                incremental=incremental,
                publish_states=publish_states,
                output_dir=output_dir,
                country_name_by_code=country_name_by_code,
                country_name_zh_by_code=country_name_zh_by_code,
                diseases_by_id=diseases_by_id,
                catalogue_ids=catalogue_ids,
                country_briefs=country_briefs,
                population_enabled=population_enabled,
                registry_tables_exist=registry_tables_exist,
                recorded_at_as_of=recorded_at_as_of,
            )
        else:
            # Country reads are independent.  Use bounded concurrency so a release
            # does not serialize hundreds of database round trips while still
            # leaving connections available for the worker itself.
            configured_pool_size = max(1, int(get_config().database.pool_size or 1))
            country_worker_count = max(
                1, min(8, configured_pool_size - 1, len(countries_to_refresh))
            )
            if countries_to_refresh:
                print(
                    f"  Fetching records for {len(countries_to_refresh)} "
                    f"{'changed ' if incremental else ''}countries "
                    f"with {country_worker_count} concurrent workers…"
                )
            semaphore = asyncio.Semaphore(country_worker_count)

            async def collect_with_limit(country: dict) -> dict:
                async with semaphore:
                    result = await _collect_country_export(
                        country,
                        country_name_by_code=country_name_by_code,
                        country_name_zh_by_code=country_name_zh_by_code,
                        diseases_by_id=diseases_by_id,
                        catalogue_ids=catalogue_ids,
                        country_briefs=country_briefs,
                        population_enabled=population_enabled,
                        registry_tables_exist=registry_tables_exist,
                        recorded_at_as_of=recorded_at_as_of,
                        **projection_options(country["code"]),
                    )
                    return _release_projected_country_rows(result) if surveillance_only else result

            if surveillance_only and min(country_workers, len(countries_to_refresh)) > 1:
                from .country_projection_workers import project_countries
                requests = [{"country": country, "options": {
                    "country_name_by_code": country_name_by_code,
                    "country_name_zh_by_code": country_name_zh_by_code,
                    "diseases_by_id": diseases_by_id, "catalogue_ids": catalogue_ids,
                    "country_briefs": country_briefs, "population_enabled": population_enabled,
                    "registry_tables_exist": registry_tables_exist,
                    "recorded_at_as_of": recorded_at_as_of,
                    **projection_options(country["code"]),
                }} for country in countries_to_refresh]
                count = min(country_workers, len(requests))
                print(f"  Country projection processes: {count} (shared read-only snapshot)", flush=True)
                country_results = await project_countries(requests, workers=count,
                    on_result=lambda result, done: print(f"SITE_EXPORT_COUNTRIES {done}/{len(requests)} country={result['code']}", flush=True))
            elif configured_pool_size <= 1:
                # The outer metadata session owns the only connection in this
                # configuration, so reuse it instead of waiting for another one.
                country_results = []
                for country in countries_to_refresh:
                    result = await _collect_country_export(
                        country,
                        country_name_by_code=country_name_by_code,
                        country_name_zh_by_code=country_name_zh_by_code,
                        diseases_by_id=diseases_by_id,
                        catalogue_ids=catalogue_ids,
                        country_briefs=country_briefs,
                        population_enabled=population_enabled,
                        registry_tables_exist=registry_tables_exist,
                        recorded_at_as_of=recorded_at_as_of,
                        session=session,
                        **projection_options(country["code"]),
                    )
                    if surveillance_only:
                        _release_projected_country_rows(result)
                    country_results.append(result)
                    print(
                        f"SITE_EXPORT_COUNTRIES {len(country_results)}/{len(countries_to_refresh)} "
                        f"country={result['code']}",
                        flush=True,
                    )
            else:
                country_tasks = [
                    asyncio.create_task(collect_with_limit(country))
                    for country in countries_to_refresh
                ]
                country_results = []
                try:
                    for completed in asyncio.as_completed(country_tasks):
                        result = await completed
                        country_results.append(result)
                        print(
                            f"SITE_EXPORT_COUNTRIES {len(country_results)}/{len(country_tasks)} "
                            f"country={result['code']}",
                            flush=True,
                        )
                except BaseException:
                    for country_task in country_tasks:
                        country_task.cancel()
                    await asyncio.gather(*country_tasks, return_exceptions=True)
                    raise
        fresh_results_by_code = {result["code"]: result for result in country_results}
        partial_country_codes = sorted(code for code, result in fresh_results_by_code.items() if result.get("projected_disease_ids") is not None)
        existing_country_summaries: dict[str, dict] = {}
        if (output_dir / "meta.json").is_file():
            existing_meta = _read_json_file(output_dir / "meta.json", {})
            if isinstance(existing_meta, dict):
                existing_country_summaries = {
                    str(item.get("code")): item
                    for item in (existing_meta.get("countries") or [])
                    if isinstance(item, dict) and item.get("code")
                }
        retired_country_codes = set(existing_country_summaries) - available_country_codes
        for country in countries:
            code = country["code"]
            result = fresh_results_by_code.get(code)
            reusable_summary = existing_country_summaries.get(code)
            cached_projection_exists = (
                (public_site_data_dir / "countries" / f"{code.lower()}.json").is_file()
                and (public_site_data_dir / "countries" / f"{code.lower()}-source-series.json").is_file()
            )
            if result is None and (
                curve_refresh_codes is not None
                or (
                    incremental and reusable_summary is not None
                    and cached_projection_exists
                    and (output_dir / "countries" / f"{code.lower()}.json").is_file()
                )
            ):
                result = _unchanged_published_country_result(
                    country,
                    summary=existing_country_summaries.get(code),
                    publish_hash=(publish_states or {}).get(code, {}).get("content_hash"),
                    country_name_by_code=country_name_by_code,
                    country_name_zh_by_code=country_name_zh_by_code,
                )
            elif result is None:
                country_data = _read_json_file(
                    output_dir / "countries" / f"{code.lower()}.json",
                    None,
                )
                if not isinstance(country_data, dict):
                    raise RuntimeError(
                        "Incremental site export is missing the existing country "
                        f"snapshot for {code}."
                    )
                country_source_info = country_data.get("source_info") or {}
                result = {
                    "code": code,
                    "country_name": country_data.get("country_name")
                    or country_name_by_code.get(code)
                    or country["name"],
                    "country_name_zh": country_data.get("country_name_zh")
                    or country_name_zh_by_code.get(code),
                    "records": [],
                    "source_records": [],
                    "country_data": country_data,
                    "source_info": country_source_info,
                    "unchanged_curve": bool(incremental and cached_projection_exists),
                    "record_count": sum(
                        len(series.get("dates") or [])
                        for series in (country_data.get("disease_series") or {}).values()
                    ),
                }
            code = result["code"]
            records = result["records"]
            source_records = result["source_records"]
            country_data = result["country_data"]
            country_source_info = result["source_info"]
            all_records_by_country[code] = records
            all_source_records_by_country[code] = source_records
            country_sources_by_code[code] = country_source_info
            layer_summary = country_data["data_layer_summary"]
            shown_records = result.get("record_count", len(records))
            print(
                f"    {code}: records={shown_records}, source_records={result.get('source_record_count', len(source_records))}, "
                f"registry={layer_summary.get('series_registry_disease_count', 0)}, "
                f"mixed_gap_fill={layer_summary.get('mixed_disease_count', 0)}, "
                f"legacy_fallback={layer_summary.get('legacy_fallback_disease_count', 0)}, "
                f"risk_labelled={layer_summary.get('loss_risk_disease_count', 0)}"
            )
            if layer_summary.get("non_additive_series_disease_ids"):
                print(
                    "      Non-additive series kept separate: "
                    + ", ".join(layer_summary["non_additive_series_disease_ids"])
                )

            # Augment countries_simple with the computed data stats.
            record_count = int(result.get("record_count") or 0)
            for country_summary in countries_simple:
                if country_summary["code"] != code:
                    continue
                if result.get("unchanged_curve"):
                    record_count = int(result.get("record_count") or 0)
                else:
                    record_count = sum(
                        len(series.get("dates") or [])
                        for series in (country_data.get("disease_series") or {}).values()
                    )
                country_summary["total_cases"] = country_data["total_cases"]
                country_summary["total_deaths"] = country_data["total_deaths"]
                country_summary["disease_count"] = country_data["disease_count"]
                country_summary["date_range"] = country_data["date_range"]
                country_summary["record_count"] = record_count
                country_summary["data_available"] = bool(
                    record_count
                    and country_data["disease_count"]
                    and (
                        country_data["date_range"].get("start")
                        or country_data["date_range"].get("end")
                    )
                )
                country_summary["source_info"] = country_source_info
                country_summary["data_layer_summary"] = country_data[
                    "data_layer_summary"
                ]
                break

            country_exports.append(
                {
                    "code": code,
                    "country_name": result["country_name"],
                    "country_name_zh": result["country_name_zh"],
                    "country_data": country_data,
                    "source_info": country_source_info,
                    "unchanged_curve": bool(result.get("unchanged_curve")),
                    "record_count": record_count,
                }
            )

        if not surveillance_only:
            reports, report_details = await _collect_report_exports(
                session,
                output_dir,
                public_site_data_dir,
                incremental=incremental,
            )
        if surveillance_only:
            total_record_count = sum(int(result.get("input_record_count") or 0) for result in fresh_results_by_code.values())
        elif use_publish_read and publish_states is not None:
            total_record_count = sum(
                int(state["point_count"]) for state in publish_states.values()
            ) + sum(len(records) for records in all_records_by_country.values())
        else:
            total_record_count = sum(
                len(records) for records in all_records_by_country.values()
            ) + sum(
                len(records) for records in all_source_records_by_country.values()
            )
        if total_record_count == 0 and not allow_empty_export and not incremental:
            message = (
                "Refusing to overwrite site data with an empty export because no disease "
                f"records were found in the database across {len(countries)} countries."
            )
            if existing_site_export_has_content(output_dir):
                message += f" Existing files in {output_dir} were left untouched."
            message += " Import data first, or pass --allow-empty-export if this is intentional."
            raise RuntimeError(message)

        generated_at = resolve_snapshot_version(countries_simple, reports)
        records_by_disease_by_country = _group_records_by_disease(
            all_records_by_country
        )
        source_records_by_disease_by_country = _group_records_by_disease(
            all_source_records_by_country
        )
        affected_disease_ids: set[str] = set()
        dependency_receipt = _load_dependency_receipt(output_dir, allow_previous_version=surveillance_only)
        country_dependency_inputs: dict[str, dict] = {}
        country_disease_changes: dict[str, list[str]] = {}
        affected_country_codes = set(incremental_codes if incremental else curve_refresh_codes or ())
        affected_country_codes.update(retired_country_codes)
        # Full builds establish the dependency baseline for every country.
        for code, fresh in fresh_results_by_code.items():
            country_dependency_inputs[code] = _country_dependency_inputs(
                fresh["country_data"], name=country_name_by_code[code],
                name_zh=country_name_zh_by_code.get(code), source_info=fresh["source_info"],
            )
        if affected_country_codes:
            for code in affected_country_codes:
                fresh = fresh_results_by_code.get(code) or {}
                changed = (
                    _changed_dependency_diseases(
                        code, country_dependency_inputs[code], dependency_receipt,
                        output_dir, public_site_data_dir,
                    ) if code in country_dependency_inputs else None
                )
                if changed is not None:
                    affected_disease_ids.update(changed)
                    country_disease_changes[code] = sorted(changed)
                    continue
                # Old or incomplete receipts conservatively retain the original
                # whole-country invalidation, including removed disease series.
                changed = set((fresh.get("country_data") or {}).get("disease_series") or {})
                previous = _read_json_file(
                    output_dir / "countries" / f"{code.lower()}.json",
                    None,
                )
                if isinstance(previous, dict):
                    changed.update(previous.get("disease_series") or {})
                affected_disease_ids.update(changed)
                country_disease_changes[code] = sorted(changed)
            print(
                f"  Projection dependencies: {len(affected_country_codes)} selected countries, "
                f"{len(affected_disease_ids)} changed diseases", flush=True,
            )
        if (incremental or retired_country_codes) and publish_coverage is None and not static_content_only:
            publish_coverage = await _published_country_codes_by_disease(session) or None
        if publish_coverage is not None:
            for did, country_codes in publish_coverage.items():
                if country_codes & retired_country_codes:
                    affected_disease_ids.add(did)
                country_codes.intersection_update(available_country_codes)
        if incremental and publish_coverage is not None:
            for country_codes in publish_coverage.values():
                country_codes.difference_update(incremental_codes)
            for code, result in fresh_results_by_code.items():
                for did in result["country_data"].get("disease_series") or {}:
                    publish_coverage.setdefault(did, set()).add(code)
        changed_disease_ids: set[str] = set(affected_disease_ids)
        refreshed_country_data = {
            code: result["country_data"]
            for code, result in fresh_results_by_code.items()
            if not result.get("unchanged_curve")
        }
        # Explicit removals invalidate affected disease/download slices even
        # when no active country was marked dirty. Never recollect a retired scope.
        refreshed_country_data.update({
            code: {"disease_series": {}} for code in retired_country_codes
        })
        jurisdiction_codes = [str(country.get("code") or "") for country in countries]

        for country_export in country_exports:
            code = country_export["code"]
            country_name = country_export["country_name"]
            country_name_zh = country_export.get(
                "country_name_zh"
            ) or country_name_zh_by_code.get(code)
            country_data = country_export["country_data"]
            country_source_info = country_export["source_info"]
            if country_export.get("unchanged_curve"):
                country_site_data = {}
                country_record_count = int(country_export.get("record_count") or 0)
            else:
                country_data["generated_at"] = generated_at
                country_site_data = build_country_site_data(country_data)
                country_record_count = sum(
                    len(series.get("dates") or [])
                    for series in (country_data.get("disease_series") or {}).values()
                )
            country_export["site_data"] = country_site_data
            country_download_entries.append(
                {
                    "kind": "country",
                    "id": code.lower(),
                    "code": code,
                    "name": country_name,
                    "name_en": country_name,
                    "name_zh": country_name_zh,
                    "generated_at": generated_at,
                    "record_count": country_record_count,
                    "date_range": country_data.get("date_range"),
                    "site_json_path": f"/site-data/countries/{code.lower()}.json",
                }
            )

        # ── Per-disease files ──
        for disease in diseases:
            did = disease["disease_id"]
            reusable_disease = (
                (incremental or curve_refresh_codes is not None)
                and did not in affected_disease_ids
                and (output_dir / "diseases" / f"{did.lower()}.json").is_file()
                and (public_site_data_dir / "diseases" / f"{did.lower()}.json").is_file()
            )
            if reusable_disease:
                if publish_coverage is None:
                    # The migrated publication table can be empty before its
                    # first successful release. Existing snapshots retain
                    # coverage without recomputing browser projections.
                    previous = _read_json_file(output_dir / "diseases" / f"{did.lower()}.json", {})
                    cached_country_series = {code: {} for code in previous.get("country_series") or {}}
                else:
                    cached_country_series = {code: {} for code in publish_coverage.get(did, ())}
                disease_exports.append(
                    {
                        "disease_id": did,
                        "disease_data": {"disease_id": did, "country_series": cached_country_series},
                        "site_data": {},
                        "unchanged_curve": True,
                    }
                )
                disease_download_entries.append(
                    {
                        "kind": "disease",
                        "id": did.lower(),
                        "disease_id": did,
                        "slug": disease.get("slug"),
                        "name_en": disease.get("name_en"),
                        "name_zh": disease.get("name_zh"),
                        "generated_at": generated_at,
                        "record_count": 0,
                        "country_count": len(publish_coverage.get(did, ())) if publish_coverage else 0,
                        "site_json_path": f"/site-data/diseases/{did.lower()}.json",
                    }
                )
                continue
            if incremental or curve_refresh_codes is not None:
                existing_disease_data = _read_json_file(
                    output_dir / "diseases" / f"{did.lower()}.json",
                    None,
                )
                if not isinstance(existing_disease_data, dict):
                    raise RuntimeError(
                        "Incremental site export is missing the existing disease "
                        f"snapshot for {did}."
                    )
                affected = any(
                    code in (existing_disease_data.get("country_series") or {})
                    or did in (country_data.get("disease_series") or {})
                    for code, country_data in refreshed_country_data.items()
                )
                if affected:
                    disease_data = _merge_incremental_disease_snapshot(
                        existing_disease_data,
                        disease_id=did,
                        updated_country_data=refreshed_country_data,
                        jurisdiction_codes=jurisdiction_codes,
                    )
                    changed_disease_ids.add(did)
                else:
                    disease_data = existing_disease_data
            elif use_publish_read or surveillance_only:
                country_series = {}
                for item in country_exports:
                    entry = (item["country_data"].get("disease_series") or {}).get(did)
                    if entry and (entry.get("dates") or entry.get("source_series")):
                        country_series[item["code"]] = entry
                disease_data = build_disease_data_from_country_series(
                    did,
                    disease,
                    country_series,
                    jurisdiction_codes=jurisdiction_codes,
                )
            else:
                disease_records_by_country = _records_for_disease(
                    records_by_disease_by_country,
                    did,
                )
                disease_source_records_by_country = _records_for_disease(
                    source_records_by_disease_by_country,
                    did,
                )
                disease_data = build_disease_data(
                    did,
                    disease,
                    disease_records_by_country,
                    disease_source_records_by_country,
                    jurisdiction_codes=jurisdiction_codes,
                )
                if recorded_at_as_of is not None:
                    disease_data["recorded_at_as_of"] = recorded_at_as_of.isoformat()
                    disease_data["recorded_history_complete"] = (
                        all(
                            item["country_data"].get(
                                "recorded_history_complete"
                            )
                            is True
                            for item in country_exports
                        )
                    )
            if incremental:
                for obsolete_key in ("global_monthly", "total_cases", "total_deaths", "aggregation_scope"):
                    if obsolete_key in disease_data:
                        disease_data.pop(obsolete_key)
                        changed_disease_ids.add(did)
            disease_site_data = build_disease_site_data(
                disease_data,
                country_name_by_code,
                country_name_zh_by_code,
            )
            disease_countries = sorted(
                (disease_data.get("country_series") or {}).keys()
            )
            disease_source_info = []
            for country_code in disease_countries:
                country_source = dict(country_sources_by_code.get(country_code, {}))
                country_source["country_name"] = country_name_by_code.get(country_code)
                country_source["country_name_en"] = country_name_by_code.get(
                    country_code
                )
                country_source["country_name_zh"] = country_name_zh_by_code.get(
                    country_code
                )
                disease_source_info.append(country_source)
            disease_data["generated_at"] = generated_at
            disease_data["source_info"] = disease_source_info
            disease_record_count = sum(
                len(series.get("dates") or [])
                for series in (disease_data.get("country_series") or {}).values()
            )
            disease_exports.append(
                {
                    "disease_id": did,
                    "disease_data": disease_data,
                    "site_data": disease_site_data,
                }
            )
            disease_download_entries.append(
                {
                    "kind": "disease",
                    "id": did.lower(),
                    "disease_id": did,
                    "slug": disease.get("slug"),
                    "name_en": disease.get("name_en"),
                    "name_zh": disease.get("name_zh"),
                    "generated_at": generated_at,
                    "record_count": disease_record_count,
                    "country_count": len(disease_countries),
                    "site_json_path": f"/site-data/diseases/{did.lower()}.json",
                }
            )

        # The projected country and disease snapshots are now complete. Drop
        # the raw row dictionaries before report/literature enrichment and file
        # generation so the export does not keep both representations alive.
        country_record_counts = {
            item["code"]: int(item.get("record_count") or 0)
            for item in country_exports
        }
        all_records_by_country.clear()
        all_source_records_by_country.clear()
        records_by_disease_by_country.clear()
        source_records_by_disease_by_country.clear()
        country_results.clear()
        fresh_results_by_code.clear()
        refreshed_country_data.clear()

        literature_export = {} if surveillance_only or reuse_published_research else await collect_literature_export(
            session,
            diseases_by_id=diseases_by_id,
            surveillance_coverage={
                item["disease_id"]: (
                    set((publish_coverage or {}).get(item["disease_id"], ()))
                    if publish_coverage is not None
                    else set((item["disease_data"].get("country_series") or {}).keys())
                )
                for item in disease_exports
            },
            limit=get_config().literature.public_article_limit,
            title_cache_path=ROOT / "data/cache/literature-title-associations.json",
        )

    # The notice-based Situation module exports its own static shards; the
    # site-data export only needs its snapshot to link literature to events.
    situation_latest = {} if surveillance_only or reuse_published_research else await latest_situation_snapshot()
    situation_weekly: list = []
    situation_monthly: list = []
    literature_export = literature_export if surveillance_only or reuse_published_research else attach_surveillance_evidence(
        literature_export,
        situation_latest,
        diseases_by_id=diseases_by_id,
        related_cache_path=Path(__file__).resolve().parents[2] / "data/cache/research-related.json",
    )

    return {
        "map_population_rows": map_population_rows,
        "country_record_counts": country_record_counts,
        "countries_simple": countries_simple,
        "country_download_entries": country_download_entries,
        "country_exports": country_exports,
        "country_sources_by_code": country_sources_by_code,
        "disease_download_entries": disease_download_entries,
        "disease_exports": disease_exports,
        "disease_knowledge_briefs": disease_knowledge_briefs,
        "diseases": diseases,
        "diseases_by_id": diseases_by_id,
        "generated_at": generated_at,
        "ontology": ontology,
        "ontology_document": ontology_document,
        "report_details": report_details,
        "reports": reports,
        "literature_export": literature_export,
        "reuse_published_research": reuse_published_research,
        "situation_latest": situation_latest,
        "situation_monthly": situation_monthly,
        "situation_weekly": situation_weekly,
        "incremental": incremental,
        "country_scopes_exact": country_scopes_exact,
        "incremental_country_codes": sorted(incremental_codes),
        "retired_country_codes": sorted(retired_country_codes),
        "changed_disease_ids": sorted(changed_disease_ids),
        "country_disease_changes": country_disease_changes,
        "country_dependency_inputs": country_dependency_inputs,
        "partial_country_codes": partial_country_codes,
        "surveillance_only": surveillance_only,
        "static_content_only": static_content_only,
        "static_coverage_receipt": static_coverage_receipt,
        "publish_hashes": (
            {
                code: state["content_hash"]
                for code, state in publish_states.items()
            }
            if publish_states
            else None
        ),
        "publish_curve_refresh_codes": (
            sorted(curve_refresh_codes) if curve_refresh_codes is not None else None
        ),
        "recorded_at_as_of": (
            recorded_at_as_of.isoformat() if recorded_at_as_of else None
        ),
        "recorded_history_complete": (
            all(
                item["country_data"].get("recorded_history_complete") is True
                for item in country_exports
            )
            if recorded_at_as_of is not None
            else None
        ),
    }


def write_site_export_artifacts(
    context: dict,
    output_dir: Path,
    public_site_data_dir: Path,
) -> None:
    """Write build and public artifacts in their established order."""
    phase_started = time.perf_counter()

    def report_phase(name: str) -> None:
        nonlocal phase_started
        now = time.perf_counter()
        print(f"  Artifact timing: {name} {now - phase_started:.1f}s", flush=True)
        phase_started = now

    country_record_counts = context.get("country_record_counts")
    if not isinstance(country_record_counts, dict):
        country_record_counts = {
            code: len(records)
            for code, records in (context.get("all_records_by_country") or {}).items()
        }
    countries_simple = context["countries_simple"]
    country_name_by_code = {
        c["code"]: c["name"]
        for c in countries_simple
        if isinstance(c, dict) and "code" in c and c.get("name") is not None
    }
    country_name_zh_by_code = {
        c["code"]: c["name_zh"]
        for c in countries_simple
        if isinstance(c, dict) and "code" in c and c.get("name_zh") is not None
    }
    country_download_entries = context["country_download_entries"]
    country_exports = context["country_exports"]
    disease_download_entries = context["disease_download_entries"]
    disease_exports = context["disease_exports"]
    disease_knowledge_briefs = context["disease_knowledge_briefs"]
    diseases = context["diseases"]
    diseases_by_id = context["diseases_by_id"]
    generated_at = context["generated_at"]
    ontology = context["ontology"]
    ontology_document = context["ontology_document"]
    report_details = context["report_details"]
    reports = context["reports"]
    literature_export = context.get("literature_export") or {}
    country_download_by_code = {
        str(item.get("code") or "").upper(): item
        for item in country_download_entries
    }
    disease_download_by_id = {
        str(item.get("disease_id") or "").upper(): item
        for item in disease_download_entries
    }

    prepare_site_output_dirs(output_dir, public_site_data_dir)
    write_compact_json(public_site_data_dir / "site-status.json", {"generated_at": generated_at})
    curve_refresh_codes = context.get("publish_curve_refresh_codes")
    limit_curves = curve_refresh_codes is not None
    curve_refresh_set = {str(code) for code in curve_refresh_codes or ()}
    changed_disease_set = {str(disease_id) for disease_id in context.get("changed_disease_ids") or ()}

    # Write disease index
    write_pretty_json(output_dir / "diseases" / "index.json", diseases)
    print(f"  ✓ diseases/index.json ({len(diseases)} diseases)")

    write_pretty_json(output_dir / "disease-ontology.json", ontology_document)
    write_pretty_json(
        public_site_data_dir / "disease-ontology.json", ontology_document
    )
    print(
        "  ✓ disease-ontology.json "
        f"({len(ontology.concept_ids)} concepts, {len(ontology.series_ids)} series)"
    )

    for country_export in country_exports:
        code = country_export["code"]
        if limit_curves and code not in curve_refresh_set:
            continue
        country_data = country_export["country_data"]
        site_data = country_export["site_data"]
        # Published/curve-only runs intentionally carry an empty projection
        # for unchanged countries.  Never replace an existing lossless or
        # compact snapshot with that placeholder: doing so makes a later
        # release appear to contain zero diseases (notably China's 57 series).
        unchanged = bool(country_export.get("unchanged_curve"))
        private_path = output_dir / "countries" / f"{code.lower()}.json"
        public_path = public_site_data_dir / "countries" / f"{code.lower()}.json"
        source_path = public_site_data_dir / "countries" / f"{code.lower()}-source-series.json"
        repair_country_projection = False
        if unchanged and private_path.is_file() and public_path.is_file():
            private_snapshot = _read_json_file(private_path, {})
            public_snapshot = _read_json_file(public_path, {})
            private_count = len(private_snapshot.get("disease_series") or {}) if isinstance(private_snapshot, dict) else 0
            public_count = len(public_snapshot.get("series") or []) if isinstance(public_snapshot, dict) else 0
            repair_country_projection = private_count > public_count
            if repair_country_projection:
                country_data = private_snapshot
                site_data = build_country_site_data(country_data)
        if not (unchanged and private_path.is_file()):
            write_pretty_json(private_path, country_data)
        if not (unchanged and public_path.is_file() and not repair_country_projection):
            write_compact_json(public_path, site_data)
        if not (unchanged and source_path.is_file() and not repair_country_projection):
            write_compact_json(source_path, build_country_source_series_data(country_data))
        summary_data = country_data
        if unchanged and private_path.is_file():
            existing = _read_json_file(private_path, {})
            if isinstance(existing, dict) and existing.get("disease_series"):
                summary_data = existing
        write_compact_json(
            public_site_data_dir / "countries" / f"{code.lower()}-summary.json",
            country_summary(
                summary_data,
                generated_at=generated_at,
                download=country_download_by_code.get(code),
            ),
        )
        print(
            f"  ✓ countries/{code.lower()}.json "
            f"({country_record_counts.get(code, 0)} records)"
        )
    report_phase("country JSON")
    write_subdivision_maps(output_dir, public_site_data_dir, context.get("map_population_rows") or [], recorded_at_as_of=context.get("recorded_at_as_of"), active_codes={item["code"] for item in countries_simple})

    knowledge_mode_counts: dict[str, int] = defaultdict(int)
    knowledge_completeness_values: list[float] = []
    for disease_export in disease_exports:
        did = disease_export["disease_id"]
        disease_data = disease_export.get("disease_data") or {}
        disease_site_data = disease_export["site_data"]
        disease_knowledge_payload = build_disease_knowledge_fields(
            diseases_by_id[did],
            disease_knowledge_briefs.get(did),
        )
        knowledge_mode_counts[
            str(disease_knowledge_payload.get("knowledge_display_mode") or "blocked")
        ] += 1
        knowledge_completeness_values.append(
            float(disease_knowledge_payload.get("knowledge_completeness") or 0.0)
        )
        write_pretty_json(
            output_dir / "disease-knowledge" / f"{did.lower()}.json",
            disease_knowledge_payload,
        )
        if limit_curves and did not in changed_disease_set:
            continue
        unchanged = bool(disease_export.get("unchanged_curve"))
        private_path = output_dir / "diseases" / f"{did.lower()}.json"
        public_path = public_site_data_dir / "diseases" / f"{did.lower()}.json"
        repair_disease_projection = False
        if unchanged and private_path.is_file() and public_path.is_file():
            private_snapshot = _read_json_file(private_path, {})
            public_snapshot = _read_json_file(public_path, {})
            private_count = len(private_snapshot.get("country_series") or {}) if isinstance(private_snapshot, dict) else 0
            public_count = len(public_snapshot.get("series") or []) if isinstance(public_snapshot, dict) else 0
            repair_disease_projection = private_count > public_count
            if repair_disease_projection:
                disease_data = private_snapshot
                disease_site_data = build_disease_site_data(
                    disease_data, country_name_by_code, country_name_zh_by_code,
                )
        if not (unchanged and private_path.is_file()):
            write_pretty_json(private_path, disease_data)
        if not (unchanged and public_path.is_file() and not repair_disease_projection):
            write_compact_json(public_path, disease_site_data)
        summary_data = disease_data
        if unchanged and private_path.is_file():
            existing = _read_json_file(private_path, {})
            if isinstance(existing, dict) and existing.get("country_series"):
                summary_data = existing
        summary_countries = {
            item["code"]: item["country_data"]
            for item in country_exports
        }
        write_compact_json(
            public_site_data_dir / "diseases" / f"{did.lower()}-summary.json",
            disease_summary(
                summary_data,
                generated_at=generated_at,
                countries=summary_countries,
                download=disease_download_by_id.get(did),
            ),
        )
    rewritten_diseases = len(changed_disease_set) if limit_curves else len(diseases)
    print(
        f"  ✓ diseases/{diseases[0]['disease_id'].lower()}.json … "
        f"({rewritten_diseases} rewritten, {len(diseases)} in catalogue)"
    )
    print(
        f"  ✓ disease-knowledge/{diseases[0]['disease_id'].lower()}.json … ({len(diseases)} files)"
    )
    print(
        "  Knowledge quality: "
        + ", ".join(
            f"{mode}={knowledge_mode_counts.get(mode, 0)}"
            for mode in ("full", "partial", "blocked")
        )
    )
    print(
        "  ✓ download catalogue entries "
        f"({len(country_download_entries)} countries, "
        f"{len(disease_download_entries)} diseases)"
    )
    report_phase("disease JSON and knowledge")

    write_pretty_json(output_dir / "reports" / "index.json", reports)
    write_compact_json(public_site_data_dir / "reports" / "index.json", reports)
    print(f"  ✓ reports/index.json ({len(reports)} reports)")

    for report_id, detail in report_details.items():
        write_pretty_json(output_dir / "reports" / f"{report_id}.json", detail)
        write_compact_json(public_site_data_dir / "reports" / f"{report_id}.json", detail)
    print(f"  ✓ reports/<id>.json ({len(report_details)} files)")
    expected_report_files = {
        "index.json",
        *[f"{report['id']}.json" for report in reports if isinstance(report, dict) and report.get("id") is not None],
    }
    remove_stale_json_files(output_dir / "reports", expected_report_files)
    remove_stale_json_files(public_site_data_dir / "reports", expected_report_files)
    report_phase("report JSON")

    if not context.get("reuse_published_research"):
        write_literature_artifacts(
            literature_export,
            output_dir,
            public_site_data_dir=public_site_data_dir,
        )
        print(f"  ✓ research/index.json ({len(literature_export.get('articles') or [])} published articles)")
    report_phase("literature JSON")

    # ── Meta ──
    meta = {
        "generated_at": generated_at,
        "total_countries": sum(
            1 for country in countries_simple if country.get("data_available")
        ),
        "total_diseases": len(diseases),
        "total_reports": len(reports),
        "countries": countries_simple,
        "knowledge_quality": {
            "display_modes": dict(sorted(knowledge_mode_counts.items())),
            "average_completeness": (
                round(
                    sum(knowledge_completeness_values)
                    / len(knowledge_completeness_values),
                    3,
                )
                if knowledge_completeness_values
                else 0.0
            ),
            "schema_version": 3,
        },
        "disease_ontology": {
            "registry_id": ontology_document["registry_id"],
            "schema_version": ontology_document["schema_version"],
            "default_rollup_policy": ontology_document["default_rollup_policy"],
            "concept_count": len(ontology.concept_ids),
            "source_series_count": len(ontology.series_ids),
        },
    }
    write_pretty_json(output_dir / "meta.json", meta)
    print("  ✓ meta.json")

    about_snapshot = build_about_snapshot(
        countries_simple=[
            country
            for country in countries_simple
            if country.get("data_available")
        ],
        diseases=diseases,
        reports=reports,
        generated_at=generated_at,
    )
    write_pretty_json(output_dir / "about.json", about_snapshot)
    print("  ✓ about.json")

    # Situation artifacts are written by src.services.situation_notices.export
    # under situation/international; nothing is written here any more.
    report_phase("metadata and situation JSON")

    # Reconcile stale artifacts only after every new artifact is safely on disk.
    # This keeps unchanged files intact throughout export and prevents a failed
    # run from leaving an empty site-data directory behind.
    remove_stale_json_files(
        output_dir / "countries",
        {f"{item['code'].lower()}.json" for item in country_exports},
    )
    disease_json_names = {f"{item['disease_id'].lower()}.json" for item in disease_exports}
    remove_stale_json_files(output_dir / "diseases", disease_json_names | {"index.json"})
    remove_stale_json_files(output_dir / "disease-knowledge", disease_json_names)
    remove_stale_json_files(
        output_dir / "reports",
        {"index.json", *[f"{report_id}.json" for report_id in report_details]},
    )
    remove_stale_json_files(
        public_site_data_dir / "countries",
        {
            filename
            for item in country_exports
            for filename in (
                f"{item['code'].lower()}.json",
                f"{item['code'].lower()}-source-series.json",
                f"{item['code'].lower()}-summary.json",
            )
        },
    )
    remove_stale_json_files(
        public_site_data_dir / "diseases",
        disease_json_names | {f"{item['disease_id'].lower()}-summary.json" for item in disease_exports},
    )
    # Retire the legacy v2/v3 Situation artifacts. Only top-level JSON files
    # are removed, so situation/international is never touched.
    for legacy in ("", "v3", "v3/weekly", "v3/monthly", "weeks", "months"):
        remove_stale_json_files(output_dir / "situation" / legacy, set())
        remove_stale_json_files(public_site_data_dir / "situation" / legacy, set())
    _write_publish_hash_manifest(output_dir, context)
    if "country_dependency_inputs" in context:
        _save_dependency_receipt(context, output_dir, public_site_data_dir)
    if context.get("static_coverage_receipt"):
        write_pretty_json(output_dir / "static-surveillance-coverage.json", context["static_coverage_receipt"])
    report_phase("stale file cleanup and hashes")


def write_incremental_site_export_artifacts(
    context: dict,
    output_dir: Path,
    public_site_data_dir: Path,
) -> None:
    """Write changed full snapshots and refresh every compact browser projection."""

    prepare_site_output_dirs(output_dir, public_site_data_dir)
    write_compact_json(public_site_data_dir / "site-status.json", {"generated_at": context["generated_at"]})
    changed_countries = set(context.get("incremental_country_codes") or ())
    changed_diseases = set(context.get("changed_disease_ids") or ())
    countries_by_code = {
        item["code"]: item for item in context["country_exports"]
    }
    diseases_by_id = {
        item["disease_id"]: item for item in context["disease_exports"]
    }
    country_download_by_code = {
        str(item.get("code") or "").upper(): item
        for item in context.get("country_download_entries") or ()
    }
    disease_download_by_id = {
        str(item.get("disease_id") or "").upper(): item
        for item in context.get("disease_download_entries") or ()
    }

    for code in sorted(changed_countries):
        country_export = countries_by_code.get(code)
        if not country_export:
            continue
        country_data = country_export["country_data"]
        write_pretty_json(
            output_dir / "countries" / f"{code.lower()}.json",
            country_data,
        )

    # Only refresh affected browser projections. Missing files are repaired so
    # an older snapshot can still be used as the base for an incremental run.
    for code, country_export in countries_by_code.items():
        site_path = public_site_data_dir / "countries" / f"{code.lower()}.json"
        source_path = public_site_data_dir / "countries" / f"{code.lower()}-source-series.json"
        summary_path = public_site_data_dir / "countries" / f"{code.lower()}-summary.json"
        projections_exist = site_path.is_file() and source_path.is_file()
        if code not in changed_countries and projections_exist and summary_path.is_file():
            continue
        country_data = country_export["country_data"]
        if code in changed_countries or not projections_exist:
            write_compact_json(site_path, country_export["site_data"])
            write_compact_json(source_path, build_country_source_series_data(country_data))
        if not country_data.get("disease_series") and (output_dir / "countries" / f"{code.lower()}.json").is_file():
            existing = _read_json_file(output_dir / "countries" / f"{code.lower()}.json", {})
            if isinstance(existing, dict):
                country_data = existing
        write_compact_json(summary_path, country_summary(
            country_data,
            generated_at=context["generated_at"],
            download=country_download_by_code.get(code),
        ))

    for disease_id in sorted(changed_diseases):
        disease_export = diseases_by_id.get(disease_id)
        if not disease_export:
            continue
        disease_data = disease_export.get("disease_data") or {}
        write_pretty_json(
            output_dir / "diseases" / f"{disease_id.lower()}.json",
            disease_data,
        )
    # These small knowledge payloads are independent of surveillance curves.
    # Content-aware writes also remove withdrawn content without rewriting curves.
    knowledge_names = set()
    knowledge_modes: dict[str, int] = defaultdict(int)
    knowledge_completeness = []
    for disease in context["diseases"]:
        disease_id = disease["disease_id"]
        knowledge_names.add(f"{disease_id.lower()}.json")
        knowledge_payload = build_disease_knowledge_fields(
            disease, context["disease_knowledge_briefs"].get(disease_id),
        )
        knowledge_modes[str(knowledge_payload.get("knowledge_display_mode") or "blocked")] += 1
        knowledge_completeness.append(float(knowledge_payload.get("knowledge_completeness") or 0.0))
        write_pretty_json(
            output_dir / "disease-knowledge" / f"{disease_id.lower()}.json", knowledge_payload,
        )
    remove_stale_json_files(output_dir / "disease-knowledge", knowledge_names)

    for disease_id, disease_export in diseases_by_id.items():
        site_path = public_site_data_dir / "diseases" / f"{disease_id.lower()}.json"
        summary_path = public_site_data_dir / "diseases" / f"{disease_id.lower()}-summary.json"
        if disease_id not in changed_diseases and site_path.is_file() and summary_path.is_file():
            continue
        if disease_id in changed_diseases or not site_path.is_file():
            write_compact_json(site_path, disease_export["site_data"])
        disease_data = disease_export.get("disease_data") or {}
        if not disease_data.get("country_series") and (output_dir / "diseases" / f"{disease_id.lower()}.json").is_file():
            existing = _read_json_file(output_dir / "diseases" / f"{disease_id.lower()}.json", {})
            if isinstance(existing, dict):
                disease_data = existing
        summary_countries = {}
        for code, country_export in countries_by_code.items():
            country_data = country_export["country_data"]
            if not country_data.get("disease_series") and (output_dir / "countries" / f"{code.lower()}.json").is_file():
                existing = _read_json_file(output_dir / "countries" / f"{code.lower()}.json", {})
                if isinstance(existing, dict):
                    country_data = existing
            summary_countries[code] = country_data
        write_compact_json(summary_path, disease_summary(
            disease_data,
            generated_at=context["generated_at"],
            countries=summary_countries,
            download=disease_download_by_id.get(disease_id),
        ))

    existing_meta = _read_json_file(output_dir / "meta.json", {})
    if not isinstance(existing_meta, dict):
        existing_meta = {}
    existing_meta.update(
        {
            "generated_at": context["generated_at"],
            "total_countries": sum(
                1
                for country in context["countries_simple"]
                if country.get("data_available")
            ),
            "total_diseases": len(context["diseases"]),
            "total_reports": len(context["reports"]),
            "countries": context["countries_simple"],
            "knowledge_quality": {
                "display_modes": dict(sorted(knowledge_modes.items())),
                "average_completeness": round(sum(knowledge_completeness) / len(knowledge_completeness), 3) if knowledge_completeness else 0.0,
                "schema_version": 3,
            },
        }
    )
    write_pretty_json(output_dir / "meta.json", existing_meta)

    about_snapshot = build_about_snapshot(
        countries_simple=[
            country
            for country in context["countries_simple"]
            if country.get("data_available")
        ],
        diseases=context["diseases"],
        reports=context["reports"],
        generated_at=context["generated_at"],
    )
    write_pretty_json(output_dir / "about.json", about_snapshot)

    write_pretty_json(output_dir / "reports" / "index.json", context["reports"])
    write_compact_json(public_site_data_dir / "reports" / "index.json", context["reports"])
    for report_id, detail in (context.get("report_details") or {}).items():
        write_pretty_json(output_dir / "reports" / f"{report_id}.json", detail)
        write_compact_json(public_site_data_dir / "reports" / f"{report_id}.json", detail)
    expected_report_files = {
        "index.json",
        *[
            f"{report['id']}.json"
            for report in context.get("reports") or []
            if isinstance(report, dict) and report.get("id") is not None
        ],
    }
    remove_stale_json_files(output_dir / "reports", expected_report_files)
    remove_stale_json_files(public_site_data_dir / "reports", expected_report_files)

    if not context.get("reuse_published_research"):
        write_literature_artifacts(
            context["literature_export"],
            output_dir,
            public_site_data_dir=public_site_data_dir,
        )
    # Reconcile explicit withdrawals only after replacement artifacts succeed.
    # Ordinary unchanged scopes remain untouched.
    for code in context.get("retired_country_codes") or ():
        (output_dir / "countries" / f"{code.lower()}.json").unlink(missing_ok=True)
        (public_site_data_dir / "countries" / f"{code.lower()}.json").unlink(missing_ok=True)
        (public_site_data_dir / "countries" / f"{code.lower()}-source-series.json").unlink(missing_ok=True)
    if not context.get("static_content_only"):
        write_subdivision_maps(
            output_dir,
            public_site_data_dir,
            context.get("map_population_rows") or [],
            recorded_at_as_of=context.get("recorded_at_as_of"),
            active_codes={item["code"] for item in context["countries_simple"]},
            preserve_existing=True,
        )
    _write_publish_hash_manifest(output_dir, context)
    if "country_dependency_inputs" in context:
        _save_dependency_receipt(context, output_dir, public_site_data_dir)
    if context.get("static_coverage_receipt"):
        write_pretty_json(output_dir / "static-surveillance-coverage.json", context["static_coverage_receipt"])

    print(
        "  ✓ incremental site artifacts "
        f"({len(changed_countries)} countries, {len(changed_diseases)} diseases)"
    )


async def export(
    output_dir: Path,
    manifest_output: Path,
    allow_empty_export: bool = False,
    *,
    public_site_data_dir: Path = DEFAULT_PUBLIC_SITE_DATA_OUTPUT,
    direct_download_output_dir: Path = DEFAULT_DIRECT_DOWNLOAD_OUTPUT,
    direct_download_url_base: str = DEFAULT_DIRECT_DOWNLOAD_URL_BASE,
    direct_download_max_file_bytes: int = DEFAULT_TARGET_FILE_BYTES,
    direct_download_workers: int | None = None,
    incremental_country_codes: list[str] | tuple[str, ...] | None = None,
    recorded_at_as_of=None,
    incremental_site: bool = False,
    country_scopes_exact: bool = False,
    content_only: bool = False,
    reuse_published_research: bool = False,
) -> None:
    """Package and write one complete or scoped incremental export."""
    collect_started = time.perf_counter()
    context = await collect_site_export_context(
        output_dir,
        allow_empty_export,
        incremental_country_codes,
        public_site_data_dir=public_site_data_dir,
        recorded_at_as_of=recorded_at_as_of,
        incremental_site=incremental_site,
        country_scopes_exact=country_scopes_exact,
        static_content_only=content_only,
        reuse_published_research=reuse_published_research,
    )
    print(
        "  Phase timing: database reads and projections "
        f"{time.perf_counter() - collect_started:.1f}s",
        flush=True,
    )
    country_download_entries = context["country_download_entries"]
    disease_download_entries = context["disease_download_entries"]

    artifact_started = time.perf_counter()
    if context.get("incremental"):
        write_incremental_site_export_artifacts(
            context,
            output_dir,
            public_site_data_dir,
        )
    else:
        write_site_export_artifacts(context, output_dir, public_site_data_dir)
    print(
        "  Phase timing: site JSON artifacts "
        f"{time.perf_counter() - artifact_started:.1f}s",
        flush=True,
    )
    if content_only:
        print("  Content-only export completed; frozen surveillance curves and download archives reused", flush=True)
        return

    # Freeze the curves and watermarks from the shared release read snapshot;
    # concurrent collections can already have committed newer formal facts.
    import os
    projection_dir = output_dir / "_release-projection"
    if os.environ.get("GLOBALID_RELEASE_FROM_OBSERVATIONS") == "1" and recorded_at_as_of is None:
        from sqlalchemy import bindparam, text
        from src.generation.release_projection_snapshot import write_projection_snapshot

        selected_codes = (
            context["incremental_country_codes"] if context.get("incremental")
            else [country["code"] for country in context["country_exports"]]
        )
        high_water = {}
        if selected_codes:
            async with get_db() as projection_db:
                watermarks = await projection_db.execute(
                    text(
                        "SELECT geography_key, max(updated_at) FROM disease_series_observations "
                        "WHERE geography_key IN :keys GROUP BY geography_key"
                    ).bindparams(bindparam("keys", expanding=True)),
                    {"keys": [f"country:{code}:national" for code in selected_codes]},
                )
                high_water = {
                    str(key).removeprefix("country:").removesuffix(":national"): value
                    for key, value in watermarks
                }
        write_projection_snapshot(context, projection_dir, high_water)
    else:
        # An ordinary/manual export must never leave an earlier release's
        # projection eligible for acknowledgement.
        (projection_dir / "manifest.json").unlink(missing_ok=True)

    downloads_started = time.perf_counter()
    curve_refresh_codes = context.get("publish_curve_refresh_codes")
    if context.get("incremental"):
        changed_country_codes = set(context["incremental_country_codes"])
        changed_disease_ids = set(context["changed_disease_ids"])
    elif curve_refresh_codes is not None:
        changed_country_codes = set(curve_refresh_codes)
        changed_disease_ids = set(context.get("changed_disease_ids") or ())
    else:
        changed_country_codes = None
        changed_disease_ids = None
    # An existing schema 4 manifest stays on legacy files. Cell files are used
    # for a new output directory or a manifest that is already schema 5.
    downloads_manifest = build_direct_download_files(
        context,
        direct_download_output_dir,
        download_url_base=direct_download_url_base,
        max_file_bytes=direct_download_max_file_bytes,
        workers=direct_download_workers,
        changed_country_codes=changed_country_codes,
        changed_disease_ids=changed_disease_ids,
    )
    print(
        "  Phase timing: partitioned download files "
        f"{time.perf_counter() - downloads_started:.1f}s",
        flush=True,
    )
    manifest_output.parent.mkdir(parents=True, exist_ok=True)
    write_pretty_json(manifest_output, downloads_manifest)
    print(
        "  ✓ partitioned CSV/JSON/XLSX downloads "
        f"({len(country_download_entries)} countries, "
        f"{len(disease_download_entries)} diseases)"
    )
    print("  ✓ frontend download manifest uses GitHub Raw main-branch files")
    print(f"\nDone. Data written to: {output_dir}")
