"""Database readiness steps required before generating site data."""

from __future__ import annotations

import json
from collections.abc import Iterable
from typing import Any

from sqlalchemy import text

from src.core.country_library import (
    get_country_bootstrap_config,
    get_country_profile,
    get_standard_country_codes,
)
from src.core.database import Base, get_db
from src.core.db_schema import ensure_country_scope


def _build_country_metadata(profile: Any, bootstrap: dict) -> dict:
    """Build location-aware metadata without labelling subdivisions as ISO alpha-2."""

    metadata = {
        "standard_source": profile.source,
        "site_export_bootstrap": True,
    }
    for field in (
        "parent_country_code",
        "location_type",
        "iso_country_code",
        "iso_subdivision_code",
    ):
        if bootstrap.get(field):
            metadata[field] = bootstrap[field]

    iso_alpha2 = bootstrap.get("iso_country_code")
    if not iso_alpha2 and len(profile.code) == 2:
        iso_alpha2 = profile.code
    if iso_alpha2:
        metadata["iso_alpha2"] = iso_alpha2

    flag_country_code = bootstrap.get("parent_country_code") or iso_alpha2
    if flag_country_code:
        metadata["flag_country_code"] = flag_country_code
    return metadata


async def ensure_standard_country_rows(
    session: Any,
    country_codes: Iterable[str] | None = None,
) -> None:
    """Seed canonical country rows required by the public site export.

    ``country_codes`` permits a rollout to initialize only its approved scope;
    the default remains the complete public-site catalogue.
    """
    selected_codes = (
        get_standard_country_codes()
        if country_codes is None
        else sorted({str(code).strip().upper() for code in country_codes})
    )
    for code in selected_codes:
        profile = get_country_profile(code)
        bootstrap = get_country_bootstrap_config(code)
        await session.execute(
            text("""
                INSERT INTO countries (
                    code, name, name_en, name_local, language, timezone,
                    data_source_url, data_source_type,
                    crawler_config, parser_config, disease_mapping_rules, report_config,
                    is_active, metadata, notes, created_at, updated_at
                ) VALUES (
                    :code, :name, :name_en, :name_local, :language, :timezone,
                    :data_source_url, :data_source_type,
                    CAST(:crawler_config AS json), CAST(:parser_config AS json),
                    CAST(:disease_mapping_rules AS json), CAST(:report_config AS json),
                    true, CAST(:metadata AS json), :notes, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
                )
                ON CONFLICT (code) DO UPDATE SET
                    name = EXCLUDED.name,
                    name_en = EXCLUDED.name_en,
                    name_local = EXCLUDED.name_local,
                    language = CASE
                        WHEN countries.name = countries.code AND countries.name_en = countries.code
                            THEN EXCLUDED.language
                        ELSE COALESCE(NULLIF(countries.language, ''), EXCLUDED.language)
                    END,
                    timezone = CASE
                        WHEN countries.name = countries.code AND countries.name_en = countries.code
                            THEN EXCLUDED.timezone
                        ELSE COALESCE(NULLIF(countries.timezone, ''), EXCLUDED.timezone)
                    END,
                    data_source_url = COALESCE(NULLIF(countries.data_source_url, ''), EXCLUDED.data_source_url),
                    data_source_type = COALESCE(NULLIF(countries.data_source_type, ''), EXCLUDED.data_source_type),
                    crawler_config = CASE
                        WHEN countries.crawler_config IS NULL OR countries.crawler_config::text = '{}' THEN EXCLUDED.crawler_config
                        ELSE countries.crawler_config
                    END,
                    parser_config = CASE
                        WHEN countries.parser_config IS NULL OR countries.parser_config::text = '{}' THEN EXCLUDED.parser_config
                        ELSE countries.parser_config
                    END,
                    disease_mapping_rules = CASE
                        WHEN countries.disease_mapping_rules IS NULL OR countries.disease_mapping_rules::text = '{}' THEN EXCLUDED.disease_mapping_rules
                        ELSE countries.disease_mapping_rules
                    END,
                    report_config = CASE
                        WHEN countries.report_config IS NULL OR countries.report_config::text = '{}' THEN EXCLUDED.report_config
                        ELSE countries.report_config
                    END,
                    metadata = CASE
                        WHEN EXCLUDED.metadata::jsonb ? 'iso_subdivision_code' THEN
                            (
                                (COALESCE(countries.metadata::jsonb, '{}'::jsonb) - 'iso_alpha2')
                                || EXCLUDED.metadata::jsonb
                            )::json
                        WHEN countries.metadata IS NULL OR countries.metadata::text = '{}' THEN EXCLUDED.metadata
                        ELSE countries.metadata
                    END,
                    notes = COALESCE(NULLIF(countries.notes, ''), EXCLUDED.notes),
                    is_active = true,
                    updated_at = CURRENT_TIMESTAMP
                """),
            {
                "code": profile.code,
                "name": profile.name,
                "name_en": profile.name_en,
                "name_local": profile.name_local,
                "language": profile.language,
                "timezone": profile.timezone,
                "data_source_url": bootstrap.get("data_source_url"),
                "data_source_type": bootstrap.get("data_source_type"),
                "crawler_config": json.dumps(bootstrap.get("crawler_config", {})),
                "parser_config": json.dumps(bootstrap.get("parser_config", {})),
                "disease_mapping_rules": json.dumps(bootstrap.get("disease_mapping_rules", {})),
                "report_config": json.dumps(bootstrap.get("report_config", {})),
                "metadata": json.dumps(_build_country_metadata(profile, bootstrap)),
                "notes": bootstrap.get("notes"),
            },
        )
        if code == "CA-ON":
            # Migration 0015 defaulted Ontario's relational geography to country.
            await session.execute(
                text("""
                    UPDATE countries SET location_type = :kind, parent_code = :parent
                    WHERE code = :code AND (
                        location_type IS DISTINCT FROM :kind OR parent_code IS DISTINCT FROM :parent
                    )
                """),
                {"code": code, "kind": bootstrap["location_type"], "parent": bootstrap["parent_country_code"]},
            )
        await ensure_country_scope(
            session,
            scope_code=profile.code,
            country_code=profile.code,
            scope_type="canonical",
            language_code=profile.language,
            display_name=profile.name,
            is_default=True,
            is_active=True,
            metadata={"origin": "generate_site_data", "source": profile.source},
        )


async def ensure_site_export_database_ready() -> int:
    """Validate the migrated database without changing schema or source data."""
    async with get_db() as session:
        tables_ready = bool(
            (
                await session.execute(
                    text("""
                        SELECT NOT EXISTS (
                          SELECT 1
                          FROM unnest(CAST(:table_names AS text[])) AS expected(table_name)
                          WHERE to_regclass('public.' || expected.table_name) IS NULL
                        )
                    """),
                    {"table_names": sorted(Base.metadata.tables)},
                )
            ).scalar_one()
        )
        required_columns_ready = bool(
            (
                await session.execute(
                    text("""
                        SELECT
                          (SELECT COUNT(*) FROM information_schema.columns
                           WHERE table_schema='public'
                             AND (table_name, column_name) IN (
                               ('disease_knowledge_briefs','definition'),
                               ('disease_knowledge_briefs','source_ids'),
                               ('disease_knowledge_briefs','metadata'),
                               ('disease_knowledge_sources','resolved_url'),
                               ('disease_knowledge_sources','content_text'),
                               ('disease_knowledge_sources','review_status'),
                               ('country_scopes','scope_code'),
                               ('country_scopes','scope_type'),
                               ('country_scopes','language_code'),
                               ('country_scopes','display_name'),
                               ('country_scopes','is_default'),
                               ('country_scopes','is_active'),
                               ('country_scopes','metadata')
                             )) = 13
                          AND EXISTS (
                            SELECT 1 FROM information_schema.columns
                            WHERE table_schema='public' AND table_name='disease_mappings'
                              AND column_name='country_code'
                              AND character_maximum_length >= 20
                          )
                    """)
                )
            ).scalar_one()
        )
        if not tables_ready or not required_columns_ready:
            raise RuntimeError(
                "Site export requires the migrated database schema; apply database "
                "migrations before exporting. Export does not repair or seed data."
            )
        result = await session.execute(text("SELECT COUNT(*) FROM countries"))
        return int(result.scalar() or 0)
