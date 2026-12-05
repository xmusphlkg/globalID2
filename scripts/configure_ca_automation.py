#!/usr/bin/env python3
"""Apply source-specific Canadian ingestion jobs and retain a local receipt."""
from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timezone
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from sqlalchemy import select

from src.core.database import get_db, dispose_database
from src.domain import AutomationJob
from src.services.automation_service import automation_service


def desired_jobs():
    common = {
        "enabled": True, "priority": "normal", "process": True, "save_raw": True,
        "fill_missing": False, "force": False, "include_current_month": False,
        "revision_window_months": 1, "retry_threshold": 3, "interval_minutes": None,
        "timezone": "America/Toronto",
    }
    definitions = {
        "ca-cndss-daily": (
            "CA", "phac_cndss_annual", "Canada PHAC CNDSS Annual Availability Check", "15:50",
            "Refresh all published annual history and revisions from the official national extract.",
        ),
        "ca-phac-respiratory-daily": (
            "CA", "ca_phac_respiratory_weekly", "Canada PHAC Respiratory Weekly Refresh", "16:15",
            "Replay all available laboratory weeks and revisions. Keep detections, tests and positivity separate.",
        ),
        "ca-phac-measles-daily": (
            "CA", "ca_phac_measles_weekly", "Canada PHAC Measles Onset Weekly Refresh", "16:35",
            "Replay the complete published report-year national rash-onset curve with its release metadata.",
        ),
        "ca-on-pho-daily": (
            "CA-ON", "pho_idto_monthly", "Ontario PHO IDTO Daily Refresh", "09:35",
            "Check the official Ontario monthly report; retain the access failure until the official report is available.",
        ),
    }
    result = {}
    for job_id, (country, source, name, daily, notes) in definitions.items():
        values = {**common, "country_code": country, "source": source,
                  "name": name, "daily_time": daily, "notes": notes}
        result[job_id] = values
    return result


async def configure(*, apply=False, enable=False,
                    receipt_dir=Path("backups/ca-production-20261205")):
    desired = desired_jobs()
    changes, before = [], []
    async with get_db() as db:
        existing = {row.job_id: row for row in (
            await db.execute(select(AutomationJob).where(AutomationJob.job_id.in_(desired)).with_for_update())
        ).scalars()}
        before = [{key: getattr(row, key) for key in ["job_id", *desired[row.job_id]]}
                  for row in existing.values()]
        for job_id, defaults in desired.items():
            row = existing.get(job_id)
            values = dict(defaults)
            if row is not None and defaults["enabled"] and not enable:
                values["enabled"] = row.enabled
            changed = [key for key, value in values.items() if row is None or getattr(row, key) != value]
            changes.append({"job_id": job_id, "changed_fields": changed, "desired": values})
            if apply and changed:
                if row is None:
                    db.add(AutomationJob(job_id=job_id, **values))
                else:
                    for key in changed:
                        setattr(row, key, values[key])
        if apply:
            receipt_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
            backup = receipt_dir / f"jobs-before-{stamp}.json"
            backup.write_text(json.dumps(before, default=str, indent=2) + "\n")
            await db.commit()
    if apply:
        for change in changes:
            if change["changed_fields"]:
                await automation_service.reschedule_job(change["job_id"])
        path = receipt_dir / f"jobs-receipt-{stamp}.json"
        path.write_text(json.dumps({"before": str(backup), "changes": changes}, indent=2) + "\n")
        print(path)
    print(json.dumps(changes, indent=2))
    await dispose_database()
    return changes


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--enable", action="store_true", help="Resume existing paused live-source jobs")
    args = parser.parse_args()
    asyncio.run(configure(apply=args.apply, enable=args.enable))


if __name__ == "__main__":
    main()
