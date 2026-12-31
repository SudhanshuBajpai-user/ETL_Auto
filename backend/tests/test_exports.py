import csv
import io
import json
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook, load_workbook

from backend.app.core import config
from backend.app.main import app
from backend.app.services.export_service import sanitize_download_stem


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


def _upload_bytes(client: TestClient, filename: str, content: bytes, mime: str) -> str:
    res = client.post(
        "/api/v1/uploads",
        files={"file": (filename, content, mime)},
    )
    assert res.status_code == 200, res.text
    return res.json()["upload_id"]


def _make_xlsx_bytes(rows: list[list], sheet_name: str = "Sheet1") -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = sheet_name
    for row in rows:
        ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf.read()


def test_full_csv_workflow_upload_preview_analyze_clean_and_exports(client):
    csv_bytes = (
        "name,age,marks\n"
        "Rahul,20,85\n"
        "Priya,,92\n"
        "Aman,22,76\n"
        "Rahul,20,85\n"
        "Neha,21,90\n"
    ).encode("utf-8")

    # 1. Upload
    upload_id = _upload_bytes(client, "students.csv", csv_bytes, "text/csv")

    # 2. Preview
    prev = client.get(f"/api/v1/uploads/{upload_id}/preview")
    assert prev.status_code == 200
    assert prev.json()["columns"] == ["name", "age", "marks"]

    # 3. Analyze
    analysis = client.post(f"/api/v1/uploads/{upload_id}/analyze")
    assert analysis.status_code == 200
    recs = analysis.json()["recommendations"]
    dup_rec = next(r for r in recs if r["issue"] == "duplicate_records")

    # 4. Clean
    clean = client.post(
        f"/api/v1/uploads/{upload_id}/clean",
        json={"approved_recommendation_ids": [dup_rec["id"]]},
    )
    assert clean.status_code == 200

    # 5. Download cleaned CSV
    cleaned_res = client.get(f"/api/v1/uploads/{upload_id}/exports/cleaned")
    assert cleaned_res.status_code == 200
    assert cleaned_res.headers["content-type"].startswith("text/csv")
    assert 'cleaned_students.csv' in cleaned_res.headers["content-disposition"]
    rows = list(csv.DictReader(io.StringIO(cleaned_res.text.lstrip("\ufeff"))))
    assert len(rows) == 4

    # 6. Download quality report
    report_res = client.get(f"/api/v1/uploads/{upload_id}/exports/report")
    assert report_res.status_code == 200
    assert report_res.headers["content-type"].startswith("application/json")
    assert "students_quality_report.json" in report_res.headers["content-disposition"]
    report_body = report_res.json()
    assert report_body["upload_id"] == upload_id
    assert report_body["dataset"]["filename"] == "students.csv"
    for field in ("report_version", "summary", "duplicate_statistics", "profiling", "recommendations"):
        assert field in report_body["quality_report"]

    # 7. Download EDA report
    eda_res = client.get(f"/api/v1/uploads/{upload_id}/exports/eda")
    assert eda_res.status_code == 200
    assert eda_res.headers["content-type"].startswith("application/json")
    assert "students_eda_report.json" in eda_res.headers["content-disposition"]
    eda_body = eda_res.json()
    assert eda_body["upload_id"] == upload_id
    assert eda_body["dataset"]["filename"] == "students.csv"
    for field in ("statistics", "correlations", "chart_recommendations", "figures"):
        assert field in eda_body["eda"]
    assert len(eda_body["eda"]["figures"]) > 0
    json.dumps(eda_body, allow_nan=False)

    # Original file remains completely unchanged
    assert (config.UPLOAD_DIR / upload_id / "source.csv").read_bytes() == csv_bytes


def test_download_cleaned_xlsx_and_json_formats(client):
    # JSON
    json_bytes = json.dumps([
        {"item": "Pen", "price": 1.5},
        {"item": "Pen", "price": 1.5},
        {"item": "Book", "price": 5.0},
    ]).encode("utf-8")
    json_id = _upload_bytes(client, "orders.json", json_bytes, "application/json")
    recs_json = client.post(f"/api/v1/uploads/{json_id}/analyze").json()["recommendations"]
    dup_json = next(r for r in recs_json if r["issue"] == "duplicate_records")
    client.post(f"/api/v1/uploads/{json_id}/clean", json={"approved_recommendation_ids": [dup_json["id"]]})

    res_json = client.get(f"/api/v1/uploads/{json_id}/exports/cleaned")
    assert res_json.status_code == 200
    assert res_json.headers["content-type"].startswith("application/json")
    assert "cleaned_orders.json" in res_json.headers["content-disposition"]
    assert len(res_json.json()) == 2

    # XLSX
    xlsx_bytes = _make_xlsx_bytes([
        ["item", "price"],
        ["Pen", 1.5],
        ["Pen", 1.5],
        ["Book", 5.0],
    ])
    xlsx_id = _upload_bytes(
        client,
        "orders.xlsx",
        xlsx_bytes,
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    recs_xlsx = client.post(f"/api/v1/uploads/{xlsx_id}/analyze").json()["recommendations"]
    dup_xlsx = next(r for r in recs_xlsx if r["issue"] == "duplicate_records")
    client.post(f"/api/v1/uploads/{xlsx_id}/clean", json={"approved_recommendation_ids": [dup_xlsx["id"]]})

    res_xlsx = client.get(f"/api/v1/uploads/{xlsx_id}/exports/cleaned")
    assert res_xlsx.status_code == 200
    assert (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        in res_xlsx.headers["content-type"]
    )
    assert "cleaned_orders.xlsx" in res_xlsx.headers["content-disposition"]
    wb = load_workbook(io.BytesIO(res_xlsx.content), read_only=True)
    assert len(list(wb.active.iter_rows(values_only=True))) == 3
    wb.close()


def test_exports_return_404_when_missing_analysis_or_cleaning(client):
    upload_id = _upload_bytes(client, "raw.csv", b"a,b\n1,2\n", "text/csv")

    assert client.get(f"/api/v1/uploads/{upload_id}/exports/cleaned").status_code == 404
    assert client.get(f"/api/v1/uploads/{upload_id}/exports/report").status_code == 404
    assert client.get(f"/api/v1/uploads/{upload_id}/exports/eda").status_code == 404

    # After analysis, reports work, cleaned is still 404 until cleaned
    assert client.post(f"/api/v1/uploads/{upload_id}/analyze").status_code == 200
    assert client.get(f"/api/v1/uploads/{upload_id}/exports/report").status_code == 200
    assert client.get(f"/api/v1/uploads/{upload_id}/exports/eda").status_code == 200
    assert client.get(f"/api/v1/uploads/{upload_id}/exports/cleaned").status_code == 404


def test_corrupted_analysis_json_returns_500(client):
    upload_id = _upload_bytes(client, "raw.csv", b"a,b\n1,2\n", "text/csv")
    report_dir = config.REPORTS_DIR / upload_id
    report_dir.mkdir(parents=True, exist_ok=True)
    (report_dir / "analysis.json").write_text("{corrupted json", encoding="utf-8")

    assert client.get(f"/api/v1/uploads/{upload_id}/exports/report").status_code == 500
    assert client.get(f"/api/v1/uploads/{upload_id}/exports/eda").status_code == 500


def test_invalid_and_missing_upload_ids_and_header_sanitization(client):
    for suffix in ("cleaned", "report", "eda"):
        assert client.get(f"/api/v1/uploads/not-a-uuid/exports/{suffix}").status_code == 400
        assert client.get(f"/api/v1/uploads/..%2Fsecret/exports/{suffix}").status_code in {400, 404}
        assert client.get(f"/api/v1/uploads/{uuid4()}/exports/{suffix}").status_code == 404

    assert sanitize_download_stem('evil"\r\nX-Injected: yes.csv') == "evil_X-Injected_yes"
    assert sanitize_download_stem("../../secret.csv") == "secret"
    assert sanitize_download_stem("   .csv") == "dataset"


def test_non_finite_values_in_saved_analysis_are_strict_json_safe(client):
    upload_id = _upload_bytes(client, "nan.csv", b"a,b\n1,2\n", "text/csv")
    report_dir = config.REPORTS_DIR / upload_id
    report_dir.mkdir(parents=True, exist_ok=True)
    (report_dir / "analysis.json").write_text(
        '{"dataset":{"filename":"nan.csv"},"quality_report":{"x":NaN},"eda":{"y":Infinity}}',
        encoding="utf-8",
    )

    rep = client.get(f"/api/v1/uploads/{upload_id}/exports/report")
    assert rep.status_code == 200
    assert rep.json()["quality_report"]["x"] is None
    json.dumps(rep.json(), allow_nan=False)

    eda = client.get(f"/api/v1/uploads/{upload_id}/exports/eda")
    assert eda.status_code == 200
    assert eda.json()["eda"]["y"] is None
    json.dumps(eda.json(), allow_nan=False)
