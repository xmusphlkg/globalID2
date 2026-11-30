"""Discover CDC weekly revisions independently of case reporting dates."""
import hashlib
import json
from collections import defaultdict
from datetime import date
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from sqlalchemy import and_, or_, select

from src.data.crawlers.us import DEFAULT_CSV_API_URL, NNDSS_ARCHIVE_YEARS
from src.domain.collection import RunStage, SourceArtifact

# Each regular crawl also reconciles up to four previously published weeks.
HISTORICAL_WEEKS_PER_RUN = 4


async def last_revision_check(db, country_code):
    paths = {f"data/raw/{scope.lower()}/" for scope in {country_code, "US"}}
    statement = (
        select(SourceArtifact.metadata_)
        .join(RunStage, and_(
            RunStage.task_uuid == SourceArtifact.task_uuid,
            RunStage.attempt == SourceArtifact.attempt,
            RunStage.stage == "store",
            RunStage.status == "completed",
            RunStage.metrics["process"].as_boolean().is_(True),
        ))
        .where(
            SourceArtifact.kind == "nndss_revision_index",
            or_(*(SourceArtifact.relative_path.startswith(prefix) for prefix in paths)),
        )
        .order_by(SourceArtifact.created_at.desc(), SourceArtifact.id.desc()).limit(1)
    )
    return (await db.execute(statement)).scalar_one_or_none() or {}


def index_url():
    parts = urlsplit(DEFAULT_CSV_API_URL)
    params = {
        "$select": "year,week,max(:updated_at) as revised_at,count(*) as row_count",
        "$where": dict(parse_qsl(parts.query))["$where"],
        "$group": "year,week",
        "$limit": 50000,
    }
    return urlunsplit((parts.scheme, parts.netloc, parts.path.replace(".csv", ".json"),
                       urlencode(params), ""))


def select_periods(index, previous, recent_start):
    """An index entry is acknowledged only after its rows reach storage."""
    current = {}
    for row in index:
        key = (int(row["year"]), int(row["week"]))
        if not (1 <= key[1] <= 53 and row.get("revised_at") and int(row["row_count"]) > 0):
            raise ValueError(f"Invalid CDC weekly revision index entry {key}")
        current[key] = [row["revised_at"], int(row["row_count"])]
    if not current:
        raise ValueError("Empty CDC weekly revision index")
    known = dict(previous.get("weeks", {}))
    revised = []
    uncovered = []
    changed_recent = []
    for key, revision in current.items():
        token = "%04d-W%02d" % key
        if recent_start is None or key >= recent_start:
            if known.get(token) != revision:
                changed_recent.append(key)
            known[token] = revision
        elif token not in known:
            uncovered.append(key)
        elif known[token] != revision:
            revised.append(key)
    # Prioritize the oldest acknowledged source update. While a first sweep
    # is pending it also gets a slot, even if busy weeks keep changing.
    revised.sort(key=lambda key: (known["%04d-W%02d" % key][0], key))
    historical = revised[:HISTORICAL_WEEKS_PER_RUN - bool(uncovered)]
    uncovered.sort(reverse=True)
    historical.extend(uncovered[:HISTORICAL_WEEKS_PER_RUN - len(historical)])
    for key in historical:
        known["%04d-W%02d" % key] = current[key]
    # The latest week supplies resident and TOTAL rows to the ordinary
    # national organizer even when only one old state cell changed.
    fetch_from = None if recent_start is None else min(changed_recent, default=max(current))
    expected = {key: rev[1] for key, rev in current.items()
                if fetch_from is None or key >= fetch_from or key in historical}
    return historical, expected, known, fetch_from


def period_filter(weeks):
    grouped = defaultdict(list)
    for year, week in weeks:
        grouped[int(year)].append(str(int(week)))
    return [f"(year::number = {year} AND week::number in ({','.join(values)}))"
            for year, values in grouped.items()]


def next_archive(previous, today: date):
    """Check one archive catalog per day, rotating across all archived years."""
    checked = previous.get("archives", {})
    last_checks = {year: checked.get(str(year), {}).get("checked", "") for year in NNDSS_ARCHIVE_YEARS}
    if max(last_checks.values()) >= today.isoformat():
        return None
    return min(last_checks, key=last_checks.get)


def resource_revision(resource):
    revision = [resource.get(key) for key in ("updatedAt", "rowsUpdatedAt", "data_updated_at", "metadata_updated_at")]
    if any(revision):
        signature = [revision, resource.get("columns_field_name"), resource.get("columns_name")]
        return hashlib.sha256(json.dumps(signature, sort_keys=True).encode()).hexdigest()
    return None
