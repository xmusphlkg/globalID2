from __future__ import annotations

import json
import os
import shutil
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.data.crawlers.br import (
    BRFetchSummary,
    SINAN_DISEASE_PREFIXES,
    BrazilSINANCrawler,
    SINANFile,
    _deduplicate_sinan_file_aliases,
    parse_ftp_listing,
)
from src.data.processors.br import BRMonthlyUpdater


def _write_test_dbf(path: Path, records: list[dict[str, str]]) -> None:
    fields = [
        ("ID_AGRAVO", "C", 5),
        ("DT_NOTIFIC", "D", 8),
        ("DT_SIN_PRI", "D", 8),
        ("DT_ENCERRA", "D", 8),
        ("NU_ANO", "C", 4),
        ("NU_CASOPOS", "N", 10),
        ("NU_CASOEXA", "N", 10),
    ]
    header_len = 32 + 32 * len(fields) + 1
    record_len = 1 + sum(length for _name, _typ, length in fields)

    payload = bytearray()
    payload.extend(
        bytes(
            [
                0x03,
                126,
                5,
                19,
            ]
        )
    )
    payload.extend(len(records).to_bytes(4, "little"))
    payload.extend(header_len.to_bytes(2, "little"))
    payload.extend(record_len.to_bytes(2, "little"))
    payload.extend(bytes(20))

    for name, field_type, length in fields:
        descriptor = bytearray(32)
        descriptor[: len(name)] = name.encode("ascii")
        descriptor[11] = ord(field_type)
        descriptor[16] = length
        payload.extend(descriptor)
    payload.append(0x0D)

    for record in records:
        payload.extend(b" ")
        for name, field_type, length in fields:
            raw = record.get(name, "")
            encoded = raw.encode("ascii")
            if field_type == "N":
                payload.extend(encoded.rjust(length, b" ")[:length])
            else:
                payload.extend(encoded.ljust(length, b" ")[:length])
    payload.append(0x1A)
    path.write_bytes(payload)


def test_parse_sinan_ftp_listing_prefers_file_metadata() -> None:
    listing = "05-12-26  03:32PM             11193039 DENGBR26.dbc\n"
    files = parse_ftp_listing(
        listing,
        base_url="ftp://ftp.datasus.gov.br/dissemin/publicos/SINAN/DADOS/PRELIM/",
        dataset_status="preliminary",
    )

    assert len(files) == 1
    assert files[0].prefix == "DENG"
    assert files[0].year == 2026
    assert files[0].disease_name == "Dengue"
    assert files[0].size_bytes == 11193039
    assert files[0].url.endswith("/DENGBR26.dbc")


def test_sinan_hiv_and_trachoma_survey_prefix_labels_are_exact() -> None:
    assert SINAN_DISEASE_PREFIXES["HIVE"] == "Child exposed to HIV"
    assert SINAN_DISEASE_PREFIXES["HIVG"] == "HIV infection in pregnancy"
    assert SINAN_DISEASE_PREFIXES["NTRA"] == "Trachoma survey positive cases"


def test_ler_lerd_alias_deduplication_keeps_only_lerd_for_2019(tmp_path) -> None:
    def sinan_file(prefix: str, year: int) -> SINANFile:
        return SINANFile(
            prefix=prefix,
            disease_name="Work-related repetitive strain injury",
            year=year,
            filename=f"{prefix}BR{year % 100:02d}.dbc",
            url=f"ftp://example/{prefix}BR{year % 100:02d}.dbc",
            dataset_status="final",
            size_bytes=123,
            modified_at=datetime(2020, 5, 1, tzinfo=timezone.utc),
        )

    indexed_files = [
        sinan_file("LER", 2018),
        sinan_file("LER", 2019),
        sinan_file("LERD", 2019),
    ]
    assert [
        (item.prefix, item.year)
        for item in _deduplicate_sinan_file_aliases(indexed_files)
    ] == [("LER", 2018), ("LERD", 2019)]

    crawler = BrazilSINANCrawler(cache_dir=tmp_path / "cache")
    crawler._write_cached_file_index(indexed_files)
    assert [(item.prefix, item.year) for item in crawler.fetch_file_index()] == [
        ("LER", 2018),
        ("LERD", 2019),
    ]


def test_normal_br_run_follows_new_prefix_from_official_file_index(
    tmp_path, monkeypatch
) -> None:
    source_file = SINANFile(
        prefix="NEWX",
        disease_name="Newly listed surveillance condition",
        year=2026,
        filename="NEWXBR26.dbc",
        url="ftp://example/NEWXBR26.dbc",
        dataset_status="preliminary",
        size_bytes=123,
        modified_at=datetime(2026, 8, 1, tzinfo=timezone.utc),
    )
    inspected = []

    def aggregate(item, **_kwargs):
        inspected.append(item.prefix)
        return [
            {
                "Date": "2026-07-01",
                "RawDiseaseLabel": item.disease_name,
                "DiseaseCode": item.prefix,
                "Year": "2026",
                "Month": "7",
                "Cases": "3",
                "DatasetStatus": item.dataset_status,
                "SourceFile": item.filename,
                "SourceURL": item.url,
            }
        ]

    crawler = BrazilSINANCrawler(cache_dir=tmp_path / "cache")
    monkeypatch.setattr(crawler, "aggregate_file", aggregate)

    summary = crawler.crawl_monthly_national(
        tmp_path / "br.csv",
        months=[(2026, 7)],
        file_index=[source_file],
        write_csv=False,
    )

    assert inspected == ["NEWX"]
    assert summary.rows[0]["DiseaseCode"] == "NEWX"


def test_aggregate_file_counts_notification_months(tmp_path, monkeypatch) -> None:
    fake_dbf = tmp_path / "BOTUBR26.dbf"
    fake_dbc = tmp_path / "BOTUBR26.dbc"
    fake_dbc.write_bytes(b"fake")
    _write_test_dbf(
        fake_dbf,
        [
            {"ID_AGRAVO": "A051", "DT_NOTIFIC": "20260105", "NU_ANO": "2026"},
            {"ID_AGRAVO": "A051", "DT_NOTIFIC": "20260120", "NU_ANO": "2026"},
            {"ID_AGRAVO": "A051", "DT_NOTIFIC": "20260201", "NU_ANO": "2026"},
            {"ID_AGRAVO": "A051", "DT_NOTIFIC": "20260301", "NU_ANO": "2026"},
        ],
    )

    crawler = BrazilSINANCrawler(save_raw=True, raw_dir=tmp_path / "raw")
    monkeypatch.setattr(crawler, "_download_file", lambda _item, _target_dir: fake_dbc)
    monkeypatch.setattr(
        BrazilSINANCrawler,
        "_decompress_to_dbf",
        staticmethod(lambda _dbc, dbf: shutil.copyfile(fake_dbf, dbf)),
    )

    rows = crawler.aggregate_file(
        SINANFile(
            prefix="BOTU",
            disease_name="Botulism",
            year=2026,
            filename="BOTUBR26.dbc",
            url="ftp://example/BOTUBR26.dbc",
            dataset_status="preliminary",
            size_bytes=123,
            modified_at=datetime(2026, 5, 1, tzinfo=timezone.utc),
        ),
        months={(2026, 1), (2026, 2)},
        working_dir=tmp_path / "work",
    )

    assert [(row["Date"], row["Cases"]) for row in rows] == [
        ("2026-01-01", "2"),
        ("2026-02-01", "1"),
    ]
    assert all(row["DiseaseCode"] == "BOTU" for row in rows)


def test_ntra_aggregates_positive_cases_and_persons_examined(
    tmp_path, monkeypatch
) -> None:
    fake_dbf = tmp_path / "NTRABR19.dbf"
    fake_dbc = tmp_path / "NTRABR19.dbc"
    fake_dbc.write_bytes(b"fake")
    _write_test_dbf(
        fake_dbf,
        [
            {
                "DT_NOTIFIC": "20190105",
                "NU_ANO": "2019",
                "NU_CASOPOS": "2",
                "NU_CASOEXA": "100",
            },
            {
                "DT_NOTIFIC": "20190120",
                "NU_ANO": "2019",
                "NU_CASOPOS": "3",
                "NU_CASOEXA": "50",
            },
            {
                "DT_NOTIFIC": "20190121",
                "NU_ANO": "2019",
                "NU_CASOPOS": "-7",
                "NU_CASOEXA": "invalid",
            },
            {
                "DT_NOTIFIC": "20190122",
                "NU_ANO": "2019",
                "NU_CASOPOS": "",
                "NU_CASOEXA": "-1",
            },
            {
                "DT_NOTIFIC": "20190201",
                "NU_ANO": "2019",
                "NU_CASOPOS": "9",
                "NU_CASOEXA": "20",
            },
        ],
    )

    item = SINANFile(
        prefix="NTRA",
        disease_name=SINAN_DISEASE_PREFIXES["NTRA"],
        year=2019,
        filename="NTRABR19.dbc",
        url="ftp://example/NTRABR19.dbc",
        dataset_status="final",
        size_bytes=123,
        modified_at=datetime(2020, 5, 1, tzinfo=timezone.utc),
    )
    crawler = BrazilSINANCrawler(
        save_raw=True,
        raw_dir=tmp_path / "raw",
        cache_dir=tmp_path / "cache",
    )
    monkeypatch.setattr(crawler, "_download_file", lambda _item, _dir: fake_dbc)
    monkeypatch.setattr(
        BrazilSINANCrawler,
        "_decompress_to_dbf",
        staticmethod(lambda _dbc, dbf: shutil.copyfile(fake_dbf, dbf)),
    )

    rows = crawler.aggregate_file(
        item,
        months={(2019, 1)},
        working_dir=tmp_path / "work",
    )
    assert [(row["Cases"], row["PersonsExamined"]) for row in rows] == [
        ("5", "150")
    ]
    assert rows[0]["RawDiseaseLabel"] == "Trachoma survey positive cases"

    monkeypatch.setattr(
        crawler,
        "_download_file",
        lambda _item, _dir: (_ for _ in ()).throw(
            AssertionError("unexpected download on NTRA cache hit")
        ),
    )
    assert crawler.aggregate_file(item, months={(2019, 1)})[0][
        "PersonsExamined"
    ] == "150"


def test_aggregate_file_uses_bucket_dates_despite_invalid_closure_dates(tmp_path, monkeypatch) -> None:
    fake_dbf = tmp_path / "AIDABR24.dbf"
    fake_dbc = tmp_path / "AIDABR24.dbc"
    fake_dbc.write_bytes(b"fake")
    _write_test_dbf(
        fake_dbf,
        [
            {"ID_AGRAVO": "B24", "DT_NOTIFIC": "********", "NU_ANO": "2024"},
            {"ID_AGRAVO": "B24", "DT_NOTIFIC": "20240210", "DT_ENCERRA": "-0010101"},
            {"ID_AGRAVO": "B24", "DT_SIN_PRI": "20240310", "DT_ENCERRA": "03/03/20"},
        ],
    )

    crawler = BrazilSINANCrawler(
        save_raw=True,
        raw_dir=tmp_path / "raw",
        cache_dir=tmp_path / "cache",
    )
    monkeypatch.setattr(crawler, "_download_file", lambda _item, _target_dir: fake_dbc)
    monkeypatch.setattr(
        BrazilSINANCrawler,
        "_decompress_to_dbf",
        staticmethod(lambda _dbc, dbf: shutil.copyfile(fake_dbf, dbf)),
    )

    rows = crawler.aggregate_file(
        SINANFile(
            prefix="AIDA",
            disease_name="AIDS in adults",
            year=2024,
            filename="AIDABR24.dbc",
            url="ftp://example/AIDABR24.dbc",
            dataset_status="preliminary",
            size_bytes=123,
            modified_at=datetime(2026, 5, 1, tzinfo=timezone.utc),
        ),
        months={(2024, 1), (2024, 2), (2024, 3)},
        working_dir=tmp_path / "work",
    )

    assert [(row["Date"], row["Cases"]) for row in rows] == [
        ("2024-01-01", "1"),
        ("2024-02-01", "1"),
        ("2024-03-01", "1"),
    ]


def test_aggregate_file_reloads_cache_only_when_months_covered(tmp_path, monkeypatch) -> None:
    crawler = BrazilSINANCrawler(save_raw=True, raw_dir=tmp_path / "raw", cache_dir=tmp_path / "cache")
    item = SINANFile(
        prefix="DENG",
        disease_name="Dengue",
        year=2026,
        filename="DENGBR26.dbc",
        url="ftp://example/DENGBR26.dbc",
        dataset_status="preliminary",
        size_bytes=123,
        modified_at=datetime(2026, 5, 1, tzinfo=timezone.utc),
    )

    partial_scope_path = crawler._file_cache_path(item)
    partial_scope_path.parent.mkdir(parents=True, exist_ok=True)
    partial_payload = {
        "signature": crawler._file_cache_signature(item),
        "file": item.filename,
        "prefix": item.prefix,
        "year": item.year,
        "dataset_status": item.dataset_status,
        "scope": ["2026-01"],
        "generated_at": datetime(2026, 5, 1, tzinfo=timezone.utc).isoformat(),
        "rows": [{"Date": "2026-01-01", "Cases": 7}],
    }
    partial_scope_path.write_text(json.dumps(partial_payload), encoding="utf-8")

    fake_dbc = tmp_path / "DENGBR26.dbc"
    fake_dbc.write_bytes(b"fake")
    fake_dbf = tmp_path / "DENGBR26.dbf"
    _write_test_dbf(
        fake_dbf,
        [
            {"ID_AGRAVO": "A051", "DT_NOTIFIC": "20260201", "NU_ANO": "2026"},
            {"ID_AGRAVO": "A051", "DT_NOTIFIC": "20260205", "NU_ANO": "2026"},
        ],
    )

    download_calls: list[int] = []

    def _fake_download_file(_item: SINANFile, _target_dir: Path) -> Path:
        download_calls.append(1)
        return fake_dbc

    monkeypatch.setattr(crawler, "_download_file", _fake_download_file)
    monkeypatch.setattr(
        BrazilSINANCrawler,
        "_decompress_to_dbf",
        staticmethod(lambda _dbc, dbf: shutil.copyfile(fake_dbf, dbf)),
    )

    rows = crawler.aggregate_file(item, months={(2026, 2)}, working_dir=tmp_path / "work")
    assert rows == [{
        "Date": "2026-02-01",
        "Cases": "2",
        "RawDiseaseLabel": "Dengue",
        "DiseaseCode": "DENG",
        "Year": "2026",
        "Month": "2",
        "DatasetYear": "2026",
        "DatasetStatus": "preliminary",
        "SourceFile": "DENGBR26.dbc",
        "SourceURL": "ftp://example/DENGBR26.dbc",
        "Source": "Brazil DATASUS SINAN Open Data",
    }]
    assert download_calls == [1]


def test_aggregate_file_uses_full_scope_cache_without_reparse(tmp_path, monkeypatch) -> None:
    crawler = BrazilSINANCrawler(save_raw=True, raw_dir=tmp_path / "raw", cache_dir=tmp_path / "cache")
    item = SINANFile(
        prefix="DENG",
        disease_name="Dengue",
        year=2026,
        filename="DENGBR26.dbc",
        url="ftp://example/DENGBR26.dbc",
        dataset_status="preliminary",
        size_bytes=123,
        modified_at=datetime(2026, 5, 1, tzinfo=timezone.utc),
    )

    cache_path = crawler._file_cache_path(item)
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    full_payload = {
        "signature": crawler._file_cache_signature(item),
        "file": item.filename,
        "prefix": item.prefix,
        "year": item.year,
        "dataset_status": item.dataset_status,
        "scope": "full",
        "generated_at": datetime(2026, 5, 1, tzinfo=timezone.utc).isoformat(),
        "rows": [
            {"Date": "2026-01-01", "Cases": 3},
            {"Date": "2026-02-01", "Cases": 5},
            {"Date": "2026-03-01", "Cases": 6},
        ],
    }
    cache_path.write_text(json.dumps(full_payload), encoding="utf-8")

    def _should_not_download(_item: SINANFile, _target_dir: Path) -> Path:
        raise AssertionError("Unexpected download attempt on cache hit")

    monkeypatch.setattr(crawler, "_download_file", _should_not_download)
    rows = crawler.aggregate_file(item, months={(2026, 2)}, working_dir=tmp_path / "work")
    assert rows == [{
        "Date": "2026-02-01",
        "Cases": "5",
        "RawDiseaseLabel": "Dengue",
        "DiseaseCode": "DENG",
        "Year": "2026",
        "Month": "2",
        "DatasetYear": "2026",
        "DatasetStatus": "preliminary",
        "SourceFile": "DENGBR26.dbc",
        "SourceURL": "ftp://example/DENGBR26.dbc",
        "Source": "Brazil DATASUS SINAN Open Data",
    }]


def test_aggregate_file_builds_full_cache_before_filtering_months(
    tmp_path, monkeypatch
) -> None:
    crawler = BrazilSINANCrawler(
        save_raw=False,
        raw_dir=tmp_path / "raw",
        cache_dir=tmp_path / "cache",
    )
    item = SINANFile(
        prefix="DENG",
        disease_name="Dengue",
        year=2026,
        filename="DENGBR26.dbc",
        url="ftp://example/DENGBR26.dbc",
        dataset_status="preliminary",
        size_bytes=4,
        modified_at=datetime(2026, 5, 1, tzinfo=timezone.utc),
    )
    fake_dbc = tmp_path / "DENGBR26.dbc"
    fake_dbc.write_bytes(b"fake")
    fake_dbf = tmp_path / "DENGBR26.dbf"
    _write_test_dbf(
        fake_dbf,
        [
            {"ID_AGRAVO": "A90", "DT_NOTIFIC": "20260101", "NU_ANO": "2026"},
            {"ID_AGRAVO": "A90", "DT_NOTIFIC": "20260201", "NU_ANO": "2026"},
            {"ID_AGRAVO": "A90", "DT_NOTIFIC": "20260202", "NU_ANO": "2026"},
        ],
    )
    download_calls = []

    def fake_download(_item, _target_dir):
        download_calls.append(1)
        return fake_dbc

    monkeypatch.setattr(crawler, "_download_file", fake_download)
    monkeypatch.setattr(
        BrazilSINANCrawler,
        "_decompress_to_dbf",
        staticmethod(lambda _dbc, dbf: shutil.copyfile(fake_dbf, dbf)),
    )

    january = crawler.aggregate_file(item, months={(2026, 1)}, working_dir=tmp_path / "work")
    february = crawler.aggregate_file(item, months={(2026, 2)}, working_dir=tmp_path / "work")

    assert [(row["Date"], row["Cases"]) for row in january] == [("2026-01-01", "1")]
    assert [(row["Date"], row["Cases"]) for row in february] == [("2026-02-01", "2")]
    assert download_calls == [1]


def test_download_file_reuses_only_matching_remote_signature(tmp_path, monkeypatch) -> None:
    crawler = BrazilSINANCrawler(cache_dir=tmp_path / "cache")
    target_dir = tmp_path / "downloads"
    first = SINANFile(
        prefix="DENG",
        disease_name="Dengue",
        year=2026,
        filename="DENGBR26.dbc",
        url="ftp://example/DENGBR26.dbc",
        dataset_status="preliminary",
        size_bytes=4,
        modified_at=datetime(2026, 5, 1, tzinfo=timezone.utc),
    )
    second = SINANFile(
        **{
            **first.__dict__,
            "modified_at": datetime(2026, 5, 2, tzinfo=timezone.utc),
        }
    )
    payloads = iter((b"old!", b"new!"))
    calls = []

    def fetch(_url):
        calls.append(1)
        return next(payloads)

    monkeypatch.setattr(crawler, "_request_with_retries", fetch)

    path = crawler._download_file(first, target_dir)
    assert crawler._download_file(first, target_dir) == path
    assert crawler._download_file(second, target_dir) == path
    assert path.read_bytes() == b"new!"
    assert calls == [1, 1]


def test_fetch_file_index_uses_stale_cache_when_live_listing_fails(tmp_path, monkeypatch) -> None:
    crawler = BrazilSINANCrawler(save_raw=True, raw_dir=tmp_path / "raw", cache_dir=tmp_path / "cache")
    cached_file = SINANFile(
        prefix="DENG",
        disease_name="Dengue",
        year=2026,
        filename="DENGBR26.dbc",
        url="ftp://example/DENGBR26.dbc",
        dataset_status="preliminary",
        size_bytes=123,
        modified_at=datetime(2026, 5, 1, tzinfo=timezone.utc),
    )
    crawler._write_cached_file_index([cached_file])
    cache_path = crawler._file_index_cache_path()
    old_mtime = datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp()
    os.utime(cache_path, (old_mtime, old_mtime))

    monkeypatch.setattr(
        crawler,
        "_fetch_listing_text",
        lambda _url: (_ for _ in ()).throw(TimeoutError("listing timeout")),
    )

    files = crawler.fetch_file_index()

    assert files == [cached_file]


def test_br_monthly_updater_history_months_respects_year_window(tmp_path) -> None:
    updater = BRMonthlyUpdater(output_csv=tmp_path / "brazil_national_monthly.csv")
    assert updater.history_months(start_year=2025, end_date=date(2026, 2, 1)) == [
        (2025, 1),
        (2025, 2),
        (2025, 3),
        (2025, 4),
        (2025, 5),
        (2025, 6),
        (2025, 7),
        (2025, 8),
        (2025, 9),
        (2025, 10),
        (2025, 11),
        (2025, 12),
        (2026, 1),
        (2026, 2),
    ]


@pytest.mark.asyncio
async def test_br_import_ntra_bypasses_stale_work_disorder_mapping(
    tmp_path, monkeypatch
) -> None:
    updater = BRMonthlyUpdater(output_csv=tmp_path / "brazil_national_monthly.csv")
    monkeypatch.setattr(updater, "_get_country_id", AsyncMock(return_value=76))
    monkeypatch.setattr(
        updater,
        "_load_mapping_dict",
        AsyncMock(
            return_value={
                "ntra": 193,
                "trachoma survey positive cases": 193,
            }
        ),
    )
    monkeypatch.setattr(
        updater,
        "_get_standard_disease_db_id",
        AsyncMock(return_value=200),
    )

    class CapturingSession:
        def __init__(self) -> None:
            self.upsert_rows = None

        async def execute(self, _statement, params=None):
            self.upsert_rows = params
            return SimpleNamespace(rowcount=len(params))

    db = CapturingSession()
    result = await updater.import_rows(
        db,
        [
            {
                "Date": "2019-01-01",
                "RawDiseaseLabel": "Trachoma survey positive cases",
                "DiseaseCode": "NTRA",
                "Cases": "17",
                "Source": "Brazil DATASUS SINAN Open Data",
            }
        ],
        db_latest_date=None,
        source_latest_date=date(2019, 1, 1),
    )

    assert result.inserted_or_updated == 1
    assert db.upsert_rows[0]["disease_id"] == 200
    assert db.upsert_rows[0]["disease_id"] != 193


@pytest.mark.asyncio
async def test_br_import_ntra_fails_closed_when_trachoma_concept_is_missing(
    tmp_path, monkeypatch
) -> None:
    updater = BRMonthlyUpdater(output_csv=tmp_path / "brazil_national_monthly.csv")
    monkeypatch.setattr(updater, "_get_country_id", AsyncMock(return_value=76))
    monkeypatch.setattr(
        updater,
        "_load_mapping_dict",
        AsyncMock(return_value={"ntra": 193}),
    )
    monkeypatch.setattr(
        updater,
        "_get_standard_disease_db_id",
        AsyncMock(return_value=None),
    )

    class NoUpsertSession:
        async def execute(self, _statement, _params=None):
            raise AssertionError("NTRA must not be upserted through stale D193 mapping")

    result = await updater.import_rows(
        NoUpsertSession(),
        [
            {
                "Date": "2019-01-01",
                "RawDiseaseLabel": "Trachoma survey positive cases",
                "DiseaseCode": "NTRA",
                "Cases": "17",
            }
        ],
        db_latest_date=None,
        source_latest_date=date(2019, 1, 1),
    )

    assert result.inserted_or_updated == 0
    assert result.skipped_unmapped == 1


def test_br_refresh_source_can_skip_csv_fallback_and_live_write(tmp_path) -> None:
    output_csv = tmp_path / "brazil_national_monthly.csv"
    updater = BRMonthlyUpdater(output_csv=output_csv)

    rows = [
        {
            "Date": "2026-01-01",
            "RawDiseaseLabel": "Dengue",
            "DiseaseCode": "DENG",
            "Cases": "13",
            "DatasetStatus": "final",
            "SourceFiles": "DENGBR26.dbc",
            "SourceURLs": "http://example/DENGBR26.dbc",
            "Source": "Brazil DATASUS SINAN Open Data",
        },
        {
            "Date": "2026-01-01",
            "RawDiseaseLabel": "Dengue",
            "DiseaseCode": "DENG",
            "Cases": "1",
            "DatasetStatus": "preliminary",
            "SourceFiles": "DENGBR26.dbc",
            "SourceURLs": "http://example/DENGBR26.dbc",
            "Source": "Brazil DATASUS SINAN Open Data",
        },
    ]

    class DummyCrawler:
        def crawl_monthly_national(self, *_args, **_kwargs):
            return BRFetchSummary(
                row_count=len(rows),
                latest_date=date(2026, 1, 1),
                files_fetched=1,
                source_url="http://example",
                rows=rows,
            )

    fetched = updater.refresh_source(
        source="sinan_datasus",
        months=[(2026, 1)],
        load_csv_fallback=False,
        write_csv=False,
        crawler=DummyCrawler(),
    )

    assert len(fetched.rows) == 2
    assert not output_csv.exists()


def test_br_refresh_source_recovers_with_csv_when_only_trailing_month_missing(tmp_path) -> None:
    output_csv = tmp_path / "brazil_national_monthly.csv"
    updater = BRMonthlyUpdater(output_csv=output_csv)
    updater._write_rows_to_output_csv(
        [
            {
                "Date": "2026-04-01",
                "RawDiseaseLabel": "Dengue",
                "DiseaseCode": "DENG",
                "Cases": "13",
                "DatasetStatus": "preliminary",
                "SourceFiles": "DENGBR26.dbc",
                "SourceURLs": "http://example/DENGBR26.dbc",
                "Source": "Brazil DATASUS SINAN Open Data",
            },
            {
                "Date": "2026-05-01",
                "RawDiseaseLabel": "Dengue",
                "DiseaseCode": "DENG",
                "Cases": "21",
                "DatasetStatus": "preliminary",
                "SourceFiles": "DENGBR26.dbc",
                "SourceURLs": "http://example/DENGBR26.dbc",
                "Source": "Brazil DATASUS SINAN Open Data",
            },
        ]
    )

    class FailingCrawler:
        def crawl_monthly_national(self, *_args, **_kwargs):
            raise RuntimeError("[BR-SINAN] No SINAN DBC files matched requested months/prefixes")

    fetched = updater.refresh_source(
        source="sinan_datasus",
        months=[(2026, 4), (2026, 5), (2026, 6)],
        crawler=FailingCrawler(),
    )

    assert [(row["Date"], row["Cases"]) for row in fetched.rows] == [
        ("2026-04-01", "13"),
        ("2026-05-01", "21"),
    ]
    assert fetched.source_latest_date == date(2026, 5, 1)
    assert any("previous CSV covers 2/3" in line for line in fetched.script_logs)


def test_br_write_rows_to_output_csv_keeps_sorted_output(tmp_path) -> None:
    output_csv = tmp_path / "brazil_national_monthly.csv"
    updater = BRMonthlyUpdater(output_csv=output_csv)
    updater._write_rows_to_output_csv(
        [
            {
                "Date": "2026-02-01",
                "RawDiseaseLabel": "Zika",
                "DiseaseCode": "ZIKA",
                "Cases": "4",
                "DatasetStatus": "final",
                "SourceFiles": "ZIKABR26.dbc",
                "SourceURLs": "https://example/ZIKABR26.dbc",
                "Source": "Brazil DATASUS SINAN Open Data",
            },
            {
                "Date": "2026-01-01",
                "RawDiseaseLabel": "Dengue",
                "DiseaseCode": "DENG",
                "Cases": "8",
                "DatasetStatus": "final",
                "SourceFiles": "DENGBR26.dbc",
                "SourceURLs": "https://example/DENGBR26.dbc",
                "Source": "Brazil DATASUS SINAN Open Data",
            },
        ]
    )

    text = output_csv.read_text(encoding="utf-8")
    assert "2026-01-01" in text
    assert "2026-02-01" in text
    assert text.index("2026-01-01") < text.index("2026-02-01")
