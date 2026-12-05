"""Persist PHAC landing page, data binding and CSV before offline organization."""
import asyncio
from datetime import datetime, timezone

from src.data.crawlers.ca_respiratory_weekly import (
    DEFAULT_SCOPE, LANDING_URL, SCRIPT_URL, DATA_URL, CARespiratoryWeeklyCrawler, parse_csv,
)
from src.data.processors.ca_respiratory_weekly import CARespiratoryWeeklyUpdater
from src.services.ingestion.artifacts import read_artifact
from src.services.ingestion.countries import ca_respiratory_archive as archive


async def collect(writer, *, source=DEFAULT_SCOPE, crawler_type=CARespiratoryWeeklyCrawler, **options):
    CARespiratoryWeeklyUpdater.normalize_source(source)
    crawler = crawler_type()
    retrieved = datetime.now(timezone.utc).isoformat()
    async def capture(endpoint, url, *, published=None):
        response = await asyncio.to_thread(crawler.get, url, allow_redirects=False)
        if response.status_code != 200 or response.url != url:
            raise ValueError(f"Unexpected PHAC response for {url}")
        await writer.write(response.content, source_url=url,
                           kind="historical_csv" if endpoint.endswith("csv") else "archive_json",
                           metadata={"endpoint": endpoint, "requested_url": url, "retrieved_at": retrieved,
                                     **({"archive_date": published} if published else {})})
        return response.content
    try:
        for endpoint, url in (("phac_landing", LANDING_URL), ("phac_script", SCRIPT_URL), ("phac_csv", DATA_URL)):
            await capture(endpoint, url)
        await capture("phac_archive_listing", archive.ARCHIVE_URL)
        catalog = await capture("phac_archive_catalog", archive.CATALOG_URL)
        for published, page_url in sorted(archive.reports(catalog).items()):
            page = await capture("phac_archive_page", page_url, published=published)
            try:
                script_url = archive.script_url(page, page_url, published)
            except ValueError:
                lab_url = archive.laboratory_url(page, page_url)
                lab = await capture("phac_archive_lab_page", lab_url, published=published)
                script_url = archive.script_url(lab, lab_url, published)
            script = await capture("phac_archive_script", script_url, published=published)
            await capture("phac_archive_csv", archive.csv_url(script, published), published=published)
        return writer.artifacts
    finally:
        crawler.session.close()


def organize(artifacts, *, updater, source=DEFAULT_SCOPE, **options):
    updater.normalize_source(source)
    captures = [a for a in artifacts if not a.metadata_.get("endpoint", "").startswith("phac_archive_")]
    expected = {"phac_landing": LANDING_URL, "phac_script": SCRIPT_URL, "phac_csv": DATA_URL}
    if len(captures) != 3 or {a.metadata_.get("endpoint") for a in captures} != set(expected):
        raise ValueError("PHAC source capture missing, duplicate or unexpected")
    if any(a.metadata_.get("requested_url") != expected[a.metadata_["endpoint"]] for a in captures):
        raise ValueError("PHAC captured endpoint differs from reviewed binding")
    dates = {a.metadata_["retrieved_at"] for a in artifacts}
    if len(dates) != 1:
        raise ValueError("PHAC source capture timestamps disagree")
    bodies = {a.metadata_["endpoint"]: read_artifact(a) for a in captures}
    if b"rvdss-figure1.js" not in bodies["phac_landing"] or b"RVD_WeeklyData.csv" not in bodies["phac_script"]:
        raise ValueError("PHAC page-to-script-to-CSV source binding changed")
    artifact = next(a for a in captures if a.metadata_["endpoint"] == "phac_csv")
    as_of = datetime.fromisoformat(dates.pop().replace("Z", "+00:00")).date()
    rows, audit = parse_csv(bodies["phac_csv"], as_of=as_of,
                            provenance={"RawSHA256": artifact.sha256, "DownloadURL": artifact.source_url,
                                        "RetrievedAt": artifact.metadata_["retrieved_at"]})
    archived = [a for a in artifacts if a.metadata_.get("endpoint", "").startswith("phac_archive_")]
    if archived:
        batches, audits = archive.organize(archived, as_of=as_of)
        selected = {}
        for published, batch in [*batches, (as_of.isoformat(), rows)]:
            for row in batch:
                key = (row["Date"], row["SourceDiseaseCode"], row["GeographyKey"], row["DefinitionVersion"])
                previous = selected.get(key)
                if previous is not None and previous[0] == published and previous[1]["Cases"] != row["Cases"]:
                    raise ValueError("Conflicting PHAC measurements in the same publication")
                if previous is None or published >= previous[0]:
                    selected[key] = published, row
        rows = [value[1] for _, value in sorted(selected.items())]
        audit.update(archive_reports=audits, archive_report_count=len(audits), observations=len(rows),
                     numeric_observations=sum(r["MissingValueStatus"] == "reported" for r in rows),
                     coverage_complete=True,
                     coverage_definition="Current national CSV and every respiratory snapshot in the official archive catalogue")
    result = updater.prepare_rows(rows, source=source, **options)
    result.source_audit.update(audit)
    return result
