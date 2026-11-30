# US CDC refresh ranges

When enabled, both US jobs check for updates every **30 minutes**. Source
observations keep their native cadence. NNDSS publishes weekly observations
and NHSS publishes annual HIV counts.

NNDSS refreshes recent weeks and checks the entire live CDC dataset for
historical corrections. CDC exposes a row update timestamp on Socrata.
The collector requests the latest timestamp and row count for each MMWR week
and compares them with the last successfully stored index. Each scheduled
collection checks the eight-week lookback around its checkpoint, retrieves
from the earliest changed recent week, and adds up to four changed
historical weeks. With a fully checked index and no changes it fetches only
the latest week to verify the reporting areas. This also reconciles previously imported
weeks in batches after rollout. A newer timestamp or a changed row count
triggers a reread of the whole reporting week. The CSV page counts must
match the index before the collector acknowledges the weeks. Failed runs and
collection-only runs cannot advance the index.

The checkpoint uses US-resident NNDSS observations. National collections
retain admitted state and territory rows in each retrieved week.

Scheduled tasks ignore a legacy `fill_missing=true` input unless explicitly
forced. This also bounds already queued tasks after a configuration edit.
Manual fill-missing and forced replays remain available; an empty database
still bootstraps source history.

## Published annual counts

For a selected national US-resident NNDSS case series, the annual chart and
download use the latest cumulative count covering the complete MMWR year.
The closing week depends on the MMWR calendar. A later weekly table can replace
the previous year's count through its prior-year cumulative column. A partial
year cannot replace a complete year. Individual weekly observations keep their
CDC current-week values. The download identifies the annual row with
`projection_policy=official_year_end_cumulative` and gives the reporting week
end date in its provenance note.

## Historical coverage

2014–2021 archive tables produce state/territory facts, not US-resident
national facts. Missing archive years are determined by captured archive
artifacts joined to a **completed store stage in the same task attempt**, with
`process=true`. Existing successful runs serve as receipts without a migration.
A national run covers all admitted subdivisions; a subdivision run only proves
coverage for itself. Failed attempts and collection-only runs never count.
Explicitly planned archive years must contain usable rows before storing.

These receipts prove a successful import, not every possible source cell or
the continued presence of rows after manual deletion. Scheduled jobs rotate through one historical archive catalog per day. They
reload tables with changed revision metadata or schemas, and reload every
table following a 90-day interval to pick up silent replacements. A completed
store acknowledges the check. A forced replay also rebuilds deleted history.

## Archive download reuse

Archive discovery is refreshed upstream whenever historical collection is
requested. Table pages are cached in `data/cache/us/nndss_archive/`, keyed by
resource URL, revision metadata, column fields, page offset and page size.
Each cache hit verifies its SHA-256 and receipt age; pages are fetched again
after 30 days. Missing revision metadata, corruption, source revision changes
and force mode require a fresh download.

File locks share downloads between tasks. Complete pages survive a failure on
a later page, so retries reuse them. Every reuse still records an independent
source artifact for the task. Recent current CSV pages are fetched fresh.

## Apply configuration

```sh
venv/bin/python scripts/configure_us_updates.py
venv/bin/python scripts/configure_us_updates.py --apply \
  --receipt output/us-incremental/configuration.json
```

The script updates only `us-daily` and `us-nhss-hiv-weekly`, retains existing
job IDs and operator pauses, sets both intervals to 30 minutes and disables
routine historical filling. Persisted schedule state is refreshed as well.
`scripts/us_configure_hiv_automation.py` applies the same NHSS policy.

After updating code, let the ingestion worker restart gracefully before its
next task. A task already executing keeps its existing collected scope.
