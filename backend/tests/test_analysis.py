import io
import json
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook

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


def _upload_bytes(client: TestClient, filename: str, content: bytes, mime: str) -> str:
    res = client.post(
        "/api/v1/uploads",
        files={"file": (filename, content, mime)},
    )
    assert res.status_code == 200, res.text
    return res.json()["upload_id"]


def test_analyze_csv_full_integration(client):
    csv_bytes = (
        "name,age,marks\n"
        "Rahul,20,85\n"
        "Priya,21,92\n"
        "Aman,22,76\n"
        "Neha,21,90\n"
        "Rahul,20,85\n"
        "Arjun,23,1000\n"
        "Sana,,81\n"
    ).encode("utf-8")

    upload_id = _upload_bytes(client, "my_students.csv", csv_bytes, "text/csv")
    response = client.post(f"/api/v1/uploads/{upload_id}/analyze")
    assert response.status_code == 200, response.text

    body = response.json()

    # Expected top-level sections
    for key in (
        "upload_id",
        "dataset",
        "schema",
        "validation",
        "profiling",
        "duplicates",
        "eda",
        "recommendations",
        "quality_report",
    ):
        assert key in body

    # Original filename preserved (not source.csv)
    assert body["upload_id"] == upload_id
    assert body["dataset"]["filename"] == "my_students.csv"
    assert body["dataset"]["total_records"] == 7
    assert body["dataset"]["columns"] == ["name", "age", "marks"]

    # Validation excludes valid_records
    assert "valid_records" not in body["validation"]
    assert "valid_count" in body["validation"]
    assert "invalid_count" in body["validation"]
    assert "invalid_records_preview" in body["validation"]

    # Profiling present for numeric columns
    assert "age" in body["profiling"]["columns"]
    assert "marks" in body["profiling"]["columns"]
    assert body["profiling"]["columns"]["marks"]["statistics"]["mean"] is not None

    # Default exact duplicate detection across all columns
    assert body["duplicates"]["status"] == "completed"
    assert body["duplicates"]["mode"] == "exact"
    assert body["duplicates"]["keys"] == ["name", "age", "marks"]
    assert body["duplicates"]["duplicate_count"] == 1

    # EDA statistics, correlations, chart recommendations, and separately served figures
    assert "statistics" in body["eda"]
    assert "correlations" in body["eda"]
    assert len(body["eda"]["chart_recommendations"]) > 0
    assert len(body["eda"]["figure_ids"]) > 0
    assert body["eda"]["figures"] == {}
    for fig_id in body["eda"]["figure_ids"]:
        fig_res = client.get(f"/api/v1/uploads/{upload_id}/figures/{fig_id}")
        assert fig_res.status_code == 200, fig_res.text
        fig = fig_res.json()["figure"]
        assert isinstance(fig, dict)
        assert "data" in fig
        assert "layout" in fig

    # Recommendations retain stable IDs
    assert len(body["recommendations"]) >= 1
    assert all(rec["id"].startswith("REC-") for rec in body["recommendations"])

    # Strict JSON serialization
    strict_text = json.dumps(body, allow_nan=False)
    assert len(strict_text) > 0

    # Persisted canonical report stores profiling/recommendations once & excludes embedded figures
    report_path = config.REPORTS_DIR / upload_id / "analysis.json"
    assert report_path.is_file()
    persisted = json.loads(report_path.read_text(encoding="utf-8"))
    assert persisted["upload_id"] == upload_id
    assert "valid_records" not in persisted["validation"]
    assert "profiling" not in persisted["quality_report"]
    assert "recommendations" not in persisted["quality_report"]
    assert persisted["eda"]["figures"] == {}
    # API response still includes reconstructed quality_report fields
    assert "profiling" in body["quality_report"]
    assert "recommendations" in body["quality_report"]

    # Original uploaded file unchanged
    source_path = config.UPLOAD_DIR / upload_id / "source.csv"
    assert source_path.read_bytes() == csv_bytes


def test_analyze_xlsx_dataset(client):
    xlsx_bytes = _make_xlsx_bytes(
        [
            ["product", "price", "qty"],
            ["Apple", 1.5, 10],
            ["Banana", 0.5, 20],
            ["Orange", 2.0, 15],
            ["Apple", 1.5, 10],
        ],
        sheet_name="Sales",
    )
    upload_id = _upload_bytes(
        client,
        "sales_data.xlsx",
        xlsx_bytes,
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    response = client.post(
        f"/api/v1/uploads/{upload_id}/analyze",
        json={"sheet_name": "Sales"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["dataset"]["filename"] == "sales_data.xlsx"
    assert body["dataset"]["total_records"] == 4
    assert body["duplicates"]["status"] == "completed"
    assert body["duplicates"]["duplicate_count"] == 1
    json.dumps(body, allow_nan=False)


def test_analyze_json_dataset(client):
    records = [
        {"city": "Delhi", "temp": 32.5},
        {"city": "Mumbai", "temp": 29.0},
        {"city": "Chennai", "temp": 34.0},
        {"city": "Delhi", "temp": 32.5},
    ]
    json_bytes = json.dumps(records).encode("utf-8")
    upload_id = _upload_bytes(client, "weather.json", json_bytes, "application/json")

    response = client.post(f"/api/v1/uploads/{upload_id}/analyze")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["dataset"]["filename"] == "weather.json"
    assert body["dataset"]["total_records"] == 4
    assert body["duplicates"]["status"] == "completed"
    assert body["duplicates"]["duplicate_count"] == 1
    json.dumps(body, allow_nan=False)


def test_custom_duplicate_keys_and_validation(client):
    csv_bytes = (
        "id,name,score\n"
        "1,Alice,80\n"
        "1,Alice,95\n"
        "2,Bob,70\n"
    ).encode("utf-8")
    upload_id = _upload_bytes(client, "scores.csv", csv_bytes, "text/csv")

    # Default exact mode: row 1 and row 2 differ on score -> 0 duplicates
    res_exact = client.post(f"/api/v1/uploads/{upload_id}/analyze")
    assert res_exact.status_code == 200
    assert res_exact.json()["duplicates"]["mode"] == "exact"
    assert res_exact.json()["duplicates"]["duplicate_count"] == 0

    # Selected-key mode on ["id"]: row 1 and row 2 collide -> 1 duplicate (replaces previous report)
    res_keys = client.post(
        f"/api/v1/uploads/{upload_id}/analyze",
        json={"duplicate_keys": ["id"]},
    )
    assert res_keys.status_code == 200
    assert res_keys.json()["duplicates"]["mode"] == "selected_keys"
    assert res_keys.json()["duplicates"]["keys"] == ["id"]
    assert res_keys.json()["duplicates"]["duplicate_count"] == 1

    # Persisted report reflects the latest analysis run
    persisted = json.loads(
        (config.REPORTS_DIR / upload_id / "analysis.json").read_text(encoding="utf-8")
    )
    assert persisted["duplicates"]["mode"] == "selected_keys"
    assert persisted["duplicates"]["duplicate_count"] == 1

    # Unknown duplicate key column rejected with 400
    res_unknown = client.post(
        f"/api/v1/uploads/{upload_id}/analyze",
        json={"duplicate_keys": ["nonexistent_col"]},
    )
    assert res_unknown.status_code == 400

    # Invalid/empty duplicate_keys payload rejected with 422
    res_empty = client.post(
        f"/api/v1/uploads/{upload_id}/analyze",
        json={"duplicate_keys": []},
    )
    assert res_empty.status_code == 422

    res_blank = client.post(
        f"/api/v1/uploads/{upload_id}/analyze",
        json={"duplicate_keys": ["   "]},
    )
    assert res_blank.status_code == 422


def test_invalid_and_missing_upload_ids(client):
    assert client.post("/api/v1/uploads/not-a-uuid/analyze").status_code == 400
    assert client.post(f"/api/v1/uploads/{uuid4()}/analyze").status_code == 404


def test_analyze_invalid_and_empty_datasets(client):
    empty_id = _upload_bytes(client, "empty.json", b"[]", "application/json")
    assert client.post(f"/api/v1/uploads/{empty_id}/analyze").status_code == 400

    bad_json_id = _upload_bytes(client, "bad.json", b"{broken", "application/json")
    assert client.post(f"/api/v1/uploads/{bad_json_id}/analyze").status_code == 400

    bad_csv_id = _upload_bytes(client, "bad.csv", b"a,b\n1,2,3\n", "text/csv")
    assert client.post(f"/api/v1/uploads/{bad_csv_id}/analyze").status_code == 400


def test_invalid_records_preview_capped_at_20(client, monkeypatch):
    from backend.app.services import analysis_service

    csv_bytes = b"name,age\nAlice,20\n"
    upload_id = _upload_bytes(client, "sample.csv", csv_bytes, "text/csv")

    fake_invalid = [
        {"row_index": i, "record": {"name": f"u{i}", "age": "x"}, "errors": ["err"]}
        for i in range(1, 36)
    ]

    class FakeAnalyzer:
        def __init__(self, config_path=None, batch_size=1000, **kwargs):
            pass

        def analyze(
            self,
            file_path,
            sheet_name=None,
            _rows=None,
            validation_summary_only=False,
            max_invalid_records=None,
        ):
            return {
                "dataset": {"filename": "source.csv", "total_records": 35, "columns": ["name", "age"]},
                "schema": {"name": {"type": "string", "required": False}, "age": {"type": "string", "required": False}},
                "validation": {
                    "valid_records": [{"name": "ok", "age": "20"}],
                    "invalid_records": fake_invalid,
                    "valid_count": 1,
                    "invalid_count": 35,
                },
                "profiling": {"total_records": 35, "columns": {}},
                "duplicates": {"duplicate_count": 0, "unique_records": 35, "skipped_records": 0, "status": "completed"},
                "eda": {"statistics": {}, "correlations": {}, "chart_recommendations": [], "figures": {}},
                "recommendations": [],
                "quality_report": {"report_version": "1.0", "summary": {}, "duplicate_statistics": {}},
            }

    monkeypatch.setattr(analysis_service, "DataAnalyzer", FakeAnalyzer)

    res = client.post(f"/api/v1/uploads/{upload_id}/analyze")
    assert res.status_code == 200
    validation = res.json()["validation"]
    assert "valid_records" not in validation
    assert validation["invalid_count"] == 35
    assert len(validation["invalid_records_preview"]) == 20


def test_multiple_duplicate_keys_recommendation_and_cleaning(client):
    csv_bytes = (
        "email,dept,score\n"
        "a@example.com,Eng,80\n"
        "a@example.com,Eng,95\n"
        "a@example.com,Sales,90\n"
        "b@example.com,Eng,70\n"
    ).encode("utf-8")
    upload_id = _upload_bytes(client, "employees.csv", csv_bytes, "text/csv")

    # Multiple custom duplicate keys: (email, dept) -> only row 2 duplicates row 1
    res_multi = client.post(
        f"/api/v1/uploads/{upload_id}/analyze",
        json={"duplicate_keys": ["email", "dept"]},
    )
    assert res_multi.status_code == 200, res_multi.text
    body = res_multi.json()
    assert body["duplicates"]["mode"] == "selected_keys"
    assert body["duplicates"]["keys"] == ["email", "dept"]
    assert body["duplicates"]["duplicate_count"] == 1
    assert body["duplicates"]["duplicate_row_indices"] == [2]

    dup_rec = next(r for r in body["recommendations"] if r["issue"] == "duplicate_records")
    assert dup_rec["row_indices"] == [2]

    # Cleaning removes the exact duplicate row identified by the custom keys
    clean_res = client.post(
        f"/api/v1/uploads/{upload_id}/clean",
        json={"approved_recommendation_ids": [dup_rec["id"]]},
    )
    assert clean_res.status_code == 200, clean_res.text
    assert clean_res.json()["original_records"] == 4
    assert clean_res.json()["cleaned_records"] == 3


def test_schema_overrides_types_required_and_bounds(client):
    csv_bytes = (
        "name,age,score,active\n"
        "Alice,20,85.5,true\n"
        "Bob,unknown,120.0,false\n"
        ",15,-5.0,maybe\n"
        "Dave,25,90.0,true\n"
    ).encode("utf-8")
    upload_id = _upload_bytes(client, "schema_test.csv", csv_bytes, "text/csv")

    res = client.post(
        f"/api/v1/uploads/{upload_id}/analyze",
        json={
            "duplicate_keys": ["name"],
            "schema_overrides": {
                "name": {"type": "string", "required": True},
                "age": {"type": "integer", "required": True, "min": 18, "max": 60},
                "score": {"type": "float", "min": 0, "max": 100},
                "active": {"type": "boolean"},
            },
        },
    )
    assert res.status_code == 200, res.text
    body = res.json()

    # Inferred vs final merged schema
    assert body["inferred_schema"]["age"] == "string"
    assert body["schema"]["age"]["type"] == "integer"
    assert body["schema"]["age"]["required"] is True
    assert body["schema"]["age"]["min"] == 18.0
    assert body["schema"]["age"]["max"] == 60.0
    assert body["schema"]["score"]["type"] == "float"
    assert body["schema"]["active"]["type"] == "boolean"
    assert body["schema"]["name"]["required"] is True

    # Validation detects invalid types, required missing, and min/max violations
    assert body["validation"]["valid_count"] == 2
    assert body["validation"]["invalid_count"] == 2

    # Duplicate keys still respected
    assert body["duplicates"]["mode"] == "selected_keys"
    assert body["duplicates"]["keys"] == ["name"]

    # Range violation recommendation generated for score
    issues = {r["issue"] for r in body["recommendations"]}
    assert "range_violation" in issues
    assert "invalid_type" in issues


def test_schema_overrides_validation_errors_and_isolation(client):
    csv_bytes = (
        "name,age\n"
        "Alice,20\n"
        "Bob,25\n"
    ).encode("utf-8")
    upload_a = _upload_bytes(client, "a.csv", csv_bytes, "text/csv")
    upload_b = _upload_bytes(client, "b.csv", csv_bytes, "text/csv")

    # min > max rejected (422)
    assert client.post(
        f"/api/v1/uploads/{upload_a}/analyze",
        json={"schema_overrides": {"age": {"type": "integer", "min": 50, "max": 10}}},
    ).status_code == 422

    # Invalid type rejected (422)
    assert client.post(
        f"/api/v1/uploads/{upload_a}/analyze",
        json={"schema_overrides": {"age": {"type": "datetime"}}},
    ).status_code == 422

    # Unknown column rejected (400)
    assert client.post(
        f"/api/v1/uploads/{upload_a}/analyze",
        json={"schema_overrides": {"nonexistent": {"type": "string"}}},
    ).status_code == 400

    # Non-numeric min/max rejected (422)
    assert client.post(
        f"/api/v1/uploads/{upload_a}/analyze",
        json={"schema_overrides": {"age": {"type": "integer", "min": "abc"}}},
    ).status_code == 422

    # Boolean min/max rejected (422)
    assert client.post(
        f"/api/v1/uploads/{upload_a}/analyze",
        json={"schema_overrides": {"age": {"type": "integer", "min": True}}},
    ).status_code == 422

    # min/max on string column rejected (400 when inferred type is string, 422 when explicit)
    assert client.post(
        f"/api/v1/uploads/{upload_a}/analyze",
        json={"schema_overrides": {"name": {"type": "string", "min": 0}}},
    ).status_code == 422
    assert client.post(
        f"/api/v1/uploads/{upload_a}/analyze",
        json={"schema_overrides": {"name": {"min": 0}}},
    ).status_code == 400

    # Overrides on upload A do NOT leak to upload B
    assert client.post(
        f"/api/v1/uploads/{upload_a}/analyze",
        json={"schema_overrides": {"age": {"type": "float", "required": True, "min": 0}}},
    ).status_code == 200

    res_b = client.post(f"/api/v1/uploads/{upload_b}/analyze")
    assert res_b.status_code == 200
    assert res_b.json()["schema"]["age"]["type"] == "integer"
    assert res_b.json()["schema"]["age"]["required"] is False
    assert "min" not in res_b.json()["schema"]["age"]


def test_outlier_config_defaults_and_custom_thresholds(client):
    csv_bytes = (
        "name,val\n"
        "A,10\nB,11\nC,10\nD,12\nE,11\nF,10\nG,11\nH,18\nI,10\nJ,11\n"
    ).encode("utf-8")
    upload_a = _upload_bytes(client, "out_a.csv", csv_bytes, "text/csv")
    upload_b = _upload_bytes(client, "out_b.csv", csv_bytes, "text/csv")

    # 1. Omitted outlier_config uses engine defaults
    res_default = client.post(f"/api/v1/uploads/{upload_a}/analyze")
    assert res_default.status_code == 200, res_default.text
    body_def = res_default.json()
    assert body_def["outlier_config"] == {
        "iqr_multiplier": 1.5,
        "zscore_threshold": 3.0,
        "modified_zscore_threshold": 3.5,
    }
    anomalies_def = body_def["profiling"]["columns"]["val"]["anomalies"]
    assert anomalies_def["zscore"]["threshold"] == 3.0
    assert anomalies_def["modified_zscore"]["threshold"] == 3.5
    assert anomalies_def["zscore"]["count"] == 0

    # 2. Custom thresholds affect profiling and outlier recommendations
    res_custom = client.post(
        f"/api/v1/uploads/{upload_a}/analyze",
        json={
            "duplicate_keys": ["name"],
            "schema_overrides": {"val": {"type": "float"}},
            "outlier_config": {
                "iqr_multiplier": 0.5,
                "zscore_threshold": 1.5,
                "modified_zscore_threshold": 2.0,
            },
        },
    )
    assert res_custom.status_code == 200, res_custom.text
    body_c = res_custom.json()
    assert body_c["outlier_config"] == {
        "iqr_multiplier": 0.5,
        "zscore_threshold": 1.5,
        "modified_zscore_threshold": 2.0,
    }
    anomalies_c = body_c["profiling"]["columns"]["val"]["anomalies"]
    assert anomalies_c["zscore"]["threshold"] == 1.5
    assert anomalies_c["zscore"]["count"] >= 1
    assert anomalies_c["modified_zscore"]["threshold"] == 2.0
    assert anomalies_c["modified_zscore"]["count"] >= 1
    assert anomalies_c["iqr"]["count"] >= 1
    assert body_c["duplicates"]["mode"] == "selected_keys"
    assert body_c["schema"]["val"]["type"] == "float"

    # 3. Persisted analysis.json records actual thresholds
    persisted = json.loads(
        (config.REPORTS_DIR / upload_a / "analysis.json").read_text(encoding="utf-8")
    )
    assert persisted["outlier_config"]["zscore_threshold"] == 1.5

    # 4. Separate upload B remains completely isolated with default thresholds
    res_b = client.post(f"/api/v1/uploads/{upload_b}/analyze")
    assert res_b.status_code == 200
    assert res_b.json()["outlier_config"]["zscore_threshold"] == 3.0


def test_outlier_config_validation_rejections(client):
    csv_bytes = b"name,val\nA,10\nB,11\nC,12\nD,13\n"
    upload_id = _upload_bytes(client, "val.csv", csv_bytes, "text/csv")

    # Zero threshold
    assert client.post(
        f"/api/v1/uploads/{upload_id}/analyze",
        json={"outlier_config": {"iqr_multiplier": 0}},
    ).status_code == 422

    # Negative threshold
    assert client.post(
        f"/api/v1/uploads/{upload_id}/analyze",
        json={"outlier_config": {"zscore_threshold": -1.5}},
    ).status_code == 422

    # Non-finite value
    assert client.post(
        f"/api/v1/uploads/{upload_id}/analyze",
        json={"outlier_config": {"modified_zscore_threshold": "inf"}},
    ).status_code == 422

    # Boolean value
    assert client.post(
        f"/api/v1/uploads/{upload_id}/analyze",
        json={"outlier_config": {"iqr_multiplier": True}},
    ).status_code == 422

    # Unknown field
    assert client.post(
        f"/api/v1/uploads/{upload_id}/analyze",
        json={"outlier_config": {"unknown_param": 2.0}},
    ).status_code == 422


def test_eda_config_defaults_and_custom_visualizations(client):
    csv_bytes = (
        "dept,age,marks\n"
        "Eng,20,85\nEng,22,90\nSales,21,76\nSales,23,88\nHR,25,92\nHR,24,80\n"
    ).encode("utf-8")
    upload_a = _upload_bytes(client, "eda_a.csv", csv_bytes, "text/csv")
    upload_b = _upload_bytes(client, "eda_b.csv", csv_bytes, "text/csv")

    # 1. Omitted eda_config preserves defaults
    res_def = client.post(f"/api/v1/uploads/{upload_a}/analyze")
    assert res_def.status_code == 200, res_def.text
    body_def = res_def.json()
    assert body_def["eda_config"]["histogram_bins"] == 30
    assert body_def["eda_config"]["bar_top_n"] == 20
    assert body_def["eda_config"]["pie_top_n"] == 8
    assert body_def["eda_config"]["correlation_method"] == "pearson"
    assert len(body_def["eda"]["figure_ids"]) > 0

    # 2. Custom chart selection, bins, bar/pie limits, scatter color, and spearman heatmap
    res_custom = client.post(
        f"/api/v1/uploads/{upload_a}/analyze",
        json={
            "duplicate_keys": ["dept", "age"],
            "schema_overrides": {"age": {"type": "integer"}},
            "outlier_config": {"iqr_multiplier": 1.5},
            "eda_config": {
                "enabled_charts": ["histogram", "bar", "scatter", "correlation_heatmap"],
                "histogram_bins": 10,
                "bar_top_n": 2,
                "pie_top_n": 2,
                "scatter_color_column": "dept",
                "correlation_method": "spearman",
            },
        },
    )
    assert res_custom.status_code == 200, res_custom.text
    body_c = res_custom.json()
    fig_ids = body_c["eda"]["figure_ids"]

    # Disabled charts are NOT generated
    assert not any(k.startswith("box__") for k in fig_ids)
    assert not any(k.startswith("pie__") for k in fig_ids)

    def _fetch_fig(prefix: str) -> dict:
        fid = next(k for k in fig_ids if k.startswith(prefix))
        r = client.get(f"/api/v1/uploads/{upload_a}/figures/{fid}")
        assert r.status_code == 200, r.text
        return r.json()["figure"]

    # Histogram bins passed through
    hist_fig = _fetch_fig("histogram__")
    assert hist_fig["data"][0]["nbinsx"] == 10

    # Bar top_n=2 applied
    bar_fig = _fetch_fig("bar__")
    assert len(bar_fig["data"][0]["x"]) == 2

    # Spearman heatmap title reflects selected method
    heatmap_fig = _fetch_fig("correlation_heatmap__")
    assert "Spearman" in heatmap_fig["layout"]["title"]["text"]

    # Both pearson and spearman correlation data still returned
    assert "pearson" in body_c["eda"]["correlations"]
    assert "spearman" in body_c["eda"]["correlations"]

    # Scatter plot grouped by dept (multiple traces)
    scatter_fig = _fetch_fig("scatter__")
    assert len(scatter_fig["data"]) == 3

    # Upload B remains isolated with defaults
    res_b = client.post(f"/api/v1/uploads/{upload_b}/analyze")
    assert res_b.status_code == 200
    assert res_b.json()["eda_config"]["correlation_method"] == "pearson"
    assert any(k.startswith("box__") for k in res_b.json()["eda"]["figure_ids"])


def test_eda_config_validation_rejections(client):
    csv_bytes = b"dept,age,marks\nEng,20,85\nSales,22,90\n"
    upload_id = _upload_bytes(client, "eda_val.csv", csv_bytes, "text/csv")

    # Invalid chart type
    assert client.post(
        f"/api/v1/uploads/{upload_id}/analyze",
        json={"eda_config": {"enabled_charts": ["radar"]}},
    ).status_code == 422

    # Duplicate chart selections
    assert client.post(
        f"/api/v1/uploads/{upload_id}/analyze",
        json={"eda_config": {"enabled_charts": ["histogram", "histogram"]}},
    ).status_code == 422

    # Zero / negative / overly large / boolean
    assert client.post(
        f"/api/v1/uploads/{upload_id}/analyze",
        json={"eda_config": {"histogram_bins": 0}},
    ).status_code == 422
    assert client.post(
        f"/api/v1/uploads/{upload_id}/analyze",
        json={"eda_config": {"bar_top_n": -5}},
    ).status_code == 422
    assert client.post(
        f"/api/v1/uploads/{upload_id}/analyze",
        json={"eda_config": {"histogram_bins": 500}},
    ).status_code == 422
    assert client.post(
        f"/api/v1/uploads/{upload_id}/analyze",
        json={"eda_config": {"pie_top_n": 1}},
    ).status_code == 422
    assert client.post(
        f"/api/v1/uploads/{upload_id}/analyze",
        json={"eda_config": {"histogram_bins": True}},
    ).status_code == 422

    # Invalid correlation method
    assert client.post(
        f"/api/v1/uploads/{upload_id}/analyze",
        json={"eda_config": {"correlation_method": "kendall"}},
    ).status_code == 422

    # Unknown scatter color column
    assert client.post(
        f"/api/v1/uploads/{upload_id}/analyze",
        json={"eda_config": {"scatter_color_column": "missing_col"}},
    ).status_code == 400


def test_figure_endpoint_security_and_legacy_compatibility(client):
    csv_bytes = b"name,age\nAlice,20\nBob,25\n"
    upload_id = _upload_bytes(client, "fig_sec.csv", csv_bytes, "text/csv")
    client.post(f"/api/v1/uploads/{upload_id}/analyze")

    # Missing figure returns 404
    assert client.get(f"/api/v1/uploads/{upload_id}/figures/nonexistent_chart").status_code == 404

    # Invalid figure ID / path traversal rejected
    assert client.get(f"/api/v1/uploads/{upload_id}/figures/..%2Fanalysis").status_code in {400, 404}
    assert client.get(f"/api/v1/uploads/{upload_id}/figures/bad.name").status_code == 400
    assert client.get("/api/v1/uploads/not-a-uuid/figures/histogram__age").status_code == 400

    # Legacy analysis.json with embedded figures remains readable by figure endpoint
    legacy_id = _upload_bytes(client, "legacy.csv", csv_bytes, "text/csv")
    report_dir = config.REPORTS_DIR / legacy_id
    report_dir.mkdir(parents=True, exist_ok=True)
    legacy_report = {
        "upload_id": legacy_id,
        "dataset": {"filename": "legacy.csv", "total_records": 2, "columns": ["name", "age"]},
        "profiling": {"total_records": 2},
        "recommendations": [{"id": "REC-001"}],
        "quality_report": {"report_version": "1.0", "summary": {}, "profiling": {"total_records": 2}, "recommendations": [{"id": "REC-001"}]},
        "eda": {
            "statistics": {},
            "correlations": {},
            "chart_recommendations": [],
            "figures": {"histogram__age": {"data": [{"x": [20, 25], "type": "histogram"}], "layout": {}}},
        },
    }
    (report_dir / "analysis.json").write_text(json.dumps(legacy_report), encoding="utf-8")

    legacy_fig = client.get(f"/api/v1/uploads/{legacy_id}/figures/histogram__age")
    assert legacy_fig.status_code == 200
    assert legacy_fig.json()["figure"]["data"][0]["type"] == "histogram"
    assert client.get(f"/api/v1/uploads/{legacy_id}/exports/report").status_code == 200
    assert "histogram__age" in client.get(f"/api/v1/uploads/{legacy_id}/exports/eda").json()["eda"]["figures"]


def test_internal_type_error_is_not_retried_or_swallowed(client, monkeypatch):
    from backend.app.services import analysis_service

    csv_bytes = b"name,age\nAlice,20\n"
    upload_id = _upload_bytes(client, "type_err.csv", csv_bytes, "text/csv")
    call_count = 0

    class FailingAnalyzer:
        def __init__(self, config_path=None, batch_size=1000, **kwargs):
            pass

        def analyze(
            self,
            file_path,
            sheet_name=None,
            _rows=None,
            validation_summary_only=False,
            max_invalid_records=None,
        ):
            nonlocal call_count
            call_count += 1
            raise TypeError("internal type mismatch bug")

    monkeypatch.setattr(analysis_service, "DataAnalyzer", FailingAnalyzer)

    res = client.post(f"/api/v1/uploads/{upload_id}/analyze")
    assert res.status_code == 500
    assert call_count == 1