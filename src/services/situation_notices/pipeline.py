"""Database pipeline for the alert-based Situation module.

Stages, each idempotent and safe to re-run:

1. :func:`store_notices` upserts collected reports and records per-source health.
2. :func:`fetch_pending_documents` downloads each report's full text (and the
   original PDF when there is one).
3. :func:`extract_pending` has two models read each document and turn it into
   alerts: one disease in one place, with the counts and a quoted sentence.
4. :func:`rebuild_outbreaks` groups alerts into outbreaks across places.

The pure helpers (hashing, ids, grouping) touch no database so they can be
tested offline.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Iterable

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.orm import selectinload

from src.ai.attachments import PDF, Attachment
from src.ai.agents.base import NoModelAvailable
from src.core import get_logger
from src.core.database import get_db
from src.domain import (
    SituationAlert,
    SituationDocument,
    SituationExtraction,
    SituationNotice,
    SituationOutbreak,
    SituationSourceRun,
)
from src.services.global_sources.catalogue import SOURCE_REGISTRY, country_catalogue, disease_catalogue

from .ai import EXTRACTION_PROMPT_VERSION, Completer, _HOST_SUPPORT, extract_alerts, normalise
from src.services.global_sources.client import HostUnreachable

from .documents import DocumentUnavailable, FetchedDocument, fetch_document, load_original, store_original
from .gazetteer import canonical_area

logger = get_logger(__name__)

#: Alerts of one disease in one country within this gap belong to one outbreak.
OUTBREAK_GAP_DAYS = 60
#: An outbreak with no alert for this long is shown as quiet.
OUTBREAK_QUIET_DAYS = 30
MAX_DOCUMENT_ATTEMPTS = 4
MAX_AI_ATTEMPTS = 4
#: Reports downloaded at once; the HTTP client additionally caps each host.
DOWNLOAD_WORKERS = 6
#: Reuse the retry deadline as a renewable claim; a dead worker releases it by expiry.
EXTRACTION_LEASE_SECONDS = 900


def utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def content_hash(event: dict[str, Any]) -> str:
    """Hash of the catalogue fields; a change sends the report back through the pipeline."""

    payload = {
        key: event.get(key)
        for key in ("title_en", "summary_en", "published_date", "updated_at_source", "url", "document_ref")
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def _retry_delay(attempts: int) -> timedelta:
    return timedelta(minutes=min(24 * 60, 15 * 2 ** max(0, attempts - 1)))


def _is_due(column: Any, now: datetime) -> Any:
    return or_(column.is_(None), column <= now)


# --- 1. store ---


async def store_notices(run: dict[str, Any], *, run_id: str, task_uuid: str | None = None) -> dict[str, int]:
    """Upsert one collection envelope; returns new/updated/unchanged counts."""

    now = utc_now()
    counts = {"new": 0, "updated": 0, "unchanged": 0}
    per_source: dict[str, dict[str, int]] = {}
    source_changed = False
    async with get_db() as db:
        for event in run.get("events") or []:
            published = event.get("published_date")
            if not published:
                continue
            source_id = str(event["source_id"])
            source_counts = per_source.setdefault(source_id, {"new": 0, "updated": 0})
            notice_id = str(event["event_id"])
            digest = content_hash(event)
            ref = dict(event.get("document_ref") or {})
            row = (
                await db.execute(
                    select(SituationNotice)
                    .options(selectinload(SituationNotice.document))
                    .where(SituationNotice.notice_id == notice_id)
                )
            ).scalar_one_or_none()
            if row is None:
                row = SituationNotice(
                    notice_id=notice_id,
                    source_id=source_id,
                    native_id=str(event["native_id"]),
                    first_seen_at=now,
                    ai_status="pending",
                    ai_attempts=0,
                )
                row.document = SituationDocument(ref=ref, status="pending", attempts=0)
                db.add(row)
                counts["new"] += 1
                source_counts["new"] += 1
            elif row.content_hash != digest:
                row.ai_status = "pending"
                row.ai_attempts = 0
                row.ai_next_attempt_at = None
                _requeue_document(row, ref)
                counts["updated"] += 1
                source_counts["updated"] += 1
            else:
                counts["unchanged"] += 1
            if not ref:
                # No body to read: the report stays in the catalogue only.
                row.document.status = "unavailable"
                row.ai_status = "unavailable"
            row.record_type = str(event.get("record_type") or "other")
            row.title_en = str(event.get("title_en") or "")[:1000]
            row.summary_en = event.get("summary_en")
            row.url = str(event.get("url") or "")[:1500]
            row.language = str(event.get("language") or "en")
            row.redistribution = str((SOURCE_REGISTRY.get(source_id) or {}).get("redistribution") or "metadata_only")
            row.published_date = date.fromisoformat(str(published))
            row.updated_at_source = event.get("updated_at_source")
            row.iso_week_key = str(event.get("iso_week_key"))
            row.content_hash = digest
            row.last_seen_at = now
        for status in run.get("sources") or []:
            source_id = str(status.get("source_id"))
            previous = (await db.execute(select(SituationSourceRun).where(
                SituationSourceRun.source_id == source_id
            ).order_by(SituationSourceRun.started_at.desc(), SituationSourceRun.id.desc()).limit(1))).scalar_one_or_none()
            health = (str(status.get("status") or "ok"), int(status.get("event_count") or 0), status.get("error"))
            source_changed |= previous is None or health != (previous.status, previous.fetched_count, previous.error)
            db.add(
                SituationSourceRun(
                    run_id=run_id,
                    source_id=source_id,
                    started_at=now,
                    finished_at=utc_now(),
                    status=str(status.get("status") or "ok"),
                    fetched_count=int(status.get("event_count") or 0),
                    new_count=per_source.get(source_id, {}).get("new", 0),
                    updated_count=per_source.get(source_id, {}).get("updated", 0),
                    error=status.get("error"),
                )
            )
        if task_uuid and (counts["new"] or counts["updated"] or source_changed):
            from src.services.ingestion.stages import mark_dirty
            await mark_dirty(db, line="situation", scope_key="*", task_uuid=task_uuid)
    return counts


def _requeue_document(row: SituationNotice, ref: dict[str, Any]) -> None:
    """A changed report is downloaded again; the old text stays until the new one arrives."""

    if row.document is None:
        row.document = SituationDocument(ref=ref, status="pending", attempts=0)
        return
    row.document.ref = ref
    row.document.status = "pending"
    row.document.attempts = 0
    row.document.next_attempt_at = None


# --- 2. documents ---


def _file_name(notice_id: str, media_type: str | None) -> str:
    stem = re.sub(r"[^A-Za-z0-9._-]+", "-", notice_id).strip("-") or "report"
    return f"{stem}.pdf" if media_type == PDF else f"{stem}.txt"


async def fetch_pending_documents(
    *,
    limit: int = 40,
    fetch: Callable[[dict[str, Any] | None], FetchedDocument] = fetch_document,
    source_ids: list[str] | None = None,
) -> dict[str, int]:
    """Download the body of every due report; one failing source never stops the batch."""

    counts = {"ready": 0, "unavailable": 0, "failed": 0}
    now = utc_now()
    filters = [
        SituationDocument.status.in_(("pending", "failed")),
        SituationDocument.attempts < MAX_DOCUMENT_ATTEMPTS,
        _is_due(SituationDocument.next_attempt_at, now),
    ]
    if source_ids:
        filters.append(SituationNotice.source_id.in_(tuple(source_ids)))
    async with get_db() as db:
        due = (
            await db.execute(
                select(SituationDocument.notice_id, SituationDocument.ref)
                .join(SituationNotice, SituationNotice.notice_id == SituationDocument.notice_id)
                .where(*filters)
                .order_by(SituationNotice.published_date.desc())
                .limit(limit)
            )
        ).all()

    workers = asyncio.Semaphore(DOWNLOAD_WORKERS)

    async def download(notice_id: str, ref: dict[str, Any]) -> tuple[str, FetchedDocument | None, str | None, bool, float]:
        """``(notice_id, document, error, final, defer_seconds)``; never raises."""

        async with workers:
            try:
                # ``fetch`` is synchronous HTTP; each host is bounded by the HTTP client's guard.
                return notice_id, await asyncio.to_thread(fetch, ref), None, False, 0.0
            except DocumentUnavailable as exc:
                return notice_id, None, str(exc)[:500], True, 0.0
            except HostUnreachable as exc:
                return notice_id, None, str(exc)[:500], False, exc.retry_after
            except Exception as exc:  # noqa: BLE001 - recorded and retried with backoff
                logger.warning("Situation document fetch failed | notice={} error={}", notice_id, exc)
                return notice_id, None, f"{type(exc).__name__}: {str(exc)[:1000]}", False, 0.0

    for finished in asyncio.as_completed([download(notice_id, dict(ref or {})) for notice_id, ref in due]):
        notice_id, fetched, error, final, defer_seconds = await finished

        async with get_db() as db:
            row = (
                await db.execute(
                    select(SituationNotice)
                    .options(selectinload(SituationNotice.document))
                    .where(SituationNotice.notice_id == notice_id)
                )
            ).scalar_one()
            doc = row.document
            if defer_seconds:
                # The host could not be reached: that is not this report's fault,
                # so no attempt is spent; look again once the host may be back.
                doc.error = error
                doc.next_attempt_at = utc_now() + timedelta(seconds=defer_seconds)
                counts["deferred"] = counts.get("deferred", 0) + 1
                continue
            doc.attempts += 1
            if fetched is not None:
                digest = hashlib.sha256(fetched.text.encode("utf-8")).hexdigest()
                if doc.text_hash and doc.text_hash != digest:
                    # The agency changed the report: read it again.
                    row.ai_status = "pending"
                    row.ai_attempts = 0
                    row.ai_next_attempt_at = None
                doc.status = "ready"
                doc.media_type = fetched.media_type
                doc.text = fetched.text
                doc.text_hash = digest
                doc.page_count = fetched.page_count
                doc.byte_size = len(fetched.data) if fetched.data else len(fetched.text.encode("utf-8"))
                doc.cache_path = store_original(notice_id, fetched.data) if fetched.data else None
                doc.fetched_at = utc_now()
                doc.error = None
                doc.next_attempt_at = None
                counts["ready"] += 1
            elif final:
                doc.status = "unavailable"
                doc.error = error
                row.ai_status = "unavailable"
                counts["unavailable"] += 1
            else:
                doc.status = "failed"
                doc.error = error
                doc.next_attempt_at = utc_now() + _retry_delay(doc.attempts)
                counts["failed"] += 1
    return counts


# --- 3. extraction ---


def allowed_diseases() -> list[dict[str, str]]:
    return [{"disease_id": row["disease_id"], "name_en": row["name_en"]} for row in disease_catalogue()]


def disease_key(disease_id: str | None, label: str) -> str:
    """Identity of a disease for grouping: the catalogue id, else the report's own label."""

    return disease_id or f"label:{normalise(label)}"


def alert_id(notice_id: str, key: str, country: str, admin_area: str | None,
             host_type: str = "unknown", host_species: str | None = None) -> str:
    raw = "|".join((notice_id, key, country, normalise(admin_area or "")))
    if host_type in ("human", "animal"):
        raw += "|host:" + host_type + "|" + normalise(host_species or "")
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def _notice_payload(row: SituationNotice) -> dict[str, Any]:
    return {
        "notice_id": row.notice_id,
        "source_id": row.source_id,
        "source_label_en": (SOURCE_REGISTRY.get(row.source_id, {}).get("label") or {}).get("en"),
        "record_type": row.record_type,
        "published_date": row.published_date.isoformat(),
        "title_en": row.title_en,
    }


def _attachment(row: SituationNotice) -> Attachment:
    doc = row.document
    media_type = doc.media_type or "text/plain"
    data = load_original(doc.cache_path) if media_type == PDF else None
    return Attachment(name=_file_name(row.notice_id, media_type), text=doc.text or "", media_type=media_type, data=data)


def build_alerts(row: SituationNotice, payload: dict[str, Any]) -> list[SituationAlert]:
    alerts = []
    for item in payload.get("alerts") or []:
        key = disease_key(item.get("disease_id"), item["disease_label"])
        as_of = item.get("as_of")
        alerts.append(
            SituationAlert(
                alert_id=alert_id(row.notice_id, key, item["country_code"], item.get("admin_area"),
                                  item.get("host_type") or "unknown", item.get("host_species")),
                notice_id=row.notice_id,
                disease_id=item.get("disease_id"),
                disease_label=item["disease_label"],
                country_code=item["country_code"],
                admin_area=item.get("admin_area"),
                status=item["status"],
                cases=item.get("cases"),
                deaths=item.get("deaths"),
                count_basis=item.get("count_basis"),
                host_type=item.get("host_type") or "unknown",
                host_species=item.get("host_species"),
                count_unit=item.get("count_unit") or "unknown",
                host_evidence=item.get("host_evidence"),
                as_of=date.fromisoformat(as_of) if as_of else None,
                quote=item["quote"],
                summary_en=item.get("summary_en"),
                summary_zh=item.get("summary_zh"),
                summary_fr=item.get("summary_fr"),
                published_date=row.published_date,
                source_id=row.source_id,
            )
        )
    return alerts


def preserve_alert_ids(previous: list[SituationAlert], current: list[SituationAlert]) -> None:
    """Retain unique compatible identities through host enrichment and rereads.

    An unclassified old alert can acquire one explicit host. Splits or changed
    explicit species never guess which old URL should identify the new event.
    """

    def place(row: SituationAlert) -> tuple[str, ...]:
        return (row.notice_id, disease_key(row.disease_id, row.disease_label), row.country_code,
                normalise(row.admin_area or ""))

    def compatible(old: SituationAlert, new: SituationAlert) -> bool:
        if place(old) != place(new):
            return False
        old_host, new_host = old.host_type or "unknown", new.host_type or "unknown"
        if old_host == "unknown":
            return True
        return old_host == new_host and normalise(old.host_species or "") == normalise(new.host_species or "")

    candidates = [[old for old in previous if compatible(old, new)] for new in current]
    for new, matches in zip(current, candidates):
        if len(matches) == 1 and sum(matches[0] in options for options in candidates) == 1:
            new.alert_id = matches[0].alert_id


async def requeue_stale_prompts() -> int:
    """Send reports read under an older prompt version back to the AI queue.

    Without this a prompt fix would only reach reports whose text changes.
    """

    async with get_db() as db:
        rows = (
            await db.execute(
                select(SituationNotice)
                .options(selectinload(SituationNotice.extractions))
                .where(SituationNotice.ai_status.in_(("extracted", "rejected")))
            )
        ).scalars().all()
        requeued = 0
        for row in rows:
            latest = max(row.extractions, key=lambda item: item.id or 0, default=None)
            if latest is not None and latest.prompt_version != EXTRACTION_PROMPT_VERSION:
                row.ai_status = "pending"
                row.ai_attempts = 0
                row.ai_next_attempt_at = None
                requeued += 1
    return requeued


@dataclass
class _ExtractionClaim:
    notice_id: str
    content_hash: str
    document_hash: str
    expires_at: datetime

    def predicate(self) -> Any:
        return (
            (SituationNotice.notice_id == self.notice_id)
            & SituationNotice.ai_status.in_(("pending", "failed"))
            & (SituationNotice.ai_next_attempt_at == self.expires_at)
            & (SituationNotice.content_hash == self.content_hash)
            & SituationNotice.document.has(
                (SituationDocument.status == "ready")
                & (SituationDocument.text_hash == self.document_hash)
            )
        )


class _ExtractionClaimLost(Exception):
    """A changed document or another worker invalidated this reading."""


async def _extract_claimed(claim: _ExtractionClaim, complete: Any, *args: Any, **kwargs: Any) -> Any:
    """Wait without a session, renewing in short transactions during long queue waits."""

    work = asyncio.create_task(extract_alerts(complete, *args, **kwargs))
    try:
        while True:
            done, _ = await asyncio.wait({work}, timeout=EXTRACTION_LEASE_SECONDS / 3)
            if done:
                return work.result()
            expires_at = datetime.now(timezone.utc) + timedelta(seconds=EXTRACTION_LEASE_SECONDS)
            async with get_db() as db:
                renewed = await db.execute(
                    update(SituationNotice).where(claim.predicate()).values(ai_next_attempt_at=expires_at)
                )
                if not renewed.rowcount:
                    raise _ExtractionClaimLost(claim.notice_id)
            claim.expires_at = expires_at
    finally:
        if not work.done():
            work.cancel()
        await asyncio.gather(work, return_exceptions=True)


async def _release_extraction(claim: _ExtractionClaim) -> None:
    async with get_db() as db:
        await db.execute(update(SituationNotice).where(claim.predicate()).values(ai_next_attempt_at=None))


def _published_signature(extraction, alerts) -> tuple:
    """Public facts only: attempts, timestamps and derived memberships do not publish."""
    fields = ("alert_id", "notice_id", "source_id", "published_date", "disease_id", "disease_label",
        "country_code", "admin_area", "status", "cases", "deaths", "count_basis", "as_of",
        "quote", "summary_en", "summary_zh", "summary_fr", "host_type", "host_species", "count_unit", "host_evidence")
    from src.ai.peer_review import review_mode
    metadata = tuple(getattr(extraction, key, None) for key in
        ("document_type", "input_mode", "review_verdict", "prompt_version"))
    metadata += (review_mode(extraction.author_model, extraction.reviewer_model) if extraction else None,)
    return metadata, tuple(sorted(tuple(getattr(row, key) for key in fields) for row in alerts))


async def extract_pending(
    complete: Completer,
    *,
    limit: int = 30,
    source_ids: list[str] | None = None,
    concurrency: int = 1,
    new_completer: Callable[[], Completer] | None = None,
    task_uuid: str | None = None,
) -> dict[str, int]:
    """Claim/read, wait without a session, then save each report in a short transaction.

    ``concurrency`` reports are read at once. A completer remembers which model
    wrote the draft and which one served last, so reading several reports at once
    needs ``new_completer``, which gives every report its own.
    """

    concurrency = max(1, int(concurrency))
    if concurrency > 1 and new_completer is None:
        raise ValueError("concurrent extraction needs new_completer")
    counts = {"published": 0, "rejected": 0, "failed": 0, "unchanged": 0}
    diseases = allowed_diseases()
    country_codes = set(country_catalogue())
    now = utc_now()
    filters = [
        SituationNotice.ai_status.in_(("pending", "failed")),
        SituationNotice.ai_attempts < MAX_AI_ATTEMPTS,
        _is_due(SituationNotice.ai_next_attempt_at, now),
        SituationDocument.status == "ready",
    ]
    if source_ids:
        filters.append(SituationNotice.source_id.in_(tuple(source_ids)))
    async with get_db() as db:
        due = (
            await db.execute(
                select(SituationNotice.notice_id)
                .join(SituationDocument, SituationDocument.notice_id == SituationNotice.notice_id)
                .where(*filters)
                .order_by(SituationNotice.published_date.desc())
                .limit(limit)
            )
        ).scalars().all()

    # Set when no model route is available: reports already running finish or
    # release their claim, and nothing new is claimed.
    paused = asyncio.Event()

    async def extract_one(notice_id: str) -> None:
        # The conditional UPDATE both claims the report and locks it only for
        # this input snapshot. No connection/row lock survives the model wait.
        async with get_db() as db:
            expires_at = datetime.now(timezone.utc) + timedelta(seconds=EXTRACTION_LEASE_SECONDS)
            claimed = await db.execute(
                update(SituationNotice)
                .where(
                    SituationNotice.notice_id == notice_id,
                    SituationNotice.ai_status.in_(("pending", "failed")),
                    SituationNotice.ai_attempts < MAX_AI_ATTEMPTS,
                    _is_due(SituationNotice.ai_next_attempt_at, utc_now()),
                    SituationNotice.document.has(SituationDocument.status == "ready"),
                )
                .values(ai_next_attempt_at=expires_at)
            )
            if not claimed.rowcount:
                return
            row = (
                await db.execute(
                    select(SituationNotice)
                    .options(selectinload(SituationNotice.document), selectinload(SituationNotice.extractions))
                    .where(SituationNotice.notice_id == notice_id)
                )
            ).scalar_one()
            current = next((item for item in row.extractions if item.status == "published"), None)
            if (
                current is not None
                and current.document_hash == row.document.text_hash
                and current.prompt_version == EXTRACTION_PROMPT_VERSION
            ):
                row.ai_status = "extracted"
                row.ai_next_attempt_at = None
                counts["unchanged"] += 1
                return
            claim = _ExtractionClaim(notice_id, row.content_hash, row.document.text_hash, expires_at)
            notice = _notice_payload(row)

        error = None
        try:
            # The document was eagerly loaded. Read cached files after closing
            # the session too, and treat missing files as per-report failures.
            attachment = _attachment(row)
            result = await _extract_claimed(
                claim,
                new_completer() if new_completer else complete,
                notice,
                attachment,
                allowed_diseases=diseases,
                allowed_country_codes=country_codes,
            )
        except NoModelAvailable as exc:
            logger.warning("Situation extraction paused, no model route available | {}", exc)
            paused.set()
            await _release_extraction(claim)
            counts["deferred"] = counts.get("deferred", 0) + 1
            return
        except _ExtractionClaimLost:
            counts["deferred"] = counts.get("deferred", 0) + 1
            return
        except asyncio.CancelledError:
            await _release_extraction(claim)
            raise
        except Exception as exc:  # noqa: BLE001 - recorded and retried with backoff
            logger.warning("Situation extraction failed | notice={} error={}", notice_id, exc)
            error = f"{type(exc).__name__}: {str(exc)[:1000]}"

        async with get_db() as db:
            # Fences stale callbacks, including failures, before touching results.
            saved = await db.execute(
                update(SituationNotice).where(claim.predicate()).values(ai_next_attempt_at=None)
            )
            if not saved.rowcount:
                counts["deferred"] = counts.get("deferred", 0) + 1
                return
            row = (
                await db.execute(
                    select(SituationNotice)
                    .options(selectinload(SituationNotice.extractions))
                    .where(SituationNotice.notice_id == notice_id)
                )
            ).scalar_one()
            row.ai_attempts += 1
            if error is not None:
                row.ai_status = "failed"
                row.ai_last_error = error
                row.ai_next_attempt_at = utc_now() + _retry_delay(row.ai_attempts)
                counts["failed"] += 1
                return

            payload = result.payload
            extraction = SituationExtraction(
                notice_id=row.notice_id,
                document_hash=claim.document_hash,
                prompt_version=EXTRACTION_PROMPT_VERSION,
                status=result.status,
                document_type=payload.get("document_type"),
                input_mode=result.input_mode,
                alert_count=len(payload.get("alerts") or []) if result.published else 0,
                author_model=result.author_model,
                reviewer_model=result.reviewer_model,
                review_verdict=result.verdict,
                review_notes=result.notes,
                review_rounds=result.rounds,
                review_score=result.score,
            )
            if result.published:
                # The new reading replaces the old one; a rejected reading never
                # takes down alerts an earlier accepted reading published.
                previous_extraction = next((item for item in row.extractions if item.status == "published"), None)
                for previous in row.extractions:
                    if previous.status == "published":
                        previous.status = "superseded"
                previous_alerts = list((await db.execute(select(SituationAlert).where(
                    SituationAlert.notice_id == row.notice_id))).scalars())
                new_alerts = build_alerts(row, payload)
                preserve_alert_ids(previous_alerts, new_alerts)
                changed = _published_signature(previous_extraction, previous_alerts) != _published_signature(extraction, new_alerts)
                assignments = {alert.alert_id: alert.outbreak_id for alert in previous_alerts}
                for alert in new_alerts:
                    alert.outbreak_id = assignments.get(alert.alert_id)
                await db.execute(delete(SituationAlert).where(SituationAlert.notice_id == row.notice_id))
                extraction.alerts = new_alerts
                if task_uuid and changed:
                    from src.services.ingestion.stages import mark_dirty
                    await mark_dirty(db, line="situation", scope_key="*", task_uuid=task_uuid)
                row.ai_status = "extracted"
                counts["published"] += 1
            else:
                row.ai_status = "rejected"
                counts["rejected"] += 1
            row.extractions.append(extraction)
            row.ai_last_error = None
            row.ai_next_attempt_at = None

    queue = iter(due)  # shared by the workers; next() never yields to the loop

    async def worker() -> None:
        for notice_id in queue:
            if paused.is_set():
                return
            await extract_one(notice_id)

    workers = [asyncio.create_task(worker()) for _ in range(min(concurrency, len(due)))]
    try:
        await asyncio.gather(*workers)
    except BaseException:
        for task in workers:
            task.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        raise
    return counts


async def backlog_counts() -> dict[str, int]:
    """Reports waiting for a body download or a model reading right now."""

    now = utc_now()
    async with get_db() as db:
        documents = await db.scalar(
            select(func.count())
            .select_from(SituationDocument)
            .where(
                SituationDocument.status.in_(("pending", "failed")),
                SituationDocument.attempts < MAX_DOCUMENT_ATTEMPTS,
                _is_due(SituationDocument.next_attempt_at, now),
            )
        )
        extractions = await db.scalar(
            select(func.count())
            .select_from(SituationNotice)
            .join(SituationDocument, SituationDocument.notice_id == SituationNotice.notice_id)
            .where(
                SituationNotice.ai_status.in_(("pending", "failed")),
                SituationNotice.ai_attempts < MAX_AI_ATTEMPTS,
                _is_due(SituationNotice.ai_next_attempt_at, now),
                SituationDocument.status == "ready",
            )
        )
    return {"documents": int(documents or 0), "extractions": int(extractions or 0)}


# --- 4. outbreaks ---


_ANIMAL_OUTBREAK_CUE = re.compile(
    r"\b(?:outbreaks?|cases?|infections?|detections?|deaths?|mortality)\s+(?:in|among|of)\s+"
    r"(?:animals?|birds?|poultry|chickens?|ducks?|cattle|cows?|bovines?|pigs?|swine|porcine|"
    r"goats?|sheep|horses?|equids?|equines?|livestock|ruminants?|dogs?|cats?|mammals?|wildlife|"
    r"fox(?:es)?|bats?|camels?|mink|turkeys?|deer|monkeys?|primates?|rodents?)\b"
    r"|\b(?:equids?|equines?|avian|poultry|bird|cattle|livestock|animal|wildlife)\s+outbreaks?\b",
    re.I,
)


def _host_bucket(alert: dict[str, Any]) -> tuple[str, str]:
    host = alert.get("host_type") or "unknown"
    if host == "human":
        return ("human", "")
    if host == "animal":
        return ("animal", normalise(alert.get("host_species") or ""))
    return ("unknown", "")


def _is_human_like_unknown(alert: dict[str, Any]) -> bool:
    if (alert.get("host_type") or "unknown") != "unknown":
        return False
    quote = str(alert.get("quote") or "")
    return bool(quote and _HOST_SUPPORT["human"].search(quote) and not _ANIMAL_OUTBREAK_CUE.search(quote))


def _is_animal_like_unknown(alert: dict[str, Any]) -> bool:
    if (alert.get("host_type") or "unknown") != "unknown":
        return False
    quote = str(alert.get("quote") or "")
    return bool(quote and _ANIMAL_OUTBREAK_CUE.search(quote) and not _HOST_SUPPORT["human"].search(quote))


def _country_over(members: list[dict[str, Any]]) -> bool:
    """True when every country in the outbreak has ended at its latest report."""

    by_country: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for member in members:
        by_country[member["country_code"]].append(member)
    for country_code, items in by_country.items():
        latest_national: dict[str, Any] | None = None
        latest_by_area: dict[str, dict[str, Any]] = {}
        for item in items:
            area = canonical_area(country_code, item.get("admin_area"))
            if not area:
                latest_national = item
            else:
                latest_by_area[area] = item
        if latest_national is not None:
            if latest_national["status"] != "ended":
                return False
            # A later active sub-national alert after a national end reopens the country.
            if any(
                sub["status"] != "ended" and sub["published_date"] > latest_national["published_date"]
                for sub in latest_by_area.values()
            ):
                return False
        elif not all(sub["status"] == "ended" for sub in latest_by_area.values()):
            return False
    return True


def cluster_alerts(alerts: Iterable[dict[str, Any]], *, as_of: date) -> list[dict[str, Any]]:
    """Group alerts into outbreaks.

    Two alerts of one disease belong together when one event report names both
    (a notice about three countries is one outbreak) or when they are in the
    same country within :data:`OUTBREAK_GAP_DAYS` of each other.  Explicit human
    and animal hosts (and distinct animal species) stay separate; host-unknown
    alerts merge into a concurrent human outbreak in the same country only when
    no animal outbreak of that disease is active there within the gap window.
    Repeated ``ended`` reports stay in the same ended outbreak, and a
    sub-national ``ended`` alert does not close an active national outbreak.
    Input rows: ``alert_id, notice_id, source_id, published_date (date),
    disease_id, disease_label, country_code, status`` (optionally ``admin_area``,
    ``as_of``, ``host_type``, ``host_species``, ``quote``, ``document_type``).
    Routine alerts are not outbreaks.
    """

    by_disease: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for alert in alerts:
        if alert["status"] == "routine":
            continue
        by_disease[disease_key(alert.get("disease_id"), alert["disease_label"])].append(alert)

    outbreaks: list[dict[str, Any]] = []
    for dkey, rows in by_disease.items():
        rows.sort(key=lambda item: (item["published_date"], item["alert_id"]))
        parent = list(range(len(rows)))

        def find(index: int, _parent: list[int] = parent) -> int:
            while _parent[index] != index:
                _parent[index] = _parent[_parent[index]]
                index = _parent[index]
            return index

        def union(left: int, right: int, _parent: list[int] = parent, _find=find) -> None:
            _parent[_find(right)] = _find(left)

        # Pass 1: cluster inside each explicit host bucket (human, animal/<species>, unknown).
        by_host: dict[tuple[str, str], list[int]] = defaultdict(list)
        animal_days_by_country: dict[str, list[date]] = defaultdict(list)
        for index, row in enumerate(rows):
            bucket = _host_bucket(row)
            by_host[bucket].append(index)
            if bucket[0] == "animal":
                animal_days_by_country[row["country_code"]].append(row["published_date"])

        for indices in by_host.values():
            first_in_notice: dict[str, int] = {}
            latest_active_in_country: dict[str, int] = {}
            active_areas_in_country: dict[str, set[str]] = {}
            latest_ended_in_country: dict[str, int] = {}
            for index in indices:
                row = rows[index]
                cc = row["country_code"]
                area = canonical_area(cc, row.get("admin_area"))
                # Only a report about one event ties its countries together; a
                # periodic roundup lists many unrelated national situations.
                if row.get("document_type", "event_report") == "event_report":
                    if row["notice_id"] in first_in_notice:
                        union(first_in_notice[row["notice_id"]], index)
                    else:
                        first_in_notice[row["notice_id"]] = index

                if row["status"] == "ended":
                    earlier = latest_active_in_country.get(cc)
                    if earlier is not None and (row["published_date"] - rows[earlier]["published_date"]).days <= OUTBREAK_GAP_DAYS:
                        union(earlier, index)
                    else:
                        earlier_ended = latest_ended_in_country.get(cc)
                        if (
                            earlier_ended is not None
                            and (row["published_date"] - rows[earlier_ended]["published_date"]).days <= OUTBREAK_GAP_DAYS
                        ):
                            union(earlier_ended, index)
                    latest_ended_in_country[cc] = index
                    if not area:
                        latest_active_in_country.pop(cc, None)
                        active_areas_in_country.pop(cc, None)
                    else:
                        areas = active_areas_in_country.get(cc)
                        if areas is not None:
                            areas.discard(area)
                            if not areas:
                                latest_active_in_country.pop(cc, None)
                                active_areas_in_country.pop(cc, None)
                else:
                    earlier = latest_active_in_country.get(cc)
                    retrospective = False
                    if earlier is not None and (row["published_date"] - rows[earlier]["published_date"]).days <= OUTBREAK_GAP_DAYS:
                        union(earlier, index)
                    else:
                        earlier_ended = latest_ended_in_country.get(cc)
                        if (
                            earlier_ended is not None
                            and (row["published_date"] - rows[earlier_ended]["published_date"]).days <= OUTBREAK_GAP_DAYS
                            and row["status"] != "new"
                        ):
                            # An ongoing/imported update right after an ended report
                            # (e.g. lagging agency echo or seasonal cluster continuation)
                            # belongs to the same outbreak; only a `new` alert starts a
                            # fresh outbreak within the gap window.
                            union(earlier_ended, index)
                            retrospective = (
                                row.get("as_of") is not None
                                and rows[earlier_ended].get("as_of") is not None
                                and row["as_of"] <= rows[earlier_ended]["as_of"]
                            )
                    if not retrospective:
                        latest_active_in_country[cc] = index
                        active_areas_in_country.setdefault(cc, set()).add(area)

        # Pass 2: consolidate unambiguous host-unknown clusters with concurrent human
        # clusters of the same disease when no animal outbreak competes in that country.
        if ("human", "") in by_host and ("unknown", "") in by_host:
            def _has_nearby_animal(cc: str, day: date, _days=animal_days_by_country) -> bool:
                return any(abs((other - day).days) <= OUTBREAK_GAP_DAYS for other in _days.get(cc, ()))

            comp_members: dict[int, list[int]] = defaultdict(list)
            for index in range(len(rows)):
                comp_members[find(index)].append(index)

            human_roots: set[int] = set()
            unknown_roots: set[int] = set()
            for root, member_indices in comp_members.items():
                buckets = {_host_bucket(rows[i])[0] for i in member_indices}
                if "animal" in buckets:
                    continue
                if "human" in buckets:
                    human_roots.add(root)
                elif not any(_is_animal_like_unknown(rows[i]) for i in member_indices):
                    unknown_roots.add(root)

            # Index eligible human and unknown alerts by country for fast matching.
            human_by_cc: dict[str, list[int]] = defaultdict(list)
            for root in human_roots:
                for idx in comp_members[root]:
                    human_by_cc[rows[idx]["country_code"]].append(idx)

            unknown_by_cc: dict[str, list[int]] = defaultdict(list)
            for root in unknown_roots:
                for idx in comp_members[root]:
                    unknown_by_cc[rows[idx]["country_code"]].append(idx)

            # Collect candidate (human_root, unknown_root) pairs that overlap without
            # nearby animal competition or crossing a national ended boundary.
            candidate_pairs: list[tuple[int, int]] = []
            for h_root in sorted(human_roots):
                h_indices = comp_members[h_root]
                h_ccs = {rows[i]["country_code"] for i in h_indices}
                h_notices = {
                    rows[i]["notice_id"]
                    for i in h_indices
                    if rows[i].get("document_type", "event_report") == "event_report"
                }
                touching_u_roots: set[int] = set()
                for cc in h_ccs:
                    for u_idx in unknown_by_cc.get(cc, ()):
                        touching_u_roots.add(find(u_idx))
                for u_root in sorted(touching_u_roots):
                    if u_root not in unknown_roots:
                        continue
                    u_indices = comp_members[u_root]
                    matched = False
                    blocked = False
                    for cc in h_ccs:
                        h_cc = [rows[i] for i in h_indices if rows[i]["country_code"] == cc]
                        u_cc = [rows[i] for i in u_indices if rows[i]["country_code"] == cc]
                        if not h_cc or not u_cc:
                            continue
                        # Check national ended boundaries between the two components in this country.
                        h_nat_end = max(
                            (r["published_date"] for r in h_cc if r["status"] == "ended" and not canonical_area(cc, r.get("admin_area"))),
                            default=None,
                        )
                        u_nat_end = max(
                            (r["published_date"] for r in u_cc if r["status"] == "ended" and not canonical_area(cc, r.get("admin_area"))),
                            default=None,
                        )
                        h_has_after_u_end = u_nat_end is not None and any(
                            r["status"] != "ended" and r["published_date"] > u_nat_end for r in h_cc
                        )
                        u_has_after_h_end = h_nat_end is not None and any(
                            r["status"] != "ended" and r["published_date"] > h_nat_end for r in u_cc
                        )
                        h_has_before_u_end = u_nat_end is not None and any(
                            r["published_date"] <= u_nat_end for r in h_cc
                        )
                        u_has_before_h_end = h_nat_end is not None and any(
                            r["published_date"] <= h_nat_end for r in u_cc
                        )
                        if (h_has_after_u_end and not h_has_before_u_end) or (u_has_after_h_end and not u_has_before_h_end):
                            continue
                        for hr in h_cc:
                            for ur in u_cc:
                                same_event = (
                                    hr["notice_id"] == ur["notice_id"]
                                    and hr["notice_id"] in h_notices
                                    and ur.get("document_type", "event_report") == "event_report"
                                )
                                within_gap = abs((hr["published_date"] - ur["published_date"]).days) <= OUTBREAK_GAP_DAYS
                                if same_event or within_gap:
                                    if (
                                        not _is_human_like_unknown(ur)
                                        and (_has_nearby_animal(cc, hr["published_date"]) or _has_nearby_animal(cc, ur["published_date"]))
                                    ):
                                        blocked = True
                                    else:
                                        matched = True
                    if matched and not blocked:
                        candidate_pairs.append((h_root, u_root))

            for h_root, u_root in candidate_pairs:
                union(h_root, u_root)

        groups: dict[int, list[dict[str, Any]]] = defaultdict(list)
        for index, row in enumerate(rows):
            groups[find(index)].append(row)
        for members in groups.values():
            members.sort(key=lambda item: (item["published_date"], item["alert_id"]))
            animal_buckets = sorted({_host_bucket(m)[1] for m in members if _host_bucket(m)[0] == "animal"})
            outbreak_key = f"{dkey}|host:animal|{animal_buckets[0]}" if animal_buckets else dkey
            outbreaks.append(_outbreak(outbreak_key, members, as_of))
    outbreaks.sort(key=lambda item: (item["last_published"], item["outbreak_id"]), reverse=True)
    return outbreaks


def _outbreak(key: str, members: list[dict[str, Any]], as_of: date) -> dict[str, Any]:
    anchor = members[0]
    last = members[-1]["published_date"]
    over = _country_over(members)
    catalogue_ids = Counter(item["disease_id"] for item in members if item.get("disease_id"))
    return {
        # Anchored on the earliest alert, so the id survives later additions.
        "outbreak_id": "OB-" + hashlib.sha1(f"{key}|{anchor['alert_id']}".encode()).hexdigest()[:12],
        "disease_id": catalogue_ids.most_common(1)[0][0] if catalogue_ids else None,
        "disease_label": anchor["disease_label"],
        "first_published": anchor["published_date"],
        "last_published": last,
        "country_codes": sorted({item["country_code"] for item in members}),
        "alert_ids": [item["alert_id"] for item in members],
        "notice_ids": sorted({item["notice_id"] for item in members}),
        "source_ids": sorted({item["source_id"] for item in members}),
        "status": "quiet" if over or (as_of - last).days > OUTBREAK_QUIET_DAYS else "active",
    }


#: How far outbreak grouping and the public export look.  A routine refresh
#: collects a short window, but rebuilding only that window would drop history.
HISTORY_SINCE_DAYS = 1100


async def rebuild_outbreaks(*, since_days: int = HISTORY_SINCE_DAYS, as_of: date | None = None, task_uuid: str | None = None) -> int:
    """Derive outbreaks from the alerts; derived data, so the table is rebuilt wholesale."""

    as_of = as_of or utc_now().date()
    since = as_of - timedelta(days=since_days)
    async with get_db() as db:
        rows = (
            await db.execute(
                select(SituationAlert)
                .options(selectinload(SituationAlert.extraction))
                .where(SituationAlert.published_date >= since)
            )
        ).scalars().all()
        clusters = cluster_alerts(
            (
                {
                    "alert_id": row.alert_id,
                    "notice_id": row.notice_id,
                    "source_id": row.source_id,
                    "published_date": row.published_date,
                    "disease_id": row.disease_id,
                    "disease_label": row.disease_label,
                    "country_code": row.country_code,
                    "admin_area": row.admin_area,
                    "as_of": row.as_of,
                    "status": row.status,
                    "host_type": row.host_type or "unknown",
                    "host_species": row.host_species,
                    "quote": row.quote,
                    "document_type": (row.extraction.document_type if row.extraction else None) or "other",
                }
                for row in rows
            ),
            as_of=as_of,
        )
        keys = ("outbreak_id", "disease_id", "disease_label", "first_published", "last_published",
                "country_codes", "alert_count", "notice_count", "source_ids", "status")
        derived = [{**cluster, "alert_count": len(cluster["alert_ids"]), "notice_count": len(cluster["notice_ids"])} for cluster in clusters]
        existing = list((await db.execute(select(SituationOutbreak))).scalars())
        memberships = dict((await db.execute(select(SituationAlert.alert_id, SituationAlert.outbreak_id))).all())
        expected_memberships = dict.fromkeys(memberships)
        for cluster in clusters:
            expected_memberships.update(dict.fromkeys(cluster["alert_ids"], cluster["outbreak_id"]))
        if ({row.outbreak_id: tuple(getattr(row, key) for key in keys) for row in existing}
                == {row["outbreak_id"]: tuple(row[key] for key in keys) for row in derived}
                and memberships == expected_memberships):
            return len(clusters)
        await db.execute(update(SituationAlert).values(outbreak_id=None))
        await db.execute(delete(SituationOutbreak))
        for cluster in clusters:
            db.add(
                SituationOutbreak(
                    outbreak_id=cluster["outbreak_id"],
                    disease_id=cluster["disease_id"],
                    disease_label=cluster["disease_label"],
                    first_published=cluster["first_published"],
                    last_published=cluster["last_published"],
                    country_codes=cluster["country_codes"],
                    alert_count=len(cluster["alert_ids"]),
                    notice_count=len(cluster["notice_ids"]),
                    source_ids=cluster["source_ids"],
                    status=cluster["status"],
                )
            )
        await db.flush()
        for cluster in clusters:
            await db.execute(
                update(SituationAlert)
                .where(SituationAlert.alert_id.in_(cluster["alert_ids"]))
                .values(outbreak_id=cluster["outbreak_id"])
            )
        if task_uuid:
            from src.services.ingestion.stages import mark_dirty
            await mark_dirty(db, line="situation", scope_key="*", task_uuid=task_uuid)
    return len(clusters)
