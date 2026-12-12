from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from src.data.crawlers.base import CrawlerResult
from src.data.crawlers.cn_pmc import EUTILS, PMC_OPEN_DATA, fetch_monthly_article, monthly_table
from src.services.ingestion.countries import cn

XML = b"""<pmc-articleset><article><front><journal-meta><journal-title-group>
<journal-title>China CDC Weekly</journal-title></journal-title-group></journal-meta>
<article-meta><article-id pub-id-type="pmcid">PMC11255609</article-id>
<article-id pub-id-type="doi">10.46234/ccdcw2024.157</article-id>
<title-group><article-title>Reported Cases and Deaths of National Notifiable Infectious Diseases - China, May 2024</article-title></title-group>
<permissions><license><ali:license_ref xmlns:ali="http://www.niso.org/schemas/ali/1.0/" specific-use="textmining">https://creativecommons.org/licenses/by-nc-sa/4.0/</ali:license_ref></license></permissions></article-meta></front>
<body><table-wrap><table><thead><tr><td>Diseases</td><td>Cases</td><td>Deaths</td></tr></thead><tbody><tr><td>Plague</td><td>0</td><td>0</td></tr></tbody></table></table-wrap></body>
</article></pmc-articleset>"""


@pytest.fixture
def report():
    return CrawlerResult(
        title="Reported Cases and Deaths of National Notifiable Infectious Diseases - China, May 2024",
        url="https://pmc.ncbi.nlm.nih.gov/articles/PMC11255609/", date=datetime(2024, 5, 1),
        year_month="2024 May", content="<title>Checking your browser - reCAPTCHA</title>",
        metadata={"source": "PubMed", "pmcid": "11255609", "doi": ["pmc:PMC11255609", "doi:10.46234/ccdcw2024.157"]},
    )


@pytest.mark.parametrize(("before", "after"), [
    (b"PMC11255609", b"PMC9999"), (b".157", b".111"), (b"May 2024", b"June 2024"),
    (b'="textmining"', b'="other"'), (b"Deaths</td>", b"Rate</td>"),
])
def test_reject_mismatched_open_article(report, before, after):
    with pytest.raises(ValueError):
        monthly_table(XML.replace(before, after), report, "11255609")


def test_doi_only_uses_unique_pmc_search_result(report):
    report.metadata = {"source": "China CDC Weekly", "doi": "10.46234/ccdcw2024.157"}
    search = Mock()
    search.json.return_value = {"esearchresult": {"count": "1", "idlist": ["11255609"]}}
    response = SimpleNamespace(content=XML, url=EUTILS + "efetch.fcgi?db=pmc&id=11255609&retmode=xml")
    crawler = Mock()
    crawler.get.side_effect = [search, response]
    assert fetch_monthly_article(crawler, report) == (XML, response.url, "11255609")
    assert 'term=%2210.46234%2Fccdcw2024.157%22%5BDOI%5D' in crawler.get.call_args_list[0].args[0]


async def test_collect_keeps_challenge_and_replays_open_article(report, monkeypatch):
    crawler = Mock()
    crawler.fetch_list = AsyncMock(return_value=[report])
    crawler._select_preferred_period_results.side_effect = lambda rows: rows
    url = EUTILS + "efetch.fcgi?db=pmc&id=11255609&retmode=xml"
    crawler.get.return_value = SimpleNamespace(content=XML, url=url)
    writer = SimpleNamespace(task_uuid="test", attempt=1, artifacts=[])

    async def write(payload, *, metadata, **kwargs):
        artifact = SimpleNamespace(payload=payload, metadata_=metadata, **kwargs)
        writer.artifacts.append(artifact)
        return artifact

    writer.write = write
    monkeypatch.setattr(cn.task_manager, "is_cancel_requested", AsyncMock(return_value=False))
    saved, failed = await cn.collect(writer, crawler=crawler, source="pubmed", force=True, fill_missing=False)
    assert failed == 0
    assert [a.kind for a in writer.artifacts] == ["blocked_html_report", "pmc_monthly_xml"]
    assert saved[0].source_url == url and saved[0].payload == XML
    monkeypatch.setattr(cn, "read_artifact", lambda artifact: artifact.payload)
    processor = SimpleNamespace(organize_report=AsyncMock(return_value=["row"]))
    reports, failed = await cn.organize(saved, processor=processor)
    assert failed == 0 and len(reports) == 1
    assert "Plague" in reports[0][0].content
    assert reports[0][0].url == report.url
    crawler.get.assert_called_once_with(url)


async def test_reporting_month_recovery_only_collects_requested_reports(report, monkeypatch):
    other = CrawlerResult(title="other", date=datetime(2024, 6, 1), content="<table></table>")
    report.content = "<table></table>"
    report.metadata = {"source": "Gov Data"}
    crawler = Mock()
    crawler.fetch_list = AsyncMock(return_value=[other, report])
    crawler._select_preferred_period_results.side_effect = lambda rows: rows
    writer = SimpleNamespace(task_uuid="test", attempt=1, artifacts=[], write=AsyncMock())
    monkeypatch.setattr(cn.task_manager, "is_cancel_requested", AsyncMock(return_value=False))
    artifacts, failed = await cn.collect(writer, crawler=crawler, source="pubmed", force=False,
                                         fill_missing=False, reporting_months=["2024-05", "2024-04"])
    assert len(artifacts) == 1 and failed == 1
    assert writer.write.await_args.kwargs["metadata"]["year_month"] == "2024 May"
    crawler.get.assert_not_called()


async def test_targeted_pubmed_recovery_reads_only_official_api(report, monkeypatch):
    crawler = Mock()
    crawler.fetch_list = AsyncMock(return_value=[report])
    crawler._select_preferred_period_results.side_effect = lambda rows: rows
    url = PMC_OPEN_DATA + "PMC11255609.2/PMC11255609.2.xml"
    catalog = b"""<ListBucketResult><Name>pmc-oa-opendata</Name><IsTruncated>false</IsTruncated>
        <Contents><Key>PMC11255609.1/PMC11255609.1.xml</Key></Contents>
        <Contents><Key>PMC11255609.2/PMC11255609.2.xml</Key></Contents>
        <Contents><Key>PMC11255609.3/PMC003333.3.xml</Key></Contents></ListBucketResult>"""
    crawler.get.side_effect = [SimpleNamespace(content=catalog), SimpleNamespace(content=XML, url=url)]
    writer = SimpleNamespace(task_uuid="test", attempt=1, artifacts=[], write=AsyncMock())
    monkeypatch.setattr(cn.task_manager, "is_cancel_requested", AsyncMock(return_value=False))
    artifacts, failed = await cn.collect(writer, crawler=crawler, source="pubmed", force=False,
                                         fill_missing=False, reporting_months=["2024-05"])
    assert len(artifacts) == 1 and failed == 0
    assert writer.write.await_args.kwargs["kind"] == "pmc_monthly_xml"
    assert writer.write.await_args.kwargs["source_url"] == url
    assert crawler.get.call_args_list[-1].args == (url,)


def test_official_rss_pmcid_only_enriches_identical_publisher_doi(report):
    from src.data.crawlers.cn import ChinaCDCCrawler
    publisher = CrawlerResult(title=report.title, year_month=report.year_month,
                              metadata={"source": "China CDC Weekly", "doi": "10.46234/ccdcw2024.158"})
    assert ChinaCDCCrawler._select_preferred_period_results([report, publisher]) == [publisher]
    assert "pmcid" not in publisher.metadata
    publisher.metadata["doi"] = "10.46234/ccdcw2024.157"
    assert ChinaCDCCrawler._select_preferred_period_results([publisher, report]) == [publisher]
    assert publisher.metadata["pmcid"] == "11255609"


def test_historical_report_without_doi_requires_matching_pmid_and_pmcid(report):
    report.metadata["doi"] = ["pmid:39035875", "pmc:PMC11255609"]
    payload = XML.replace(b'<article-id pub-id-type="doi">10.46234/ccdcw2024.157</article-id>',
                          b'<article-id pub-id-type="pmid">39035875</article-id>')
    assert "Plague" in monthly_table(payload, report, "11255609")
    with pytest.raises(ValueError, match="both RSS identifiers"):
        monthly_table(payload.replace(b"39035875", b"39035876"), report, "11255609")


def test_national_series_matches_trailing_footnote_without_changing_source_label():
    from src.data.storage.series_observation_store import SeriesObservationStore
    store = SeriesObservationStore()
    resolved = store._resolve_series(country_code="CN", source_id="SRC_CN_CDC", local_code=None,
                                     local_label="Acquired immune deficiency syndrome*")
    assert [s["id"] for s in resolved] == ["SER_CN_AIDS"]


def test_cn_count_validation_preserves_valid_thousands_groups():
    import pandas as pd
    from src.data.processors.cn import DataProcessor
    frame = pd.DataFrame({
        "Date": [datetime(2024, 5, 1)] * 3, "YearMonth": ["2024 May"] * 3,
        "Diseases": ["A", "B", "C"], "Cases": ["58,717", "12,34", "0"],
        "Deaths": ["1,201", None, "0"],
    })
    assert DataProcessor()._validate_data(frame)
    assert frame.Cases.iloc[0] == 58717 and frame.Deaths.iloc[0] == 1201
    assert frame.index.tolist() == [0, 2]
    assert frame.attrs["malformed_count_cells"] == [{"label": "B", "field": "Cases", "printed": "12,34"}]
    assert frame.loc[2, "Cases"] == 0 and frame.loc[2, "Deaths"] == 0


@pytest.mark.parametrize("government_response,chosen", [
    ("valid", "Gov Data"), ("unavailable", "China CDC Weekly"), ("wrong_month", "China CDC Weekly"),
])
async def test_all_channels_uses_one_verified_report_per_month(government_response, chosen, monkeypatch):
    from src.data.crawlers.cn import ChinaCDCCrawler

    title = "2024年5月全国法定传染病疫情概况"
    table = "<table><tr><td>病名</td><td>发病数</td><td>死亡数*</td></tr><tr><td>梅毒</td><td>60962</td><td>7</td></tr></table>"
    gov_url = "https://www.ndcpa.gov.cn/may.html"
    gov = CrawlerResult(title=title, url=gov_url, date=datetime(2024, 5, 1), year_month="2024 May",
                        metadata={"source": "Gov Data", "language": "zh"})
    publisher = CrawlerResult(title="Monthly report", url="https://weekly.chinacdc.cn/en/may",
                              date=gov.date, year_month=gov.year_month, metadata={"source": "China CDC Weekly"})
    if government_response == "wrong_month":
        title = title.replace("5月", "4月")
    responses = {gov_url: f"<title>{title}</title>{table}", publisher.url: "<table><tr><td>Diseases</td><td>Cases</td><td>Deaths</td></tr><tr><td>Syphilis</td><td>60962</td><td>7</td></tr></table>"}

    def fetch(url):
        if url == gov_url and government_response == "unavailable":
            raise cn.requests.Timeout("temporary upstream timeout")
        return SimpleNamespace(content=responses[url].encode(), encoding="utf-8")

    crawler = ChinaCDCCrawler()
    monkeypatch.setattr(crawler, "crawl_cdc_weekly", lambda: [publisher])
    monkeypatch.setattr(crawler, "crawl_gov", lambda: [gov])
    monkeypatch.setattr(crawler, "crawl_pubmed_rss", lambda: [])
    monkeypatch.setattr(crawler, "get", Mock(side_effect=fetch))
    monkeypatch.setattr(cn.task_manager, "is_cancel_requested", AsyncMock(return_value=False))
    writer = SimpleNamespace(task_uuid="test", attempt=1, artifacts=[])

    async def write(payload, *, metadata, kind, source_url):
        artifact = SimpleNamespace(payload=payload, metadata_=metadata, kind=kind, source_url=source_url)
        writer.artifacts.append(artifact)
        return artifact

    writer.write = write
    saved, failed = await cn.collect(writer, crawler=crawler, source="all", force=True, fill_missing=False)
    assert failed == 0
    assert [a.metadata_["metadata"]["source"] for a in saved] == [chosen]
    assert crawler.get.call_count == (1 if chosen == "Gov Data" else 2)
    if government_response == "wrong_month":
        assert writer.artifacts[0].kind == "unavailable_report"


def test_government_index_paginates_and_excludes_annual_reports(monkeypatch):
    import json
    from src.data.crawlers.cn import ChinaCDCCrawler

    def reply(page, titles):
        items = [{"source": {"title": title, "urls": json.dumps({"common": f"/{i}"})}} for i, title in enumerate(titles)]
        return Mock(json=Mock(return_value={"data": {"page": page, "rows": 2, "total": 4, "results": items}}))

    crawler = ChinaCDCCrawler()
    monkeypatch.setattr(crawler, "post", Mock(side_effect=[
        reply(1, ["2024年9月全国传染病疫情概况", "2024年全国法定传染病疫情概况"]),
        reply(2, ["2024年5月全国法定传染病疫情概况", "2023年10月全国法定传染病疫情概况"]),
    ]))
    assert [r.year_month for r in crawler.crawl_gov()] == ["2024 September", "2024 May", "2023 October"]
    assert [c.kwargs["data"]["current"] for c in crawler.post.call_args_list] == ["1", "2"]


def test_new_chinese_national_total_label_stays_distinct_from_subtotals():
    from src.data.parsers.html_parser import HTMLTableParser
    from src.data.storage.series_observation_store import SeriesObservationStore
    source = """<title>2026年10月全国传染病疫情概况</title><table>
    <tr><td>病名</td><td>发病数</td><td>死亡数1</td></tr>
    <tr><td>甲乙丙类传染病合计</td><td>1337597</td><td>2037</td></tr>
    <tr><td>甲乙类传染病合计</td><td>303397</td><td>2036</td></tr>
    <tr><td>梅毒</td><td>1</td><td>0</td></tr></table>"""
    frame = HTMLTableParser().parse(source, source="Gov Data", language="zh", date=datetime(2026, 10, 1)).data
    assert frame.RawDiseaseLabel.tolist() == ["甲乙丙类传染病合计", "梅毒"]
    assert frame.DiseasesCN.tolist() == ["合计", "梅毒"]
    series = SeriesObservationStore()._resolve_series(country_code="CN", source_id="SRC_CN_CDC",
        local_code=None, local_label=frame.RawDiseaseLabel.iloc[0])
    assert [row["id"] for row in series] == ["SER_CN_REPORTED_NOTIFIABLE_TOTAL_MONTHLY"]


def test_early_2020_doi_absent_pmc_record_recovers_via_exact_journal_title():
    report_2020 = CrawlerResult(
        title="Reported Cases and Deaths of National Notifiable Infectious Diseases — China, January, 2020",
        url="https://weekly.chinacdc.cn/en/article/doi/10.46234/ccdcw2020.043",
        date=datetime(2020, 1, 1),
        year_month="2020 January",
        metadata={"source": "China CDC Weekly", "doi": "10.46234/ccdcw2020.043"},
    )
    xml_2020 = (
        XML.replace(b"PMC11255609", b"PMC8393062")
        .replace(
            b'<article-id pub-id-type="doi">10.46234/ccdcw2024.157</article-id>',
            b'<article-id pub-id-type="pmid">34594616</article-id>'
            b'<article-id pub-id-type="publisher-id">ccdcw-2-10-164</article-id>',
        )
        .replace(b"China, May 2024", b"China, January, 2020")
    )
    doi_miss = Mock()
    doi_miss.json.return_value = {"esearchresult": {"count": "0", "idlist": []}}
    title_hit = Mock()
    title_hit.json.return_value = {"esearchresult": {"count": "1", "idlist": ["8393062"]}}
    response = SimpleNamespace(content=xml_2020, url=EUTILS + "efetch.fcgi?db=pmc&id=8393062&retmode=xml")
    crawler = Mock()
    crawler.get.side_effect = [doi_miss, title_hit, response]
    assert fetch_monthly_article(crawler, report_2020) == (xml_2020, response.url, "8393062")
    assert "January" in crawler.get.call_args_list[1].args[0]
    assert "2020" in crawler.get.call_args_list[1].args[0]

    # A 2024 article lacking a PMC DOI must still be rejected.
    report_2024 = CrawlerResult(
        title="Reported Cases and Deaths of National Notifiable Infectious Diseases - China, May 2024",
        url="https://weekly.chinacdc.cn/en/article/doi/10.46234/ccdcw2024.157",
        date=datetime(2024, 5, 1),
        year_month="2024 May",
        metadata={"source": "China CDC Weekly", "doi": "10.46234/ccdcw2024.157"},
    )
    xml_2024_no_doi = XML.replace(
        b'<article-id pub-id-type="doi">10.46234/ccdcw2024.157</article-id>',
        b'<article-id pub-id-type="pmid">39035875</article-id>'
        b'<article-id pub-id-type="publisher-id">ccdcw-6-20-1</article-id>',
    )
    with pytest.raises(ValueError, match="DOI"):
        monthly_table(xml_2024_no_doi, report_2024, "11255609")
