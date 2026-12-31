import io
import json
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook, load_workbook

from backend.app.core import config
from backend.app.main import app


@pytest.fixture
def client(tmp_path, monkeypatch):
    upload_dir = tmp_path / "uploads"
    processed_dir = tmp_path / "processed"
    reports_dir = tmp_path / "reports"
    upload_dir.mkdir(parents=True, exist_ok=True)
    processed_dir.mkdir(parents=True, exist_ok=True)
    reports_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(config, "UPLOAD_DIR", upload_dir)
    monkeypatch.setattr(config, "PROCESSED_DIR", processed_dir)
    monkeypatch.setattr(config, "REPORTS_DIR", reports_dir)

    return TestClient(app)


def _make_workbook_bytes(sheets: dict[str, list[list]], active_index: int = 0) -> bytes:
    wb = Workbook()
    first = True
    for name, rows in sheets.items():
        if first:
            ws = wb.active
            ws.title = name
            first = False
        else:
            ws = wb.create_sheet(title=name)
        for row in rows:
            ws.append(row)
    wb.active = active_index
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf.read()


def _upload_xlsx(client: TestClient, filename: str, content: bytes) -> str:
    res = client.post(
        "/api/v1/uploads",
        files={
            "file": (
                filename,
                content,
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
        },
    )
    assert res.status_code == 200, res.text
    return res.json()["upload_id"]


def test_discover_multi_and_single_sheet_workbooks(client):
    multi_bytes = _make_workbook_bytes(
        {
            "Overview": [["id", "title"], [1, "Intro"]],
            "Students": [["name", "age"], ["Alice", 20], ["Bob", 21]],
        },
        active_index=1,
    )
    multi_id = _upload_xlsx(client, "multi.xlsx", multi_bytes)
    res = client.get(f"/api/v1/uploads/{multi_id}/sheets")
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["sheets"] == ["Overview", "Students"]
    assert body["active_sheet"] == "Students"
    assert body["has_multiple_sheets"] is True

    single_bytes = _make_workbook_bytes({"OnlySheet": [["a"], [1]]})
    single_id = _upload_xlsx(client, "single.xlsx", single_bytes)
    res_single = client.get(f"/api/v1/uploads/{single_id}/sheets")
    assert res_single.status_code == 200
    assert res_single.json()["sheets"] == ["OnlySheet"]
    assert res_single.json()["has_multiple_sheets"] is False


def test_reject_sheet_discovery_for_csv_json_and_invalid_ids(client):
    csv_id = client.post(
        "/api/v1/uploads",
        files={"file": ("data.csv", b"a,b\n1,2\n", "text/csv")},
    ).json()["upload_id"]
    assert client.get(f"/api/v1/uploads/{csv_id}/sheets").status_code == 400

    json_id = client.post(
        "/api/v1/uploads",
        files={"file": ("data.json", json.dumps([{"a": 1}]).encode("utf-8"), "application/json")},
    ).json()["upload_id"]
    assert client.get(f"/api/v1/uploads/{json_id}/sheets").status_code == 400

    assert client.get("/api/v1/uploads/not-a-uuid/sheets").status_code == 400
    assert client.get(f"/api/v1/uploads/{uuid4()}/sheets").status_code == 404


def test_multi_sheet_preview_analyze_clean_compare_and_mismatch_rejection(client):
    xlsx_bytes = _make_workbook_bytes(
        {
            "Summary": [["metric", "value"], ["total", 10]],
            "Orders": [
                ["order_id", "amount"],
                [1, 100.5],
                [2, None],
                [1, 100.5],
                [3, 250.0],
            ],
        },
        active_index=0,
    )
    upload_id = _upload_xlsx(client, "report.xlsx", xlsx_bytes)

    # Preview non-active sheet 'Orders'
    prev = client.get(f"/api/v1/uploads/{upload_id}/preview?sheet_name=Orders")
    assert prev.status_code == 200
    assert prev.json()["columns"] == ["order_id", "amount"]
    assert prev.json()["returned_rows"] == 4

    # Analyze 'Orders'
    analysis_res = client.post(
        f"/api/v1/uploads/{upload_id}/analyze",
        json={"sheet_name": "Orders"},
    )
    assert analysis_res.status_code == 200, analysis_res.text
    analysis = analysis_res.json()
    assert analysis["sheet_name"] == "Orders"
    assert analysis["dataset"]["total_records"] == 4

    dup_rec = next(r for r in analysis["recommendations"] if r["issue"] == "duplicate_records")

    # Cleaning with mismatched worksheet MUST be rejected
    mismatch = client.post(
        f"/api/v1/uploads/{upload_id}/clean",
        json={"approved_recommendation_ids": [dup_rec["id"]], "sheet_name": "Summary"},
    )
    assert mismatch.status_code == 400
    assert "mismatch" in mismatch.json()["detail"].lower()

    # Cleaning with matching worksheet succeeds and produces comparison
    clean_res = client.post(
        f"/api/v1/uploads/{upload_id}/clean",
        json={"approved_recommendation_ids": [dup_rec["id"]], "sheet_name": "Orders"},
    )
    assert clean_res.status_code == 200, clean_res.text
    body = clean_res.json()
    assert body["original_records"] == 4
    assert body["cleaned_records"] == 3
    assert body["comparison_status"] == "completed"
    comp = body["comparison"]
    assert comp["dataset"]["source_sheet_name"] == "Orders"
    assert comp["dataset"]["cleaned_sheet_name"] == "Cleaned Data"
    assert comp["quality"]["duplicate_records"] == {"before": 1, "after": 0, "delta": -1}

    # Verify cleaned workbook contains expected cleaned data in 'Cleaned Data'
    cleaned_path = config.PROCESSED_DIR / upload_id / "cleaned.xlsx"
    wb = load_workbook(cleaned_path, read_only=True)
    assert wb.sheetnames == ["Cleaned Data"]
    rows = list(wb["Cleaned Data"].iter_rows(values_only=True))
    wb.close()
    assert len(rows) == 4  # header + 3 cleaned rows

    # Original multi-sheet workbook remains completely unchanged
    source_path = config.UPLOAD_DIR / upload_id / "source.xlsx"
    assert source_path.read_bytes() == xlsx_bytes
