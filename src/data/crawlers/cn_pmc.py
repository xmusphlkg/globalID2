"""Collect openly licensed China CDC Weekly monthly tables from NCBI PMC."""
from __future__ import annotations

import re
from urllib.parse import urlencode

import requests
from lxml import etree

EUTILS = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/"
PMC_OPEN_DATA = "https://pmc-oa-opendata.s3.amazonaws.com/"
DOI = re.compile(r"10\.46234/ccdcw[0-9]{4}\.[0-9]+", re.I)
LICENSE = re.compile(r"https?://creativecommons\.org/licenses/by(?:-nc)?(?:-sa)?/[0-9]+\.[0-9]+/?")
LICENSE_REF = "{http://www.niso.org/schemas/ali/1.0/}license_ref"


def _text(element):
    return " ".join("".join(element.itertext()).split()) if element is not None else ""


def article_identifiers(result):
    if result.metadata.get("source") not in {"PubMed", "China CDC Weekly"}:
        return None, None
    identifiers = result.metadata.get("doi") or []
    if isinstance(identifiers, str):
        identifiers = [identifiers]
    dois = {item.removeprefix("doi:").lower() for item in identifiers
            if isinstance(item, str) and DOI.fullmatch(item.removeprefix("doi:"))}
    if len(dois) > 1:
        raise ValueError("Conflicting China CDC Weekly DOI identifiers")
    pmcid = str(result.metadata.get("pmcid") or "").removeprefix("PMC")
    return (pmcid if re.fullmatch(r"[1-9][0-9]+", pmcid) else None), next(iter(dois), None)


def monthly_table(payload, result, pmcid):
    root = etree.fromstring(payload, etree.XMLParser(resolve_entities=False, no_network=True))
    if root.tag == "article":
        article = root
    elif root.tag == "pmc-articleset" and len(root.findall("article")) == 1:
        article = root.find("article")
    else:
        raise ValueError("PMC must return exactly one article")
    if _text(article.find("front/journal-meta/journal-title-group/journal-title")) != "China CDC Weekly":
        raise ValueError("Unexpected PMC journal")
    meta = article.find("front/article-meta")
    known_pmcid, expected_doi = article_identifiers(result)
    if meta is None or not re.fullmatch(r"[1-9][0-9]+", pmcid) or known_pmcid and pmcid != known_pmcid:
        raise ValueError("PMC article identity mismatch")
    ids = {e.get("pub-id-type"): _text(e) for e in meta.findall("article-id")}
    if ids.get("pmcid", "").removeprefix("PMC") != pmcid:
        raise ValueError("PMC article identifier differs from the requested bulletin")
    if expected_doi:
        article_doi = ids.get("doi", "").lower()
        if article_doi:
            if article_doi != expected_doi:
                raise ValueError("PMC article DOI differs from the indexed report")
        elif not (
            result.date
            and result.date.year in {2019, 2020}
            and ids.get("pmid")
            and str(ids.get("publisher-id") or "").lower().startswith("ccdcw-")
        ):
            raise ValueError("PMC article DOI differs from the indexed report")
    else:
        # The 2019–20 reports carry a PMID and PMCID in both RSS and JATS,
        # although neither original supplies a DOI.
        identifiers = result.metadata.get("doi")
        if (not known_pmcid or not isinstance(identifiers, list) or not ids.get("pmid")
                or f"pmid:{ids['pmid']}" not in identifiers):
            raise ValueError("PMC report without an indexed DOI must match both RSS identifiers")
    title = _text(meta.find("title-group/article-title"))
    pattern = (r"Reported Cases and Deaths of National Notifiable Infectious Diseases\s*"
               r"[—–-]\s*China,?\s+" + result.date.strftime("%B") + r",?\s+" +
               result.date.strftime("%Y") + r"[\s.*†‡§]*")
    if not re.fullmatch(pattern, title, flags=re.I):
        raise ValueError("PMC title does not identify the expected national reporting month")
    licenses = meta.findall(f"permissions/license/{LICENSE_REF}[@specific-use='textmining']")
    if not any(LICENSE.fullmatch(_text(item)) for item in licenses):
        raise ValueError("PMC article lacks a supported text-mining license")
    matches = []
    for table in article.iterfind(".//table-wrap/table"):
        header = [_text(cell).casefold() for cell in table.findall("thead/tr/*")]
        if header not in (["disease", "cases", "deaths"], ["diseases", "cases", "deaths"]):
            continue
        rows = table.findall("tbody/tr")
        if not rows or any(len(row.findall("td")) != 3 for row in rows):
            raise ValueError("PMC monthly table has malformed disease rows")
        matches.append(table)
    if len(matches) != 1:
        raise ValueError("PMC article must contain a unique disease/cases/deaths table")
    return etree.tostring(matches[0], encoding="unicode", method="html")


def _archive_article(crawler, pmcid):
    # The PMC Open Access Dataset exposes versioned originals. Discover the
    # latest XML version rather than assuming that an article is still at v1.
    prefix = "PMC" + pmcid + "."
    response = crawler.get(PMC_OPEN_DATA, params={"list-type": "2", "prefix": prefix})
    catalog = etree.fromstring(response.content, etree.XMLParser(resolve_entities=False, no_network=True))
    if catalog.findtext("{*}Name") != "pmc-oa-opendata" or catalog.findtext("{*}IsTruncated") != "false":
        raise ValueError("Incomplete PMC Open Data listing")
    versions = {}
    pattern = re.compile(re.escape(prefix) + r"([1-9][0-9]*)/(" + re.escape(prefix) + r"\1)\.xml")
    for item in catalog.findall("{*}Contents/{*}Key"):
        key = item.text or ""
        match = pattern.fullmatch(key)
        if match:
            versions[int(match.group(1))] = key
    if not versions:
        raise ValueError("PMC Open Data lists no XML original for the requested identifier")
    return crawler.get(PMC_OPEN_DATA + versions[max(versions)])


def fetch_monthly_article(crawler, result, *, prefer_archive=False):
    pmcid, doi = article_identifiers(result)
    if not result.date or not (pmcid or doi):
        return None
    if not pmcid:
        query = urlencode({"db": "pmc", "term": f'"{doi}"[DOI]', "retmode": "json", "retmax": 2})
        search = crawler.get(EUTILS + "esearch.fcgi?" + query).json()["esearchresult"]
        if str(search["count"]) == "0" and result.date.year in {2019, 2020}:
            # Early 2019-2020 China CDC Weekly PMC records omit DOI metadata
            # in JATS and esearch; fall back to an exact journal+month+year query.
            title_term = (
                '"China CDC Weekly"[Journal] AND '
                '"Reported Cases and Deaths of National Notifiable Infectious Diseases"[Title] AND '
                f'"{result.date.strftime("%B")}"[Title] AND "{result.date.strftime("%Y")}"[Title]'
            )
            title_query = urlencode({"db": "pmc", "term": title_term, "retmode": "json", "retmax": 2})
            search = crawler.get(EUTILS + "esearch.fcgi?" + title_query).json()["esearchresult"]
        if str(search["count"]) != "1" or len(search["idlist"]) != 1:
            raise ValueError("PMC DOI search must identify exactly one article")
        pmcid = str(search["idlist"][0])
        if not re.fullmatch(r"[1-9][0-9]+", pmcid):
            raise ValueError("Invalid identifier in PMC DOI result")
    url = EUTILS + "efetch.fcgi?" + urlencode({"db": "pmc", "id": pmcid, "retmode": "xml"})
    if prefer_archive:
        try:
            response = _archive_article(crawler, pmcid)
        except (ValueError, requests.RequestException):
            response = crawler.get(url)
    else:
        try:
            response = crawler.get(url)
        except requests.RequestException:
            response = _archive_article(crawler, pmcid)
    monthly_table(response.content, result, pmcid)
    return response.content, response.url, pmcid
