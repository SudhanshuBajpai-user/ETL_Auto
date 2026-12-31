import io
import json
from pathlib import Path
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


def _make_xlsx_bytes(rows: list[list]) -> bytes:
    wb = Workbook()
    ws = wb.active
    for row in rows:
        ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf.read()


def test_root_endpoint(client):
    response = client.get("/")
    assert response.status_code == 200
    assert "message" in response.json()


def test_health_endpoint(client):
    response = client.get("/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "healthy"


def test_dataset_metadata_endpoint(client):
    response = client.post(
        "/api/v1/datasets/metadata",
        json={"dataset_name": "students", "description": "Sample dataset"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["dataset_name"] == "students"
    assert body["description"] == "Sample dataset"


def test_upload_csv_and_metadata_layout(client):
    csv_bytes = b"name,age,marks\nAman,21,85\nPriya,22,92\n"
    response = client.post(
        "/api/v1/uploads",
        files={"file": ("students.csv", csv_bytes, "text/csv")},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["filename"] == "students.csv"
    assert body["file_type"] == "csv"
    assert body["size_bytes"] == len(csv_bytes)
    assert body["status"] == "uploaded"

    upload_dir = config.UPLOAD_DIR / body["upload_id"]
    assert (upload_dir / "source.csv").read_bytes() == csv_bytes
    metadata = json.loads((upload_dir / "metadata.json").read_text(encoding="utf-8"))
    assert metadata["original_filename"] == "students.csv"
    assert metadata["stored_filename"] == "source.csv"
    assert metadata["extension"] == ".csv"
    assert metadata["size_bytes"] == len(csv_bytes)


def test_upload_unsupported_extension(client):
    response = client.post(
        "/api/v1/uploads",
        files={"file": ("notes.txt", b"hello", "text/plain")},
    )
    assert response.status_code == 415
    assert list(config.UPLOAD_DIR.iterdir()) == []


def test_upload_empty_file_rejected(client):
    response = client.post(
        "/api/v1/uploads",
        files={"file": ("empty.csv", b"", "text/csv")},
    )
    assert response.status_code == 400
    assert list(config.UPLOAD_DIR.iterdir()) == []


def test_upload_size_limit_exceeded_cleans_up(client, monkeypatch):
    monkeypatch.setattr(config, "MAX_UPLOAD_SIZE_MB", 1)
    monkeypatch.setattr(config, "MAX_UPLOAD_SIZE_BYTES", 50)

    response = client.post(
        "/api/v1/uploads",
        files={"file": ("big.csv", b"a" * 100, "text/csv")},
    )
    assert response.status_code == 413
    assert list(config.UPLOAD_DIR.iterdir()) == []


def test_upload_invalid_xlsx_rejected(client):
    response = client.post(
        "/api/v1/uploads",
        files={
            "file": (
                "fake.xlsx",
                b"not a real zip workbook",
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
        },
    )
    assert response.status_code == 400
    assert list(config.UPLOAD_DIR.iterdir()) == []


def test_preview_csv_default_and_custom_limit(client):
    lines = ["name,age,marks"] + [f"User{i},{20 + i},{70 + i}" for i in range(8)]
    csv_bytes = ("\n".join(lines) + "\n").encode("utf-8")

    upload_id = client.post(
        "/api/v1/uploads",
        files={"file": ("users.csv", csv_bytes, "text/csv")},
    ).json()["upload_id"]

    # Default limit is 5
    res_default = client.get(f"/api/v1/uploads/{upload_id}/preview")
    assert res_default.status_code == 200
    body = res_default.json()
    assert body["columns"] == ["name", "age", "marks"]
    assert body["total_columns"] == 3
    assert body["limit"] == 5
    assert body["returned_rows"] == 5
    assert len(body["preview"]) == 5
    assert body["preview"][0]["name"] == "User0"

    # Custom limit
    res_custom = client.get(f"/api/v1/uploads/{upload_id}/preview?limit=3")
    assert res_custom.status_code == 200
    assert res_custom.json()["returned_rows"] == 3

    # Original file remains unchanged
    source_path = config.UPLOAD_DIR / upload_id / "source.csv"
    assert source_path.read_bytes() == csv_bytes


def test_preview_json_and_xlsx(client):
    json_bytes = json.dumps([
        {"name": "Aman", "score": 91},
        {"name": "Neha", "score": 88},
    ]).encode("utf-8")
    json_id = client.post(
        "/api/v1/uploads",
        files={"file": ("data.json", json_bytes, "application/json")},
    ).json()["upload_id"]

    res_json = client.get(f"/api/v1/uploads/{json_id}/preview")
    assert res_json.status_code == 200
    assert res_json.json()["columns"] == ["name", "score"]
    assert res_json.json()["returned_rows"] == 2

    xlsx_bytes = _make_xlsx_bytes([
        ["name", "age"],
        ["Rahul", 20],
        ["Meera", 23],
    ])
    xlsx_id = client.post(
        "/api/v1/uploads",
        files={
            "file": (
                "people.xlsx",
                xlsx_bytes,
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
        },
    ).json()["upload_id"]

    res_xlsx = client.get(f"/api/v1/uploads/{xlsx_id}/preview")
    assert res_xlsx.status_code == 200
    assert res_xlsx.json()["columns"] == ["name", "age"]
    assert res_xlsx.json()["preview"][0] == {"name": "Rahul", "age": 20}


def test_preview_empty_json_dataset(client):
    upload_id = client.post(
        "/api/v1/uploads",
        files={"file": ("empty.json", b"[]", "application/json")},
    ).json()["upload_id"]

    res = client.get(f"/api/v1/uploads/{upload_id}/preview")
    assert res.status_code == 200
    body = res.json()
    assert body["columns"] == []
    assert body["total_columns"] == 0
    assert body["preview"] == []
    assert body["returned_rows"] == 0


def test_preview_malformed_json_and_csv(client):
    bad_json_id = client.post(
        "/api/v1/uploads",
        files={"file": ("bad.json", b"{not valid json", "application/json")},
    ).json()["upload_id"]
    res_json = client.get(f"/api/v1/uploads/{bad_json_id}/preview")
    assert res_json.status_code == 400

    bad_csv_id = client.post(
        "/api/v1/uploads",
        files={"file": ("bad.csv", b"a,b\n1,2,3\n", "text/csv")},
    ).json()["upload_id"]
    res_csv = client.get(f"/api/v1/uploads/{bad_csv_id}/preview")
    assert res_csv.status_code == 400


def test_preview_invalid_and_missing_upload_id(client):
    res_invalid = client.get("/api/v1/uploads/not-a-uuid/preview")
    assert res_invalid.status_code == 400

    res_traversal = client.get("/api/v1/uploads/..%2F..%2Fsecret/preview")
    assert res_traversal.status_code in {400, 404}

    res_missing = client.get(f"/api/v1/uploads/{uuid4()}/preview")
    assert res_missing.status_code == 404
