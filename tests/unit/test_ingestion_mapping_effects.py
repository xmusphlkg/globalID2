"""Organization resolves names read-only; commit owns counters and suggestions."""
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker

from src.data.normalizers import disease_mapper_db as mapper_module
from src.services.ingestion.mapping_effects import persist_mapping_effects
from src.core.country_codes import canonical_country_code


async def test_deferred_mapping_never_writes_during_organization(monkeypatch):
    calls = []
    class Session:
        async def execute(self, statement, parameters):
            calls.append(str(statement))
            assert str(statement).lstrip().startswith("SELECT")
            return SimpleNamespace(fetchone=lambda: ("D007", 1) if parameters["name"] == "known" else None)
    @asynccontextmanager
    async def database():
        yield Session()
    monkeypatch.setattr(mapper_module, "get_db", database)
    mapper = mapper_module.DiseaseMapperDB("CN")
    mapper.defer_writes = True
    mapper._record_unknown_disease = AsyncMock(side_effect=AssertionError("organize wrote suggestions"))
    assert await mapper.map_local_to_id("known") == "D007"
    assert await mapper.map_local_to_id("unknown") is None
    assert mapper.pending_effects == [{"kind": "usage", "country": "CN", "name": "known"}, {"kind": "unknown", "country": "CN", "name": "unknown"}]
    assert len(calls) == 2


async def test_report_rollback_discards_mapping_side_effects():
    pytest.importorskip("aiosqlite")
    engine = create_async_engine("sqlite+aiosqlite://")
    maker = async_sessionmaker(engine)
    try:
        async with engine.begin() as connection:
            await connection.execute(text("CREATE TABLE disease_mappings (country_code TEXT, local_name TEXT, usage_count INTEGER, last_used_at TEXT)"))
            await connection.execute(text("CREATE TABLE disease_learning_suggestions (country_code TEXT, local_name TEXT, occurrence_count INTEGER, first_seen_at TEXT, last_seen_at TEXT, UNIQUE(country_code,local_name))"))
            await connection.execute(text("INSERT INTO disease_mappings VALUES ('CN','known',0,NULL)"))
        async with maker() as db:
            await persist_mapping_effects(db, [{"kind": "usage", "country": "CN", "name": "known"}, {"kind": "unknown", "country": "CN", "name": "unknown"}])
            await db.rollback()
        async with maker() as db:
            assert (await db.execute(text("SELECT usage_count FROM disease_mappings"))).scalar_one() == 0
            assert (await db.execute(text("SELECT COUNT(*) FROM disease_learning_suggestions"))).scalar_one() == 0
    finally:
        await engine.dispose()


def test_canonical_country_code_preserves_country_and_removes_language_scope():
    assert canonical_country_code("CN_EN") == "CN"
    assert canonical_country_code(" cn_en ") == "CN"
    assert canonical_country_code("US-AK") == "US-AK"
    assert canonical_country_code(None) == ""


async def test_language_scope_unknown_effect_uses_country_foreign_key():
    pytest.importorskip("aiosqlite")
    engine = create_async_engine("sqlite+aiosqlite://")
    maker = async_sessionmaker(engine)
    try:
        async with engine.begin() as connection:
            await connection.execute(text("PRAGMA foreign_keys = ON"))
            await connection.execute(text("CREATE TABLE countries (code TEXT PRIMARY KEY)"))
            await connection.execute(text("INSERT INTO countries VALUES ('CN')"))
            await connection.execute(text("""
                CREATE TABLE disease_learning_suggestions (
                    country_code TEXT NOT NULL REFERENCES countries(code),
                    local_name TEXT NOT NULL,
                    occurrence_count INTEGER NOT NULL,
                    first_seen_at TEXT,
                    last_seen_at TEXT,
                    UNIQUE(country_code, local_name)
                )
            """))
        async with maker() as db:
            await persist_mapping_effects(db, [{"kind": "unknown", "country": "CN_EN", "name": "COVID19"}])
            await db.commit()
        async with maker() as db:
            row = (await db.execute(text(
                "SELECT country_code, local_name FROM disease_learning_suggestions"
            ))).one()
            assert row == ("CN", "COVID19")
    finally:
        await engine.dispose()


async def test_cn_official_english_uses_scoped_target_even_when_wildcard_is_frequent(monkeypatch):
    pytest.importorskip("aiosqlite")
    from src.data.normalizers.english_mapper import create_disease_mapper

    engine = create_async_engine("sqlite+aiosqlite://")
    maker = async_sessionmaker(engine)
    try:
        async with engine.begin() as connection:
            await connection.execute(text("CREATE TABLE disease_mappings (id INTEGER, country_code TEXT, disease_id TEXT, local_name TEXT, source_id TEXT, usage_count INTEGER, priority INTEGER, is_active BOOLEAN, last_used_at TEXT)"))
            await connection.execute(text("""INSERT INTO disease_mappings VALUES
                (1, 'CN_EN', 'D057', 'Monkey pox', '*', 500, 100, true, null),
                (2, 'CN_EN', 'D065', 'Monkey pox', 'SRC_CN_CDC', 0, 100, true, null)"""))
        monkeypatch.setattr(mapper_module, "get_db", maker)
        mapper = await create_disease_mapper("CN", "en", "PubMed")
        mapper.defer_writes = True
        assert await mapper.map_local_to_id("Monkey pox") == "D065"
        async with maker.begin() as db:
            await persist_mapping_effects(db, mapper.pending_effects)
            assert (await db.execute(text("SELECT usage_count FROM disease_mappings ORDER BY id"))).scalars().all() == [500, 1]
    finally:
        await engine.dispose()


async def test_cn_national_alias_does_not_leak_to_generic_english_lookup(monkeypatch):
    pytest.importorskip("aiosqlite")
    from src.data.normalizers import english_mapper

    engine = create_async_engine("sqlite+aiosqlite://")
    maker = async_sessionmaker(engine)
    try:
        async with engine.begin() as db:
            await db.execute(text("CREATE TABLE disease_mappings (id INTEGER, country_code TEXT, disease_id TEXT, local_name TEXT, source_id TEXT, usage_count INTEGER, confidence_score REAL, priority INTEGER, is_active BOOLEAN)"))
            await db.execute(text("CREATE TABLE standard_diseases (disease_id TEXT, standard_name_en TEXT)"))
            await db.execute(text("INSERT INTO standard_diseases VALUES ('D057', 'SFTS'), ('D065', 'Mpox')"))
            await db.execute(text("""INSERT INTO disease_mappings VALUES
                (1, 'CN_EN', 'D057', 'Shared example', '*', 0, 1.0, 100, true),
                (2, 'CN_EN', 'D065', 'National example', 'SRC_CN_CDC', 0, 1.0, 100, true)"""))
        monkeypatch.setattr(mapper_module, "get_db", maker)
        monkeypatch.setattr(english_mapper, "get_db", maker)
        generic = await english_mapper.create_disease_mapper("CN", "en")
        generic.defer_writes = True
        assert await generic.map_local_to_id("Shared example") == 'D057'
        assert await generic.map_local_to_id("National example") is None
        overseas = await english_mapper.create_disease_mapper("US", "en")
        assert await overseas.fuzzy_match_english("National example") is None
        assert await overseas.fuzzy_match_english("Shared example") == 'D057'
    finally:
        await engine.dispose()
