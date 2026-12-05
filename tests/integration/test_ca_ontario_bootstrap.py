import os

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from src.generation.site_data_database import ensure_standard_country_rows


async def test_ontario_bootstrap_persists_and_repairs_subdivision_columns():
    url = os.environ.get("TEST_SNAPSHOT_DATABASE_URL")
    if not url:
        pytest.skip("TEST_SNAPSHOT_DATABASE_URL must point to a disposable PostgreSQL database")
    engine = create_async_engine(url)
    try:
        async with engine.begin() as db:
            await db.execute(text("SET LOCAL search_path TO pg_temp"))
            await db.execute(text("""
                CREATE TEMP TABLE countries (
                    code text PRIMARY KEY, name text, name_en text, name_local text, language text,
                    timezone text, data_source_url text, data_source_type text, crawler_config json,
                    parser_config json, disease_mapping_rules json, report_config json, is_active boolean,
                    metadata json, notes text, created_at timestamptz, updated_at timestamptz,
                    location_type text DEFAULT 'country', parent_code text)
            """))
            await db.execute(text("""
                CREATE TEMP TABLE country_scopes (
                    scope_code text PRIMARY KEY, country_code text, scope_type text, language_code text,
                    display_name text, is_default boolean, is_active boolean, metadata json,
                    created_at timestamptz, updated_at timestamptz)
            """))
            await ensure_standard_country_rows(db, ["CA", "CA-ON"])
            hierarchy = text("SELECT code, location_type, parent_code FROM countries ORDER BY code")
            expected = [("CA", "country", None), ("CA-ON", "subdivision", "CA")]
            assert (await db.execute(hierarchy)).all() == expected
            await db.execute(text("UPDATE countries SET location_type='country', parent_code=NULL WHERE code='CA-ON'"))
            await ensure_standard_country_rows(db, ["CA-ON"])
            await ensure_standard_country_rows(db, ["CA-ON"])
            assert (await db.execute(hierarchy)).all() == expected
    finally:
        await engine.dispose()
