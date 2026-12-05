"""Discover and replay only officially catalogued PHAC respiratory snapshots."""
from datetime import date
import json
import re
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from src.data.crawlers.ca_respiratory_weekly import parse_csv
from src.services.ingestion.artifacts import read_artifact

ORIGIN = "https://health-infobase.canada.ca"
ARCHIVE_URL = ORIGIN + "/respiratory-virus-surveillance/archive/"
CATALOG_URL = ORIGIN + "/src/data/covidLive/ArchiveDataNew.json"


def reports(payload):
    items = json.loads(payload)
    if not isinstance(items, list):
        raise ValueError("PHAC archive catalogue is not a list")
    selected = {}
    for item in items:
        if item.get("lang") != "en" or item.get("prod") not in {"RVDSS", "CRVSR"}:
            continue
        published = date.fromisoformat(item["date"]).isoformat()
        product = "crvsr" if item["prod"] == "CRVSR" else "respiratory-virus-detections"
        if item["path"] != f"/{product}/{published}/" or published in selected:
            raise ValueError("PHAC archive catalogue has an ambiguous report path")
        selected[published] = ARCHIVE_URL.rstrip("/") + item["path"] + "index.html"
    if not selected:
        raise ValueError("PHAC archive lists no reviewed respiratory reports")
    return selected


def script_url(page, page_url, published):
    soup = BeautifulSoup(page, "html.parser")
    pattern = re.compile(re.escape(ORIGIN) + r"/src/js/respiratory-virus-(?:surveillance|detections)/archive/"
                         + re.escape(published) + r"/(?:rvdss-figure1|figure1)\.js")
    found = {urljoin(page_url, script["src"]) for script in soup.find_all("script", src=True)}
    matches = [url for url in found if pattern.fullmatch(url)]
    if len(matches) != 1:
        raise ValueError("PHAC archived report lacks a unique versioned data script")
    return matches[0]


def laboratory_url(page, page_url):
    soup = BeautifulSoup(page, "html.parser")
    expected = urljoin(page_url, "laboratory.html")
    links = {urljoin(page_url, a["href"]) for a in soup.find_all("a", href=True)}
    if expected not in links:
        raise ValueError("PHAC archive has no linked laboratory-data tab")
    return expected


def csv_url(script, published):
    active = "\n".join(line for line in script.decode("utf-8-sig").splitlines()
                       if not line.lstrip().startswith("//"))
    path = f"/src/data/respiratory-virus-detections/archive/{published}/RVD_WeeklyData.csv"
    pattern = r"d3\.csv\(\s*(['\"])" + re.escape(path) + r"\1\s*\)"
    if len(re.findall(pattern, active)) != 1:
        raise ValueError("PHAC archived script no longer binds its versioned weekly CSV")
    return ORIGIN + path


def organize(artifacts, *, as_of):
    by_endpoint = {}
    for item in artifacts:
        key = (item.metadata_["endpoint"], item.metadata_.get("archive_date"))
        if key in by_endpoint:
            raise ValueError("Duplicate PHAC archive artifact")
        by_endpoint[key] = item
    listing = by_endpoint.pop(("phac_archive_listing", None))
    catalog = by_endpoint.pop(("phac_archive_catalog", None))
    if listing.source_url != ARCHIVE_URL or catalog.source_url != CATALOG_URL:
        raise ValueError("PHAC archive index URL changed")
    if b"/src/data/covidLive/ArchiveDataNew.json" not in read_artifact(listing):
        raise ValueError("PHAC archive page no longer binds its catalogue")
    indexed = reports(read_artifact(catalog))
    batches, audits = [], []
    for published, page_url in sorted(indexed.items()):
        if published > as_of.isoformat():
            raise ValueError("PHAC archive publication is in the future")
        page = by_endpoint.pop(("phac_archive_page", published))
        script = by_endpoint.pop(("phac_archive_script", published))
        data = by_endpoint.pop(("phac_archive_csv", published))
        bound_page = page
        lab = by_endpoint.pop(("phac_archive_lab_page", published), None)
        if lab is not None:
            if lab.source_url != laboratory_url(read_artifact(page), page_url):
                raise ValueError("PHAC archived laboratory tab URL changed")
            bound_page = lab
        if (page.source_url != page_url or script.source_url != script_url(read_artifact(bound_page), bound_page.source_url, published)
                or data.source_url != csv_url(read_artifact(script), published)):
            raise ValueError("PHAC archive capture does not match the official versioned binding")
        rows, audit = parse_csv(read_artifact(data), as_of=date.fromisoformat(published), provenance={
            "RawSHA256": data.sha256, "DownloadURL": data.source_url,
            "RetrievedAt": data.metadata_["retrieved_at"], "ArchivedReportDate": published,
        })
        batches.append((published, rows))
        audits.append({"published": published, "source_url": data.source_url, **audit})
    if by_endpoint:
        raise ValueError("Unexpected PHAC archive artifacts")
    return batches, audits
