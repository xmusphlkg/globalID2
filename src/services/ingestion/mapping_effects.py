"""Apply mapping counters and learning suggestions inside the report commit."""
from sqlalchemy import text

from src.core.country_codes import canonical_country_code


async def persist_mapping_effects(db, effects):
    for effect in effects:
        country_scope = effect["country"]
        parameters = {"country": country_scope, "name": effect["name"]}
        if effect["kind"] == "usage" and effect.get("mapping_id") is not None:
            await db.execute(text("""
                UPDATE disease_mappings SET usage_count = usage_count + 1, last_used_at = CURRENT_TIMESTAMP
                WHERE id = :mapping_id
            """), {"mapping_id": effect["mapping_id"]})
        elif effect["kind"] == "usage":
            await db.execute(text("""
                UPDATE disease_mappings
                SET usage_count = usage_count + 1, last_used_at = CURRENT_TIMESTAMP
                WHERE country_code = :country AND local_name = :name
            """), parameters)
        elif effect["kind"] == "unknown":
            # Mapping scopes such as CN_EN identify a language-specific
            # mapping table. Suggestions belong to the canonical country
            # entity because their FK references countries.code.
            parameters["country"] = canonical_country_code(country_scope)
            await db.execute(text("""
                INSERT INTO disease_learning_suggestions
                    (country_code, local_name, occurrence_count, first_seen_at, last_seen_at)
                VALUES (:country, :name, 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                ON CONFLICT (country_code, local_name) DO UPDATE SET
                    occurrence_count = disease_learning_suggestions.occurrence_count + 1,
                    last_seen_at = CURRENT_TIMESTAMP
            """), parameters)
        else:
            raise ValueError(f"Unknown mapping effect: {effect['kind']}")
