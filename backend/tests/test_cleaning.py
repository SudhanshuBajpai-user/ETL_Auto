import csv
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


def test_clean_csv_approved_recommendations_full_integration(client):
    csv_bytes = (
        "name,age,marks\n"
        "Rahul,20,85\n"
        "Priya,,92\n"
        "Aman,22,76\n"
        "Rahul,20,85\n"
        "Neha,21,90\n"
    ).encode("utf-8")

    upload_id = _upload_bytes(client, "students.csv", csv_bytes, "text/csv")
    analysis = client.post(f"/api/v1/uploads/{upload_id}/analyze").json()
    recs = analysis["recommendations"]

    missing_rec = next(r for r in recs if r["issue"] == "missing_values" and r["column"] == "age")
    dup_rec = next(r for r in recs if r["issue"] == "duplicate_records")

    # Approve both missing fill and duplicate removal
    res = client.post(
        f"/api/v1/uploads/{upload_id}/clean",
        json={"approved_recommendation_ids": [missing_rec["id"], dup_rec["id"]]},
    )
    assert res.status_code == 200, res.text
    body = res.json()

    assert body["upload_id"] == upload_id
    assert body["original_filename"] == "students.csv"
    assert body["cleaned_filename"] == "cleaned.csv"
    assert body["approved_recommendation_ids"] == [missing_rec["id"], dup_rec["id"]]
    assert body["original_records"] == 5
    assert body["cleaned_records"] == 4
    assert len(body["applied_transformations"]) == 2
    assert len(body["transformation_log"]) == 2

    # Cleaned CSV exists under processed/{upload_id}/cleaned.csv
    cleaned_path = config.PROCESSED_DIR / upload_id / "cleaned.csv"
    assert cleaned_path.is_file()
    with cleaned_path.open("r", encoding="utf-8-sig", newline="") as handle:
        cleaned_rows = list(csv.DictReader(handle))
    assert len(cleaned_rows) == 4
    assert all(row["age"].strip() != "" for row in cleaned_rows)

    # Cleaning metadata persisted under reports/{upload_id}/cleaning.json
    cleaning_meta_path = config.REPORTS_DIR / upload_id / "cleaning.json"
    assert cleaning_meta_path.is_file()
    meta = json.loads(cleaning_meta_path.read_text(encoding="utf-8"))
    assert meta["upload_id"] == upload_id
    assert meta["original_records"] == 5
    assert meta["cleaned_records"] == 4
    assert meta["cleaned_filename"] == "cleaned.csv"
    assert "cleaned_at" in meta

    # Original file completely unchanged
    source_path = config.UPLOAD_DIR / upload_id / "source.csv"
    assert source_path.read_bytes() == csv_bytes


def test_only_approved_recommendations_applied_and_repeated_clean_starts_from_original(client):
    csv_bytes = (
        "name,age,marks\n"
        "Rahul,20,85\n"
        "Priya,,92\n"
        "Rahul,20,85\n"
        "Neha,21,90\n"
    ).encode("utf-8")

    upload_id = _upload_bytes(client, "data.csv", csv_bytes, "text/csv")
    recs = client.post(f"/api/v1/uploads/{upload_id}/analyze").json()["recommendations"]

    missing_rec = next(r for r in recs if r["issue"] == "missing_values" and r["column"] == "age")
    dup_rec = next(r for r in recs if r["issue"] == "duplicate_records")

    # First clean: approve ONLY duplicate removal (missing age must remain blank)
    res1 = client.post(
        f"/api/v1/uploads/{upload_id}/clean",
        json={"approved_recommendation_ids": [dup_rec["id"]]},
    )
    assert res1.status_code == 200
    assert res1.json()["original_records"] == 4
    assert res1.json()["cleaned_records"] == 3

    cleaned_path = config.PROCESSED_DIR / upload_id / "cleaned.csv"
    with cleaned_path.open("r", encoding="utf-8-sig", newline="") as handle:
        rows1 = list(csv.DictReader(handle))
    assert any(r["age"].strip() == "" for r in rows1)

    # Second clean: approve ONLY missing fill (starts from original 4 rows, so duplicates stay!)
    res2 = client.post(
        f"/api/v1/uploads/{upload_id}/clean",
        json={"approved_recommendation_ids": [missing_rec["id"]]},
    )
    assert res2.status_code == 200
    assert res2.json()["original_records"] == 4
    assert res2.json()["cleaned_records"] == 4

    with cleaned_path.open("r", encoding="utf-8-sig", newline="") as handle:
        rows2 = list(csv.DictReader(handle))
    assert len(rows2) == 4
    assert all(r["age"].strip() != "" for r in rows2)


def test_clean_preserves_xlsx_and_json_formats(client):
    # JSON format preserved
    json_bytes = json.dumps([
        {"name": "A", "score": 10},
        {"name": "B", "score": None},
        {"name": "A", "score": 10},
    ]).encode("utf-8")
    json_id = _upload_bytes(client, "scores.json", json_bytes, "application/json")
    json_recs = client.post(f"/api/v1/uploads/{json_id}/analyze").json()["recommendations"]
    dup_json = next(r for r in json_recs if r["issue"] == "duplicate_records")

    res_json = client.post(
        f"/api/v1/uploads/{json_id}/clean",
        json={"approved_recommendation_ids": [dup_json["id"]]},
    )
    assert res_json.status_code == 200
    assert res_json.json()["cleaned_filename"] == "cleaned.json"
    cleaned_json_path = config.PROCESSED_DIR / json_id / "cleaned.json"
    assert len(json.loads(cleaned_json_path.read_text(encoding="utf-8"))) == 2

    # XLSX format preserved
    xlsx_bytes = _make_xlsx_bytes([
        ["name", "score"],
        ["A", 10],
        ["B", 20],
        ["A", 10],
    ])
    xlsx_id = _upload_bytes(
        client,
        "scores.xlsx",
        xlsx_bytes,
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    xlsx_recs = client.post(f"/api/v1/uploads/{xlsx_id}/analyze").json()["recommendations"]
    dup_xlsx = next(r for r in xlsx_recs if r["issue"] == "duplicate_records")

    res_xlsx = client.post(
        f"/api/v1/uploads/{xlsx_id}/clean",
        json={"approved_recommendation_ids": [dup_xlsx["id"]]},
    )
    assert res_xlsx.status_code == 200
    assert res_xlsx.json()["cleaned_filename"] == "cleaned.xlsx"
    cleaned_xlsx_path = config.PROCESSED_DIR / xlsx_id / "cleaned.xlsx"
    wb = load_workbook(cleaned_xlsx_path, read_only=True)
    assert len(list(wb.active.iter_rows(values_only=True))) == 3  # header + 2 rows
    wb.close()


def test_reject_unknown_and_duplicate_recommendation_ids(client):
    csv_bytes = b"name,age\nRahul,20\nRahul,20\n"
    upload_id = _upload_bytes(client, "dup.csv", csv_bytes, "text/csv")
    client.post(f"/api/v1/uploads/{upload_id}/analyze")

    # Unknown ID
    res_unknown = client.post(
        f"/api/v1/uploads/{upload_id}/clean",
        json={"approved_recommendation_ids": ["REC-999"]},
    )
    assert res_unknown.status_code == 400

    # Duplicate IDs in request
    res_dup = client.post(
        f"/api/v1/uploads/{upload_id}/clean",
        json={"approved_recommendation_ids": ["REC-001", "REC-001"]},
    )
    assert res_dup.status_code == 422

    # Empty list
    res_empty = client.post(
        f"/api/v1/uploads/{upload_id}/clean",
        json={"approved_recommendation_ids": []},
    )
    assert res_empty.status_code == 422


def test_reject_clean_without_prior_analysis_and_invalid_ids(client):
    csv_bytes = b"name,age\nRahul,20\n"
    upload_id = _upload_bytes(client, "un_analyzed.csv", csv_bytes, "text/csv")

    res_no_analysis = client.post(
        f"/api/v1/uploads/{upload_id}/clean",
        json={"approved_recommendation_ids": ["REC-001"]},
    )
    assert res_no_analysis.status_code == 404

    assert client.post(
        "/api/v1/uploads/not-a-uuid/clean",
        json={"approved_recommendation_ids": ["REC-001"]},
    ).status_code == 400

    assert client.post(
        f"/api/v1/uploads/{uuid4()}/clean",
        json={"approved_recommendation_ids": ["REC-001"]},
    ).status_code == 404


def test_unsupported_recommendation_action_fails_clearly(client):
    # Dataset with a statistical outlier -> engine suggests "review_outliers" (not auto-executable)
    csv_bytes = (
        "name,score\n"
        "A,10\nB,11\nC,10\nD,12\nE,11\nF,10\nG,11\nH,1000\n"
    ).encode("utf-8")
    upload_id = _upload_bytes(client, "outliers.csv", csv_bytes, "text/csv")
    recs = client.post(f"/api/v1/uploads/{upload_id}/analyze").json()["recommendations"]
    outlier_rec = next(r for r in recs if r["issue"] == "statistical_outlier")

    res = client.post(
        f"/api/v1/uploads/{upload_id}/clean",
        json={"approved_recommendation_ids": [outlier_rec["id"]]},
    )
    assert res.status_code == 400
    assert "unsupported" in res.json()["detail"].lower()
    # No partial output written
    assert not (config.PROCESSED_DIR / upload_id / "cleaned.csv").exists()
    assert not (config.REPORTS_DIR / upload_id / "cleaning.json").exists()


def test_dataset_without_recommendations_rejects_unknown_id(client):
    csv_bytes = b"name,age\nRahul,20\nPriya,21\n"
    upload_id = _upload_bytes(client, "clean.csv", csv_bytes, "text/csv")
    analysis = client.post(f"/api/v1/uploads/{upload_id}/analyze").json()
    assert analysis["recommendations"] == []

    res = client.post(
        f"/api/v1/uploads/{upload_id}/clean",
        json={"approved_recommendation_ids": ["REC-001"]},
    )
    assert res.status_code == 400


def test_configurable_numeric_mean_median_and_constant_imputation(client):
    csv_bytes = (
        "name,age,score\n"
        "A,20,10\n"
        "B,20,20\n"
        "C,50,30\n"
        "D,,\n"
    ).encode("utf-8")
    upload_id = _upload_bytes(client, "nums.csv", csv_bytes, "text/csv")
    analysis = client.post(f"/api/v1/uploads/{upload_id}/analyze").json()
    recs = analysis["recommendations"]

    age_rec = next(r for r in recs if r["issue"] == "missing_values" and r["column"] == "age")
    score_rec = next(r for r in recs if r["issue"] == "missing_values" and r["column"] == "score")

    # 1. Mean for age (mean of 20,20,50 = 30), Median for score (median of 10,20,30 = 20)
    res_mean_med = client.post(
        f"/api/v1/uploads/{upload_id}/clean",
        json={
            "approved_recommendation_ids": [age_rec["id"], score_rec["id"]],
            "cleaning_choices": [
                {"recommendation_id": age_rec["id"], "strategy": "mean"},
                {"recommendation_id": score_rec["id"], "strategy": "median"},
            ],
        },
    )
    assert res_mean_med.status_code == 200, res_mean_med.text
    log = {entry["column"]: entry for entry in res_mean_med.json()["transformation_log"]}
    assert log["age"]["strategy"] == "mean"
    assert log["age"]["replacement"] == 30
    assert log["score"]["strategy"] == "median"
    assert log["score"]["replacement"] == 20

    # 2. Numeric constant imputation (using cleaning_choices alone)
    res_const = client.post(
        f"/api/v1/uploads/{upload_id}/clean",
        json={
            "cleaning_choices": [
                {"recommendation_id": age_rec["id"], "strategy": "constant", "value": 0},
            ],
        },
    )
    assert res_const.status_code == 200, res_const.text
    const_log = res_const.json()["transformation_log"][0]
    assert const_log["strategy"] == "constant"
    assert const_log["replacement"] == 0

    # Original uploaded file remains unchanged
    assert (config.UPLOAD_DIR / upload_id / "source.csv").read_bytes() == csv_bytes


def test_configurable_categorical_mode_and_constant_imputation(client):
    csv_bytes = (
        "dept,city\n"
        "Eng,Delhi\n"
        "Eng,Mumbai\n"
        "Sales,\n"
        ",Pune\n"
    ).encode("utf-8")
    upload_id = _upload_bytes(client, "cats.csv", csv_bytes, "text/csv")
    recs = client.post(f"/api/v1/uploads/{upload_id}/analyze").json()["recommendations"]

    dept_rec = next(r for r in recs if r["issue"] == "missing_values" and r["column"] == "dept")
    city_rec = next(r for r in recs if r["issue"] == "missing_values" and r["column"] == "city")

    res = client.post(
        f"/api/v1/uploads/{upload_id}/clean",
        json={
            "cleaning_choices": [
                {"recommendation_id": dept_rec["id"], "strategy": "mode"},
                {"recommendation_id": city_rec["id"], "strategy": "constant", "value": "Unknown"},
            ],
        },
    )
    assert res.status_code == 200, res.text
    log = {entry["column"]: entry for entry in res.json()["transformation_log"]}
    assert log["dept"]["strategy"] == "mode"
    assert log["dept"]["replacement"] == "Eng"
    assert log["city"]["strategy"] == "constant"
    assert log["city"]["replacement"] == "Unknown"


def test_invalid_cleaning_choices_rejected(client):
    csv_bytes = (
        "name,age\n"
        "A,20\n"
        "B,20\n"
        "C,\n"
        ",25\n"
        "A,20\n"
    ).encode("utf-8")
    upload_id = _upload_bytes(client, "choices.csv", csv_bytes, "text/csv")
    recs = client.post(f"/api/v1/uploads/{upload_id}/analyze").json()["recommendations"]

    name_rec = next(r for r in recs if r["issue"] == "missing_values" and r["column"] == "name")
    age_rec = next(r for r in recs if r["issue"] == "missing_values" and r["column"] == "age")
    dup_rec = next(r for r in recs if r["issue"] == "duplicate_records")

    # Invalid strategy name
    assert client.post(
        f"/api/v1/uploads/{upload_id}/clean",
        json={"cleaning_choices": [{"recommendation_id": age_rec["id"], "strategy": "ffill"}]},
    ).status_code == 422

    # Unsupported strategy for numeric column (mode disallowed for safety)
    assert client.post(
        f"/api/v1/uploads/{upload_id}/clean",
        json={"cleaning_choices": [{"recommendation_id": age_rec["id"], "strategy": "mode"}]},
    ).status_code == 400

    # Unsupported strategy for categorical column (mean)
    assert client.post(
        f"/api/v1/uploads/{upload_id}/clean",
        json={"cleaning_choices": [{"recommendation_id": name_rec["id"], "strategy": "mean"}]},
    ).status_code == 400

    # Missing constant value
    assert client.post(
        f"/api/v1/uploads/{upload_id}/clean",
        json={"cleaning_choices": [{"recommendation_id": age_rec["id"], "strategy": "constant"}]},
    ).status_code == 422

    # Invalid constant value for integer column
    assert client.post(
        f"/api/v1/uploads/{upload_id}/clean",
        json={"cleaning_choices": [{"recommendation_id": age_rec["id"], "strategy": "constant", "value": "abc"}]},
    ).status_code == 400

    # Unknown recommendation ID
    assert client.post(
        f"/api/v1/uploads/{upload_id}/clean",
        json={"cleaning_choices": [{"recommendation_id": "REC-999", "strategy": "median"}]},
    ).status_code == 400

    # Non-missing recommendation ID
    assert client.post(
        f"/api/v1/uploads/{upload_id}/clean",
        json={"cleaning_choices": [{"recommendation_id": dup_rec["id"], "strategy": "median"}]},
    ).status_code == 400

    # Duplicate choice for same recommendation
    assert client.post(
        f"/api/v1/uploads/{upload_id}/clean",
        json={
            "cleaning_choices": [
                {"recommendation_id": age_rec["id"], "strategy": "mean"},
                {"recommendation_id": age_rec["id"], "strategy": "median"},
            ]
        },
    ).status_code == 422

    # Backward compatibility: approved_recommendation_ids only still works
    res_compat = client.post(
        f"/api/v1/uploads/{upload_id}/clean",
        json={"approved_recommendation_ids": [age_rec["id"]]},
    )
    assert res_compat.status_code == 200
    assert res_compat.json()["transformation_log"][0]["strategy"] == "median"


def test_outlier_alternatives_cap_remove_and_keep(client):
    csv_bytes = (
        "name,score\n"
        "A,10.5\nB,11.2\nC,10.1\nD,12.3\nE,11.4\nF,10.2\nG,11.1\nH,1000.5\n"
    ).encode("utf-8")
    upload_id = _upload_bytes(client, "outliers_alt.csv", csv_bytes, "text/csv")
    recs = client.post(f"/api/v1/uploads/{upload_id}/analyze").json()["recommendations"]
    out_rec = next(r for r in recs if r["issue"] == "statistical_outlier")

    # 1. cap_values (succeeds cleanly on float column)
    res_cap = client.post(
        f"/api/v1/uploads/{upload_id}/clean",
        json={
            "recommendation_choices": [
                {"recommendation_id": out_rec["id"], "selected_action": "cap_values"}
            ]
        },
    )
    assert res_cap.status_code == 200, res_cap.text
    assert res_cap.json()["original_records"] == 8
    assert res_cap.json()["cleaned_records"] == 8
    assert res_cap.json()["transformation_log"][0]["action"] == "cap_values"
    assert res_cap.json()["applied_transformations"][0]["selected_from_alternatives"] is True

    # 2. remove_rows
    res_rem = client.post(
        f"/api/v1/uploads/{upload_id}/clean",
        json={
            "recommendation_choices": [
                {"recommendation_id": out_rec["id"], "selected_action": "remove_rows"}
            ]
        },
    )
    assert res_rem.status_code == 200, res_rem.text
    assert res_rem.json()["cleaned_records"] == 7

    # 3. keep
    res_keep = client.post(
        f"/api/v1/uploads/{upload_id}/clean",
        json={
            "recommendation_choices": [
                {"recommendation_id": out_rec["id"], "selected_action": "keep"}
            ]
        },
    )
    assert res_keep.status_code == 200, res_keep.text
    assert res_keep.json()["cleaned_records"] == 8
    assert res_keep.json()["transformation_log"][0]["affected_count"] == 0

    # Original file unchanged
    assert (config.UPLOAD_DIR / upload_id / "source.csv").read_bytes() == csv_bytes


def test_duplicate_alternatives_keep_and_remove(client):
    csv_bytes = (
        "name,score\n"
        "Alice,90\n"
        "Bob,80\n"
        "Alice,90\n"
    ).encode("utf-8")
    upload_id = _upload_bytes(client, "dup_alt.csv", csv_bytes, "text/csv")
    recs = client.post(f"/api/v1/uploads/{upload_id}/analyze").json()["recommendations"]
    dup_rec = next(r for r in recs if r["issue"] == "duplicate_records")

    # keep
    res_keep = client.post(
        f"/api/v1/uploads/{upload_id}/clean",
        json={
            "recommendation_choices": [
                {"recommendation_id": dup_rec["id"], "selected_action": "keep"}
            ]
        },
    )
    assert res_keep.status_code == 200
    assert res_keep.json()["cleaned_records"] == 3

    # remove_rows
    res_rem = client.post(
        f"/api/v1/uploads/{upload_id}/clean",
        json={
            "recommendation_choices": [
                {"recommendation_id": dup_rec["id"], "selected_action": "remove_rows"}
            ]
        },
    )
    assert res_rem.status_code == 200
    assert res_rem.json()["cleaned_records"] == 2


def test_range_violation_and_invalid_type_alternatives(client):
    csv_bytes = (
        "name,age\n"
        "A,20\n"
        "B,25\n"
        "C,200\n"
        "D,bad\n"
    ).encode("utf-8")
    upload_id = _upload_bytes(client, "range_invalid.csv", csv_bytes, "text/csv")

    # Seed analysis.json with engine-shaped range_violation and invalid_type recommendations
    report_dir = config.REPORTS_DIR / upload_id
    report_dir.mkdir(parents=True, exist_ok=True)
    analysis = {
        "upload_id": upload_id,
        "dataset": {"filename": "range_invalid.csv", "total_records": 4, "columns": ["name", "age"]},
        "schema": {
            "name": {"type": "string", "required": False},
            "age": {"type": "integer", "required": False, "min": 0, "max": 120},
        },
        "recommendations": [
            {
                "id": "REC-001",
                "issue": "range_violation",
                "column": "age",
                "message": "age contains values outside configured limits.",
                "suggested_action": "review_values",
                "parameters": {"column": "age", "row_indices": [3]},
                "alternatives": [
                    {"action": "set_missing", "parameters": {"column": "age", "row_indices": [3]}},
                    {"action": "remove_rows", "parameters": {"row_indices": [3]}},
                    {"action": "keep", "parameters": {"column": "age"}},
                ],
            },
            {
                "id": "REC-002",
                "issue": "invalid_type",
                "column": "age",
                "message": "age contains invalid data types.",
                "suggested_action": "replace_invalid_with_missing",
                "parameters": {"column": "age", "row_indices": [4]},
                "alternatives": [
                    {"action": "replace_invalid_with_missing", "parameters": {"column": "age", "row_indices": [4]}},
                    {"action": "remove_rows", "parameters": {"row_indices": [4]}},
                    {"action": "keep", "parameters": {"column": "age"}},
                ],
            },
        ],
    }
    (report_dir / "analysis.json").write_text(json.dumps(analysis), encoding="utf-8")

    # range_violation set_missing + invalid_type replace_invalid_with_missing
    res_null = client.post(
        f"/api/v1/uploads/{upload_id}/clean",
        json={
            "recommendation_choices": [
                {"recommendation_id": "REC-001", "selected_action": "set_missing"},
                {"recommendation_id": "REC-002", "selected_action": "replace_invalid_with_missing"},
            ]
        },
    )
    assert res_null.status_code == 200, res_null.text
    assert res_null.json()["cleaned_records"] == 4
    assert res_null.json()["transformation_log"][0]["action"] == "set_missing"
    assert res_null.json()["transformation_log"][1]["action"] == "replace_invalid_with_missing"

    # range_violation remove_rows + invalid_type remove_rows
    res_rm = client.post(
        f"/api/v1/uploads/{upload_id}/clean",
        json={
            "recommendation_choices": [
                {"recommendation_id": "REC-001", "selected_action": "remove_rows"},
                {"recommendation_id": "REC-002", "selected_action": "remove_rows"},
            ]
        },
    )
    assert res_rm.status_code == 200, res_rm.text
    assert res_rm.json()["cleaned_records"] == 2


def test_invalid_alternative_choices_rejected(client):
    csv_bytes = (
        "name,score\n"
        "A,10\nB,11\nC,10\nD,12\nE,11\nF,10\nG,11\nH,1000\nI,\n"
    ).encode("utf-8")
    upload_id = _upload_bytes(client, "invalid_alt.csv", csv_bytes, "text/csv")
    recs = client.post(f"/api/v1/uploads/{upload_id}/analyze").json()["recommendations"]
    out_rec = next(r for r in recs if r["issue"] == "statistical_outlier")
    miss_rec = next(r for r in recs if r["issue"] == "missing_values")

    # Unknown recommendation ID
    assert client.post(
        f"/api/v1/uploads/{upload_id}/clean",
        json={"recommendation_choices": [{"recommendation_id": "REC-999", "selected_action": "keep"}]},
    ).status_code == 400

    # Action not present in saved alternatives (set_missing is not an outlier alternative)
    assert client.post(
        f"/api/v1/uploads/{upload_id}/clean",
        json={"recommendation_choices": [{"recommendation_id": out_rec["id"], "selected_action": "set_missing"}]},
    ).status_code == 400

    # Unsupported action (review_outliers)
    assert client.post(
        f"/api/v1/uploads/{upload_id}/clean",
        json={"recommendation_choices": [{"recommendation_id": out_rec["id"], "selected_action": "review_outliers"}]},
    ).status_code == 400

    # Duplicate choice in recommendation_choices
    assert client.post(
        f"/api/v1/uploads/{upload_id}/clean",
        json={
            "recommendation_choices": [
                {"recommendation_id": out_rec["id"], "selected_action": "keep"},
                {"recommendation_id": out_rec["id"], "selected_action": "remove_rows"},
            ]
        },
    ).status_code == 422

    # Conflicting choice across cleaning_choices and recommendation_choices
    assert client.post(
        f"/api/v1/uploads/{upload_id}/clean",
        json={
            "cleaning_choices": [{"recommendation_id": miss_rec["id"], "strategy": "median"}],
            "recommendation_choices": [{"recommendation_id": miss_rec["id"], "selected_action": "keep"}],
        },
    ).status_code == 422

    # Rejects client-supplied extra parameters (e.g., lower/upper/row_indices)
    assert client.post(
        f"/api/v1/uploads/{upload_id}/clean",
        json={
            "recommendation_choices": [
                {"recommendation_id": out_rec["id"], "selected_action": "cap_values", "lower": 0, "upper": 50}
            ]
        },
    ).status_code == 422


def test_cleaning_comparison_report_and_get_endpoint(client):
    csv_bytes = (
        "dept,age,score\n"
        "Eng,20,80.5\n"
        "Eng,22,90.5\n"
        "Sales,,75.0\n"
        "Eng,20,80.5\n"
        "HR,24,85.0\n"
    ).encode("utf-8")
    upload_id = _upload_bytes(client, "compare.csv", csv_bytes, "text/csv")

    # Missing comparison before cleaning returns 404
    assert client.get(f"/api/v1/uploads/{upload_id}/cleaning-comparison").status_code == 404

    analysis = client.post(
        f"/api/v1/uploads/{upload_id}/analyze",
        json={
            "duplicate_keys": ["dept", "age", "score"],
            "outlier_config": {"iqr_multiplier": 1.2, "zscore_threshold": 2.5, "modified_zscore_threshold": 3.0},
        },
    ).json()
    recs = analysis["recommendations"]
    missing_rec = next(r for r in recs if r["issue"] == "missing_values" and r["column"] == "age")
    dup_rec = next(r for r in recs if r["issue"] == "duplicate_records")

    # First clean: remove duplicate only -> missing age remains
    res1 = client.post(
        f"/api/v1/uploads/{upload_id}/clean",
        json={"approved_recommendation_ids": [dup_rec["id"]]},
    )
    assert res1.status_code == 200, res1.text
    b1 = res1.json()
    assert b1["comparison_status"] == "completed"
    comp1 = b1["comparison"]
    assert comp1["dataset"]["total_records"] == {"before": 5, "after": 4, "delta": -1}
    assert comp1["dataset"]["rows_removed"] == 1
    assert comp1["quality"]["duplicate_records"] == {"before": 1, "after": 0, "delta": -1}
    assert comp1["quality"]["missing_values"] == {"before": 1, "after": 1, "delta": 0}
    assert comp1["configuration_used"]["outlier_config"] == {
        "iqr_multiplier": 1.2,
        "zscore_threshold": 2.5,
        "modified_zscore_threshold": 3.0,
    }
    assert comp1["configuration_used"]["duplicate_keys"] == ["dept", "age", "score"]
    assert "age" in comp1["columns"]
    assert "dept" in comp1["columns"]
    assert comp1["columns"]["dept"]["unique_count"]["before"] == 3
    assert comp1["columns"]["age"]["mean"]["before"] is not None

    # Second clean: remove duplicate AND fill missing age -> comparison updates
    res2 = client.post(
        f"/api/v1/uploads/{upload_id}/clean",
        json={
            "approved_recommendation_ids": [missing_rec["id"], dup_rec["id"]],
            "cleaning_choices": [{"recommendation_id": missing_rec["id"], "strategy": "median"}],
        },
    )
    assert res2.status_code == 200, res2.text
    comp2 = res2.json()["comparison"]
    assert comp2["quality"]["missing_values"] == {"before": 1, "after": 0, "delta": -1}
    assert comp2["quality"]["duplicate_records"] == {"before": 1, "after": 0, "delta": -1}

    # GET endpoint returns latest persisted comparison
    get_res = client.get(f"/api/v1/uploads/{upload_id}/cleaning-comparison")
    assert get_res.status_code == 200
    assert get_res.json()["quality"]["missing_values"]["after"] == 0

    # Original file remains unchanged
    assert (config.UPLOAD_DIR / upload_id / "source.csv").read_bytes() == csv_bytes


def test_comparison_failure_preserves_cleaned_dataset(client, monkeypatch):
    from backend.app.services import cleaning_service

    csv_bytes = b"name,age\nAlice,20\nAlice,20\nBob,21\n"
    upload_id = _upload_bytes(client, "safe.csv", csv_bytes, "text/csv")
    recs = client.post(f"/api/v1/uploads/{upload_id}/analyze").json()["recommendations"]
    dup_rec = next(r for r in recs if r["issue"] == "duplicate_records")

    def boom(*args, **kwargs):
        raise RuntimeError("Simulated comparison failure")

    monkeypatch.setattr(cleaning_service, "build_cleaning_comparison", boom)

    res = client.post(
        f"/api/v1/uploads/{upload_id}/clean",
        json={"approved_recommendation_ids": [dup_rec["id"]]},
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["comparison_status"] == "failed"
    assert body["comparison"] is None
    assert "Simulated comparison failure" in body["comparison_error"]

    # Cleaned file and cleaning.json are still safely preserved!
    assert (config.PROCESSED_DIR / upload_id / "cleaned.csv").is_file()
    assert (config.REPORTS_DIR / upload_id / "cleaning.json").is_file()
    assert (config.UPLOAD_DIR / upload_id / "source.csv").read_bytes() == csv_bytes