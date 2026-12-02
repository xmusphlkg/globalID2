"""Helpers for converting scoped country identifiers to country entities."""


def canonical_country_code(scope_code: str | None) -> str:
    """Return the country entity code represented by a mapping scope.

    Language-specific mapping scopes use ``COUNTRY_LANGUAGE`` identifiers such
    as ``CN_EN`` while foreign keys on country-owned records point to the
    canonical ``COUNTRY`` row.  Country and subdivision codes do not use an
    underscore, so splitting the first separator preserves those identifiers.
    """

    normalized = str(scope_code or "").strip().upper()
    return normalized.split("_", 1)[0] if normalized else normalized
