"""Public Git branch discovery and shared, commit-pinned GitHub REST metadata."""
from __future__ import annotations

from email.utils import parsedate_to_datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import time
from urllib.parse import urlsplit

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from .request_cooldown import RequestFailureCooldown

REPOSITORIES = {"EU-ECDC/Respiratory_viruses_weekly_data", "xmusphlkg/ID_TH"}
API = "https://api.github.com"
CACHE = Path(__file__).resolve().parents[3] / "data/cache/public_github"


def configure_session(session):
    # Do not pick up personal .netrc credentials for these public sources.
    session.auth = lambda request: request
    # A rate-limit response is returned immediately to the persistent cooldown.
    session.mount(API + "/", HTTPAdapter(max_retries=Retry(
        total=2, backoff_factor=1, status_forcelist=[500, 502, 503, 504],
        respect_retry_after_header=False, allowed_methods={"GET"},
    )))


def public_get(crawler, url):
    target = urlsplit(url)
    if target.scheme != "https" or target.netloc not in {"github.com", "api.github.com", "raw.githubusercontent.com"}:
        raise ValueError("Unexpected public GitHub transport URL")
    response = crawler.get(url, allow_redirects=False)
    if response.is_redirect:
        raise ValueError("Unexpected redirect from public GitHub repository")
    return response


def main_commit(crawler, repository):
    """Read the exact main ref from Git's public smart-HTTP advertisement."""
    if repository not in REPOSITORIES:
        raise ValueError("Unknown public source repository")
    url = f"https://github.com/{repository}.git/info/refs?service=git-upload-pack"
    try:
        wire = public_get(crawler, url).content
    except requests.HTTPError as exc:
        status = getattr(exc.response, "status_code", None)
        if status in {401, 404}:
            raise requests.HTTPError(
                f"Public Git repository {repository} is inaccessible (HTTP {status}: private, renamed, or removed)",
                response=exc.response,
            ) from exc
        raise
    prefix = b"001e# service=git-upload-pack\n0000"
    if not wire.startswith(prefix):
        raise ValueError("Unexpected Git ref advertisement")
    position, matches = len(prefix), []
    while wire[position:] != b"0000":
        size_field = wire[position:position + 4]
        if not re.fullmatch(rb"[a-f0-9A-F]{4}", size_field):
            raise ValueError("Invalid public Git packet length")
        size = int(size_field, 16)
        if size <= 4 or position + size > len(wire):
            raise ValueError("Incomplete public Git ref advertisement")
        line = wire[position + 4:position + size].rstrip(b"\n").partition(b"\0")[0]
        match = re.fullmatch(rb"([a-f0-9]{40}) refs/heads/main", line)
        if match:
            matches.append(match[1].decode("ascii"))
        position += size
    if len(matches) != 1:
        raise ValueError("Public Git repository has no unambiguous main ref")
    return matches[0]


def api_get(crawler, url):
    if urlsplit(url).netloc != "api.github.com" or not any(
        url.startswith(f"{API}/repos/{repo}/") for repo in REPOSITORIES
    ):
        raise ValueError("Unexpected public GitHub API URL")
    cooldown = RequestFailureCooldown(CACHE / "quota", ttl_seconds=24 * 3600)
    # Coordinate independent repositories so a slower 403 cannot overwrite
    # another worker's reset or send duplicate requests during the cooldown.
    cooldown.directory.mkdir(parents=True, exist_ok=True)
    with (cooldown.directory / "api.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        cooldown.check(API)
        try:
            response = public_get(crawler, url)
        except requests.HTTPError as exc:
            response = exc.response
            if response is not None and response.status_code in {403, 429} and (
                response.status_code == 429 or response.headers.get("X-RateLimit-Remaining") == "0"
                or "Retry-After" in response.headers or "rate limit" in response.text.lower()
            ):
                _record_reset(cooldown, response.headers)
            raise
        if response.headers.get("X-RateLimit-Remaining") == "0":
            _record_reset(cooldown, response.headers)
        return response


def _record_reset(cooldown, headers):
    now = time.time()
    retry_after = headers.get("Retry-After", "")
    reset = headers.get("X-RateLimit-Reset", "")
    retry_at = int(reset) if reset.isdecimal() else 0
    if retry_after.isdecimal():
        retry_at = max(retry_at, now + int(retry_after))
    elif retry_after:
        try:
            retry_at = max(retry_at, parsedate_to_datetime(retry_after).timestamp())
        except (TypeError, ValueError, OverflowError):
            pass
    delay = min(cooldown.ttl_seconds, max(1, retry_at - now) if retry_at else 60)
    cooldown.record(API, reason="GitHub public API rate limit", retry_at=now + delay)


def pinned_json(crawler, url, expected_sha, directory):
    """Persist complete raw REST replies and detect truncated or corrupted cache files."""
    if not re.fullmatch(r"[a-f0-9]{40}", expected_sha):
        raise ValueError("Invalid pinned Git object identifier")
    directory.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha256(url.encode()).hexdigest()
    cached = directory / (key + ".json")
    with (directory / (key + ".lock")).open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            checksum, payload = cached.read_bytes().split(b"\n", 1)
            if hashlib.sha256(payload).hexdigest().encode() == checksum and json.loads(payload)["sha"] == expected_sha:
                return payload
        except (OSError, ValueError, KeyError, TypeError):
            pass
        payload = api_get(crawler, url).content
        document = json.loads(payload)
        if document["sha"] != expected_sha:
            raise ValueError("GitHub returned a different object from the pinned revision")
        if "/commits/" in url and not re.fullmatch(r"[a-f0-9]{40}", document.get("commit", {}).get("tree", {}).get("sha", "")):
            raise ValueError("Invalid root tree for public Git repository commit")
        if "/git/trees/" in url and (document.get("truncated") is not False or not isinstance(document.get("tree"), list)):
            raise ValueError("Incomplete public Git repository tree")
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=directory, delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(hashlib.sha256(payload).hexdigest().encode() + b"\n" + payload)
            os.replace(temporary, cached)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        return payload


def repository_snapshot(crawler, repository, directory):
    commit = main_commit(crawler, repository)
    commit_url = f"{API}/repos/{repository}/commits/{commit}"
    head = pinned_json(crawler, commit_url, commit, directory)
    tree_sha = json.loads(head)["commit"]["tree"]["sha"]
    tree_url = f"{API}/repos/{repository}/git/trees/{tree_sha}?recursive=1"
    tree = pinned_json(crawler, tree_url, tree_sha, directory)
    return commit_url, head, tree_url, tree
