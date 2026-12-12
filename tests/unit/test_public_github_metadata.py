"""The public branch stays live across shared GitHub REST quota exhaustion."""
import json
from types import SimpleNamespace

import pytest
import requests

from src.data.crawlers import github_public
from src.data.crawlers.request_cooldown import SourceRequestDeferred


def test_revision_checks_survive_shared_rest_limit_and_refresh_when_it_resets(tmp_path, monkeypatch):
    monkeypatch.setattr(github_public, "CACHE", tmp_path)
    clock = [1000]
    monkeypatch.setattr(github_public.time, "time", lambda: clock[0])
    first, second = "a" * 40, "b" * 40
    trees = {first: "c" * 40, second: "d" * 40}
    current, limited, calls = [first], [False], []

    def get(url, *, allow_redirects):
        assert allow_redirects is False
        calls.append(url)
        if "/info/refs" in url:
            data = b"001e# service=git-upload-pack\n0000003d" + current[0].encode() + b" refs/heads/main\n0000"
        elif limited[0]:
            response = requests.Response()
            response.status_code = 403
            response.headers.update({"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1120"})
            response._content = b'{"message":"API rate limit exceeded"}'
            response.raise_for_status()
        elif "/commits/" in url:
            sha = url.split("/")[-1]
            data = json.dumps({"sha": sha, "commit": {"tree": {"sha": trees[sha]}}}).encode()
        else:
            sha = url.split("/")[-1].split("?")[0]
            data = json.dumps({"sha": sha, "truncated": False, "tree": []}).encode()
        return SimpleNamespace(content=data, is_redirect=False, headers={})

    crawler = SimpleNamespace(get=get)
    thailand, iceland = sorted(github_public.REPOSITORIES, reverse=True)
    snap = github_public.repository_snapshot(crawler, thailand, tmp_path / "th")
    assert len(calls) == 3
    limited[0] = True
    assert github_public.repository_snapshot(crawler, thailand, tmp_path / "th") == snap
    assert len(calls) == 4 and "/info/refs" in calls[-1]
    current[0] = second
    with pytest.raises(requests.HTTPError):
        github_public.repository_snapshot(crawler, thailand, tmp_path / "th")
    with pytest.raises(SourceRequestDeferred) as blocked:
        github_public.repository_snapshot(crawler, iceland, tmp_path / "is")
    assert blocked.value.retry_at == 1120
    assert len(calls) == 7 and "/info/refs" in calls[-1]
    clock[0], limited[0] = 1121, False
    _, head, _, tree = github_public.repository_snapshot(crawler, thailand, tmp_path / "th")
    assert json.loads(head)["sha"] == second and json.loads(tree)["sha"] == trees[second]


def test_incomplete_ref_listing_cannot_reuse_previous_revision():
    get = lambda *a, **kw: SimpleNamespace(content=b"001e# service=git-upload-pack\n0000003dabc", is_redirect=False, headers={})
    with pytest.raises(ValueError, match="Incomplete"):
        github_public.main_commit(SimpleNamespace(get=get), "xmusphlkg/ID_TH")


def test_concurrent_repositories_do_not_double_spend_last_rest_request(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    monkeypatch.setattr(github_public, "CACHE", tmp_path)
    started, release = Event(), Event()
    calls = []

    def get(url, **kwargs):
        calls.append(url)
        started.set()
        assert release.wait(3)
        return SimpleNamespace(is_redirect=False, headers={"X-RateLimit-Remaining": "0", "Retry-After": "60"})

    urls = [f"{github_public.API}/repos/{repo}/commits/main" for repo in sorted(github_public.REPOSITORIES)]
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(github_public.api_get, SimpleNamespace(get=get), urls[0])
        assert started.wait(3)
        second = pool.submit(github_public.api_get, SimpleNamespace(get=get), urls[1])
        release.set()
        first.result(timeout=3)
        with pytest.raises(SourceRequestDeferred):
            second.result(timeout=3)
    assert calls == [urls[0]]


def test_public_git_transport_uses_no_netrc_or_redirects(monkeypatch):
    session = requests.Session()
    github_public.configure_session(session)
    monkeypatch.setattr(requests.sessions, "get_netrc_auth", lambda url: pytest.fail("personal credentials consulted"))
    req = session.prepare_request(requests.Request("GET", "https://github.com/xmusphlkg/ID_TH.git/info/refs"))
    assert "Authorization" not in req.headers
    with pytest.raises(ValueError, match="Unexpected"):
        github_public.public_get(SimpleNamespace(), "https://outside.example/somewhere")
    with pytest.raises(ValueError, match="Unknown"):
        github_public.main_commit(SimpleNamespace(), "outside/other")


def test_inaccessible_public_repo_raises_clear_http_error():
    resp = requests.Response()
    resp.status_code = 401
    err = requests.HTTPError("401 Client Error: Unauthorized", response=resp)

    def get(url, **kwargs):
        raise err

    with pytest.raises(requests.HTTPError, match="inaccessible \\(HTTP 401"):
        github_public.main_commit(SimpleNamespace(get=get), "xmusphlkg/ID_TH")
