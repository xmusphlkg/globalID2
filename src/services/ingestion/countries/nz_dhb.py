"""PHF annual DHB CSV stays separate from national monthly surveillance."""
import asyncio
from datetime import date, datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path

import requests

from src.data.crawlers.nz import (
    DHB_TOTAL_CSV_MIRRORS,
    NewZealandPHFCrawler,
    dhb_mirror_headers,
)
from src.data.processors.nz import NZUpdateFetchResult
from src.services.ingestion.artifacts import read_artifact

CACHE_DIRECTORY = Path(__file__).resolve().parents[4] / "data/cache/nz_dhb"
CACHE_TTL_SECONDS = 15 * 60


def validate_source(source):
    if source.casefold() not in {"all", "phf_dhb_annual", "dhb", "nz_dhb"}:
        raise ValueError(f"Unsupported NZ DHB source: {source}")


def _atomic_write(path: Path, payload: bytes) -> None:
    temporary = path.with_name(path.name + f".{os.getpid()}.tmp")
    temporary.write_bytes(payload)
    os.replace(temporary, path)


def _read_fresh_cache(directory: Path, *, now: datetime) -> tuple[bytes, str] | None:
    try:
        receipt = json.loads((directory / "dhb_total.json").read_bytes())
        payload = (directory / "dhb_total.csv").read_bytes()
        captured = datetime.fromisoformat(receipt["retrieved_at"].replace("Z", "+00:00"))
        if (
            captured.tzinfo is None
            or not (0 <= (now - captured).total_seconds() < CACHE_TTL_SECONDS)
            or receipt["sha256"] != hashlib.sha256(payload).hexdigest()
            or receipt["byte_size"] != len(payload)
            or not receipt.get("source_url")
        ):
            return None
        return payload, str(receipt["source_url"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _save_cache(directory: Path, payload: bytes, *, source_url: str, now: datetime) -> None:
    receipt = {
        "sha256": hashlib.sha256(payload).hexdigest(),
        "byte_size": len(payload),
        "retrieved_at": now.isoformat(),
        "source_url": source_url,
    }
    _atomic_write(directory / "dhb_total.csv", payload)
    _atomic_write(directory / "dhb_total.json", json.dumps(receipt).encode("utf-8"))


def _fetch_verified_dhb_csv(
    crawler: NewZealandPHFCrawler,
    *,
    cache_directory: Path = CACHE_DIRECTORY,
    now: datetime | None = None,
) -> tuple[bytes, str]:
    """Share one verified short-TTL copy across the 19 NZ DHB refresh jobs."""
    directory = Path(cache_directory)
    directory.mkdir(parents=True, exist_ok=True)
    moment = now or datetime.now(timezone.utc)
    with (directory / ".capture.lock").open("a+b") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        cached = _read_fresh_cache(directory, now=moment)
        if cached is not None:
            return cached
        last_error: BaseException | None = None
        for url in DHB_TOTAL_CSV_MIRRORS:
            try:
                headers = dhb_mirror_headers(url)
                response = crawler.get(url, headers=headers) if headers else crawler.get(url)
                NewZealandPHFCrawler.parse_dhb_annual_csv(response.content, source_url=url)
            except (requests.RequestException, RuntimeError, UnicodeDecodeError) as exc:
                last_error = exc
                continue
            _save_cache(directory, response.content, source_url=url, now=moment)
            return response.content, url
        raise RuntimeError("[NZ-DHB] PHF annual CSV mirrors failed") from last_error


async def collect(writer, *, source, country_code, output_csv, cache_directory=CACHE_DIRECTORY):
    validate_source(source)
    crawler = NewZealandPHFCrawler()
    try:
        payload, url = await asyncio.to_thread(
            _fetch_verified_dhb_csv, crawler, cache_directory=cache_directory
        )
        await writer.write(payload, source_url=url, kind="annual_csv")
        return writer.artifacts
    finally:
        crawler.session.close()


def organize(artifacts, *, updater, source, country_code, output_csv):
    validate_source(source)
    rows = []
    for artifact in artifacts:
        if artifact.kind == "annual_csv":
            parsed, _ = NewZealandPHFCrawler.parse_dhb_annual_csv(read_artifact(artifact), source_url=artifact.source_url)
            rows.extend(row for row in parsed if row["JurisdictionCode"] == country_code)
    if not rows:
        raise RuntimeError(f"[NZ-DHB] No PHF annual observations for {country_code}")
    return NZUpdateFetchResult(rows=[], source_latest_date=max(date.fromisoformat(row["Date"]) for row in rows), source_csv=Path(output_csv), script_logs=[], series_rows=rows)
