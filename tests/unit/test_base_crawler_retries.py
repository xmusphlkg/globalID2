"""Regression tests for BaseCrawler body-read retries and ReliefWeb transient empty pages."""
from unittest.mock import Mock

import pytest
import requests

from src.data.crawlers.base import BaseCrawler


class _DummyCrawler(BaseCrawler):
    async def crawl(self, **kwargs):
        return []

    def parse(self, response):
        return []


def test_base_crawler_retries_chunked_encoding_error(monkeypatch):
    crawler = _DummyCrawler(max_retries=3, delay=0)
    calls = []

    def fake_get(url, **kwargs):
        calls.append(url)
        if len(calls) < 2:
            raise requests.exceptions.ChunkedEncodingError("Response ended prematurely")
        resp = requests.Response()
        resp.status_code = 200
        resp.url = url
        resp._content = b"ok"
        return resp

    monkeypatch.setattr(crawler.session, "get", fake_get)
    monkeypatch.setattr("src.data.crawlers.base.time.sleep", lambda _s: None)
    try:
        resp = crawler.get("https://example.test/data")
        assert resp.content == b"ok"
        assert len(calls) == 2
    finally:
        crawler.session.close()


def test_reliefweb_retries_transient_empty_page_zero(monkeypatch):
    from types import SimpleNamespace
    from src.services.global_sources import reliefweb

    empty = SimpleNamespace(text="<html><body><div>temporary empty</div></body></html>")
    valid = SimpleNamespace(
        text=(
            '<html><body><article class="rw-river-article--report" data-id="12345">'
            '<div class="tag-value--source"><a href="/organization/paho">PAHO</a></div>'
            '<h3 class="rw-river-article__title" lang="en">'
            '<a href="/report/world/epidemiological-alert-measles-10-december-2026">'
            'Epidemiological Alert: Measles - 10 December 2026</a></h3>'
            '<div class="tag-value--published"><time datetime="2026-12-10T00:00:00+00:00"></time></div>'
            '<div class="tag-value--posted"><time datetime="2026-12-10T00:00:00+00:00"></time></div>'
            '</article></body></html>'
        )
    )
    fetch_mock = Mock(side_effect=[empty, valid])
    monkeypatch.setattr(reliefweb, "fetch", fetch_mock)
    monkeypatch.setattr(reliefweb.time, "sleep", lambda _s: None)

    items = reliefweb.fetch_items(source_id="paho_alerts", since="2026-12-01")
    assert len(items) == 1
    assert fetch_mock.call_count == 2
