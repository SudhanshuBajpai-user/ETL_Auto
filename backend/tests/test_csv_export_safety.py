import csv
import io
import json
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from backend.app.core import config
from backend.app.main import app
from backend.app.services.cleaning_manifest import read_cleaning_manifest, resolve_storage_path
from backend.app.services.csv_sanitizer import sanitize_csv_cell
from backend.app.services.export_service import create_sanitized_csv_export


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("=SUM(A1:A2)", "'=SUM(A1:A2)"),
        ("+SUM(A1:A2)", "'+SUM(A1:A2)"),
        ("-SUM(A1:A2)", "'-SUM(A1:A2)"),
        ("@SUM(A1:A2)", "'@SUM(A1:A2)"),
        ("\t=1+1", "'\t=1+1"),
        ("\r=1+1", "'\r=1+1"),
        ("   =1+1", "'   =1+1"),
        ('=HYPERLINK("http://evil.example","Click")', '\'=HYPERLINK("http://evil.example","Click")'),
        ("Alice", "Alice"),
        (-5, -5),
        (-10.5, -10.5),
        (0, 0),
        (Decimal("-12.34"), Decimal("-12.34")),
        ("-5", "-5"),
        ("-10.5", "-10.5"),
        ("0", "0"),
        ("+3.14", "+3.14"),
        ("", ""),
        (None, None),
        ("日本語 café", "日本語 café"),
        ("user@example.com", "user@example.com"),
        ("a=b", "a=b"),
        ("well-known", "well-known"),
    ],
)
def test_sanitize_csv_cell_cases(raw, expected):
    assert sanitize_csv_cell(raw) == expected


@pytest.fixture
def isolated_storage(tmp_path, monkeypatch):
    uploads_dir = tmp_path / "uploads"
    processed_dir = tmp_path / "processed"
    reports_dir = tmp_path / "reports"
    temp_exports_dir = tmp_path / "tmp_exports"
    for d in (uploads_dir, processed_dir, reports_dir, temp_exports_dir):
        d.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config, "UPLOAD_DIR", uploads_dir)
    monkeypatch.setattr(config, "PROCESSED_DIR", processed_dir)
    monkeypatch.setattr(config, "REPORTS_DIR", reports_dir)
    monkeypatch.setattr(config, "TEMP_EXPORTS_DIR", temp_exports_dir)
    return {
        "uploads": uploads_dir,
        "processed": processed_dir,
        "reports": reports_dir,
        "tmp": temp_exports_dir,
    }


def test_csv_download_neutralizes_formulas_without_altering_internal_files(isolated_storage):
    csv_payload = (
        "name,note,amount\n"
        'Alice,"=SUM(1,1)",-5\n'
        "Bob,+cmd|calc,-10.5\n"
        "Charlie,@HYPERLINK(1),0\n"
        "Dana,,12\n"
        'Eve,"  =1+2",3\n'
        "Frank,user@example.com,4\n"
    )
    client = TestClient(app)

    r_up = client.post(
        "/api/v1/uploads",
        files={"file": ("formulas.csv", io.BytesIO(csv_payload.encode("utf-8")), "text/csv")},
    )
    assert r_up.status_code == 200, r_up.text
    uid = r_up.json()["upload_id"]

    # Analyze and clean missing value
    an = client.post(f"/api/v1/uploads/{uid}/analyze", json={}).json()
    rec_id = next(r["id"] for r in an["recommendations"] if r["issue"] == "missing_values")
    r_cl = client.post(
        f"/api/v1/uploads/{uid}/clean",
        json={"approved_recommendation_ids": [rec_id]},
    )
    assert r_cl.status_code == 200, r_cl.text

    manifest_before = read_cleaning_manifest(uid)
    internal_csv_path = resolve_storage_path(
        manifest_before["cleaned_path"], config.PROCESSED_DIR, "processed"
    )
    internal_bytes_before = internal_csv_path.read_bytes()

    # Download sanitized CSV
    r_dl = client.get(f"/api/v1/uploads/{uid}/exports/cleaned")
    assert r_dl.status_code == 200
    assert r_dl.headers["content-type"].startswith("text/csv")
    assert 'filename="cleaned_formulas.csv"' in r_dl.headers["content-disposition"]

    rows = list(csv.reader(io.StringIO(r_dl.content.decode("utf-8-sig"))))
    by_name = {row[0]: row for row in rows[1:]}
    assert by_name["Alice"][1] == "'=SUM(1,1)"
    assert by_name["Alice"][2] == "-5"
    assert by_name["Bob"][1] == "'+cmd|calc"
    assert by_name["Bob"][2] == "-10.5"
    assert by_name["Charlie"][1] == "'@HYPERLINK(1)"
    assert by_name["Charlie"][2] == "0"
    assert by_name["Eve"][1] == "'  =1+2"
    assert by_name["Frank"][1] == "user@example.com"

    # Internal cleaned CSV, original upload, and manifest are untouched
    assert internal_csv_path.read_bytes() == internal_bytes_before
    assert read_cleaning_manifest(uid) == manifest_before

    # Internal CSV still holds raw unsanitized formulas
    internal_rows = list(csv.reader(io.StringIO(internal_bytes_before.decode("utf-8-sig"))))
    internal_by_name = {row[0]: row for row in internal_rows[1:]}
    assert internal_by_name["Alice"][1] == "=SUM(1,1)"

    # Temporary export file was cleaned up after response
    assert list(isolated_storage["tmp"].glob("csv_export_*.csv")) == []


def test_json_export_untouched_and_concurrent_csv_downloads_isolated(isolated_storage):
    client = TestClient(app)

    # JSON dataset keeps formula-like string unchanged
    records = [
        {"name": "Alice", "formula": "=1+1", "val": -5},
        {"name": "Bob", "formula": None, "val": 10},
    ]
    r_up = client.post(
        "/api/v1/uploads",
        files={
            "file": (
                "data.json",
                io.BytesIO(json.dumps(records).encode("utf-8")),
                "application/json",
            )
        },
    )
    assert r_up.status_code == 200
    uid = r_up.json()["upload_id"]
    an = client.post(f"/api/v1/uploads/{uid}/analyze", json={}).json()
    rec_id = next(r["id"] for r in an["recommendations"] if r["issue"] == "missing_values")
    assert client.post(
        f"/api/v1/uploads/{uid}/clean",
        json={"approved_recommendation_ids": [rec_id]},
    ).status_code == 200

    r_json_dl = client.get(f"/api/v1/uploads/{uid}/exports/cleaned")
    assert r_json_dl.status_code == 200
    exported = r_json_dl.json()
    assert exported[0]["formula"] == "=1+1"
    assert exported[0]["val"] == -5

    # Concurrent CSV downloads receive distinct temp files and clean them up
    src = isolated_storage["tmp"] / "src.csv"
    src.write_text("a,b\n=1+1,-5\n", encoding="utf-8-sig")
    with ThreadPoolExecutor(max_workers=5) as pool:
        paths = list(pool.map(lambda _: create_sanitized_csv_export(src), range(5)))
    assert len({p.name for p in paths}) == 5
    for p in paths:
        assert p.is_file()
        p.unlink()
