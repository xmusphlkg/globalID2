"""Capture the official PHAC report bindings and replay its national onset curve."""
import asyncio
from datetime import datetime, timezone
import re
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from src.data.crawlers.ca_measles_weekly import (
    DATA_URL, DEFAULT_SCOPE, LANDING_URL, METADATA_URL, SCRIPT_URL, parse_weekly,
)
from src.data.crawlers.ca_respiratory_weekly import CARespiratoryWeeklyCrawler
from src.services.ingestion.artifacts import read_artifact


ENDPOINTS = {
    "report": LANDING_URL,
    "loader": SCRIPT_URL,
    "metadata": METADATA_URL,
    "curve": DATA_URL,
    "metadata_after_curve": METADATA_URL,
}


async def collect(writer, *, source=DEFAULT_SCOPE, crawler_type=CARespiratoryWeeklyCrawler, **options):
    if source != DEFAULT_SCOPE:
        raise ValueError(f"Unknown PHAC measles source {source}")
    # Both PHAC products use the same Health Infobase HTTP transport.
    crawler = crawler_type()
    retrieved_at = datetime.now(timezone.utc).isoformat()
    try:
        for endpoint, url in ENDPOINTS.items():
            response = await asyncio.to_thread(crawler.get, url, allow_redirects=False)
            if response.status_code != 200 or response.url != url:
                raise ValueError(f"Unexpected PHAC {endpoint} response at {url}")
            kind = {"report": "html_report", "loader": "source_script"}.get(endpoint, "historical_csv")
            await writer.write(response.content, source_url=url, kind=kind,
                               metadata={"endpoint": endpoint, "retrieved_at": retrieved_at})
        return writer.artifacts
    finally:
        crawler.session.close()


def organize(artifacts, *, updater, source=DEFAULT_SCOPE, **options):
    captures = {a.metadata_["endpoint"]: a for a in artifacts}
    if len(artifacts) != len(ENDPOINTS) or captures.keys() != ENDPOINTS.keys():
        raise ValueError("Incomplete or duplicated PHAC measles capture")
    if any(a.source_url != ENDPOINTS[key] for key, a in captures.items()):
        raise ValueError("PHAC measles artifact does not match its official URL")
    timestamps = {a.metadata_["retrieved_at"] for a in artifacts}
    if len(timestamps) != 1:
        raise ValueError("PHAC measles artifacts are from different captures")
    retrieved = datetime.fromisoformat(timestamps.pop())
    bodies = {key: read_artifact(a) for key, a in captures.items()}
    if bodies["metadata"] != bodies["metadata_after_curve"]:
        raise ValueError("PHAC release changed while its onset curve was being downloaded")
    page = BeautifulSoup(bodies["report"], "html.parser")
    if SCRIPT_URL not in {urljoin(LANDING_URL, s["src"]) for s in page.find_all("script", src=True)}:
        raise ValueError("Official PHAC report no longer links the measles data loader")
    script = bodies["loader"].decode("utf-8-sig")
    for key, url in (("globalVariablesUrl", METADATA_URL), ("figure2aDataUrl", DATA_URL)):
        path = re.escape(urlsplit(url).path)
        if not re.search(rf"""{key}\s*:\s*getDomain\(\)\s*\+\s*(['"]){path}\1""", script):
            raise ValueError(f"Official PHAC loader binding changed for {key}")
    rows, audit = parse_weekly(bodies["curve"], bodies["metadata"])
    if audit["as_of"] > retrieved.date().isoformat():
        raise ValueError("PHAC report interval ends after retrieval")
    for row in rows:
        row.update(RawSHA256=captures["curve"].sha256, SourceMetadataSHA256=captures["metadata"].sha256,
                   RetrievedAt=retrieved.isoformat())
    audit["artifacts_sha256"] = {key: a.sha256 for key, a in captures.items()}
    return updater.prepare_rows(rows, source=source, source_audit=audit, **options)
