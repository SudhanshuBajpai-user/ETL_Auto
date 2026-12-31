import { useCallback, useEffect, useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import {
  fetchDatasetPreview,
  fetchUserUploads,
  fetchWorkbookSheets,
  getApiErrorMessage,
} from "../api/datasets";
import { useDataset } from "../context/DatasetContext";

const PAGE_SIZE = 20;

function formatBytes(bytes) {
  if (typeof bytes !== "number" || Number.isNaN(bytes)) return "—";
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

function formatTimestamp(iso) {
  if (!iso) return "—";
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? "—" : d.toLocaleString();
}

function formatRemaining(expiresIso) {
  if (!expiresIso) return "—";
  const diffMs = new Date(expiresIso).getTime() - Date.now();
  if (Number.isNaN(diffMs)) return "—";
  if (diffMs <= 0) return "Expired";
  const totalMinutes = Math.floor(diffMs / 60000);
  const hours = Math.floor(totalMinutes / 60);
  const minutes = totalMinutes % 60;
  if (hours > 0) return `${hours}h ${minutes}m remaining`;
  return `${minutes}m remaining`;
}

function formatCell(value) {
  if (value === null || value === undefined || value === "") {
    return <span className="cell-muted">—</span>;
  }
  if (typeof value === "object") return JSON.stringify(value);
  return String(value);
}

export default function MyUploads() {
  const navigate = useNavigate();
  const { setUploadedDataset, setPreviewData, setAvailableSheets, setSelectedSheetName } =
    useDataset();

  const [items, setItems] = useState([]);
  const [total, setTotal] = useState(0);
  const [offset, setOffset] = useState(0);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);

  const [selectedUpload, setSelectedUpload] = useState(null);
  const [sheets, setSheets] = useState([]);
  const [sheetName, setSheetName] = useState(null);
  const [preview, setPreview] = useState(null);
  const [previewLoading, setPreviewLoading] = useState(false);
  const [previewError, setPreviewError] = useState(null);

  const loadUploads = useCallback(async (nextOffset = 0) => {
    setLoading(true);
    setError(null);
    try {
      const data = await fetchUserUploads(PAGE_SIZE, nextOffset);
      setItems(Array.isArray(data?.items) ? data.items : []);
      setTotal(typeof data?.total === "number" ? data.total : 0);
      setOffset(nextOffset);
    } catch (err) {
      setError(getApiErrorMessage(err, "Unable to load your uploaded files."));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    loadUploads(0);
  }, [loadUploads]);

  const loadPreview = async (upload, targetSheet = null) => {
    setPreviewLoading(true);
    setPreviewError(null);
    setPreview(null);
    try {
      const data = await fetchDatasetPreview(upload.upload_id, 5, targetSheet);
      setPreview(data);
    } catch (err) {
      const status = err?.response?.status;
      setPreviewError(
        status === 410
          ? "This upload has expired and is no longer available."
          : getApiErrorMessage(err, "Unable to load preview for this upload.")
      );
      if (status === 410 || status === 404) {
        loadUploads(offset);
      }
    } finally {
      setPreviewLoading(false);
    }
  };

  const handleView = async (upload) => {
    setSelectedUpload(upload);
    setSheets([]);
    setSheetName(null);
    setPreview(null);
    setPreviewError(null);

    let initialSheet = upload.selected_sheet || null;
    if (upload.file_type === "xlsx") {
      try {
        const info = await fetchWorkbookSheets(upload.upload_id);
        const list = Array.isArray(info?.sheets) ? info.sheets : [];
        setSheets(list);
        initialSheet =
          initialSheet && list.includes(initialSheet)
            ? initialSheet
            : info?.active_sheet || list[0] || null;
        setSheetName(initialSheet);
      } catch (err) {
        const status = err?.response?.status;
        setPreviewError(
          status === 410
            ? "This upload has expired and is no longer available."
            : getApiErrorMessage(err, "Unable to inspect workbook sheets.")
        );
        if (status === 410 || status === 404) {
          loadUploads(offset);
        }
        return;
      }
    }

    await loadPreview(upload, initialSheet);
  };

  const handleSheetChange = async (event) => {
    const next = event.target.value;
    setSheetName(next);
    if (selectedUpload) {
      await loadPreview(selectedUpload, next);
    }
  };

  const handleOpenWorkspace = (upload) => {
    setUploadedDataset({
      upload_id: upload.upload_id,
      filename: upload.filename,
      file_type: upload.file_type,
      size_bytes: upload.file_size,
      status: upload.status,
      uploaded_at: upload.uploaded_at,
    });
    if (preview && selectedUpload?.upload_id === upload.upload_id) {
      setPreviewData(preview);
      if (sheets.length > 0) setAvailableSheets(sheets);
      if (sheetName) setSelectedSheetName(sheetName);
    }
    navigate("/analysis");
  };

  const hasPrev = offset > 0;
  const hasNext = offset + PAGE_SIZE < total;

  return (
    <div>
      <div className="page-header page-header-row">
        <div>
          <h2 className="page-title">My Uploads</h2>
          <p className="page-subtitle">
            View and preview datasets you have uploaded. Each upload expires and
            is deleted automatically <strong>24 hours</strong> after upload.
          </p>
        </div>

        <div className="button-group">
          <button
            type="button"
            className="btn btn-secondary btn-sm"
            onClick={() => loadUploads(offset)}
            disabled={loading}
          >
            Refresh
          </button>
          <Link to="/upload" className="btn btn-primary btn-sm">
            Upload Dataset
          </Link>
        </div>
      </div>

      {error && (
        <div className="alert alert-error" role="alert" style={{ marginBottom: 16 }}>
          {error}
        </div>
      )}

      <section className="card">
        {loading ? (
          <p className="card-text">Loading your uploads...</p>
        ) : items.length === 0 ? (
          <div className="empty-state" style={{ padding: "32px 16px" }}>
            <span className="empty-state-badge">No Active Uploads</span>
            <h3>No Uploaded Files Found</h3>
            <p>
              You have no active uploads. Upload a CSV, XLSX, or JSON dataset to
              begin analyzing it.
            </p>
            <Link to="/upload" className="btn btn-primary" style={{ marginTop: 14 }}>
              Upload Dataset
            </Link>
          </div>
        ) : (
          <>
            <div className="table-scroll">
              <table className="data-table">
                <thead>
                  <tr>
                    <th>Filename</th>
                    <th>Format</th>
                    <th>Size</th>
                    <th>Uploaded</th>
                    <th>Expires</th>
                    <th>Status</th>
                    <th>Actions</th>
                  </tr>
                </thead>
                <tbody>
                  {items.map((item) => (
                    <tr key={item.upload_id}>
                      <td>
                        <strong>{item.filename}</strong>
                      </td>
                      <td>
                        <span className="chip">
                          {String(item.file_type || "").toUpperCase()}
                        </span>
                      </td>
                      <td>{formatBytes(item.file_size)}</td>
                      <td>{formatTimestamp(item.uploaded_at)}</td>
                      <td>
                        <div>{formatTimestamp(item.expires_at)}</div>
                        <div className="cell-muted" style={{ fontSize: 11 }}>
                          {formatRemaining(item.expires_at)}
                        </div>
                      </td>
                      <td>
                        <span className="status-badge status-success">
                          {item.status}
                        </span>
                      </td>
                      <td>
                        <div className="button-group">
                          <button
                            type="button"
                            className="btn btn-secondary btn-sm"
                            onClick={() => handleView(item)}
                          >
                            View Preview
                          </button>
                          <button
                            type="button"
                            className="btn btn-primary btn-sm"
                            onClick={() => handleOpenWorkspace(item)}
                          >
                            Open Workspace
                          </button>
                        </div>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>

            <div className="export-card-footer">
              <span className="card-text" style={{ fontSize: 13 }}>
                Showing {offset + 1}–{Math.min(offset + items.length, total)} of{" "}
                {total}
              </span>
              <div className="button-group">
                <button
                  type="button"
                  className="btn btn-secondary btn-sm"
                  disabled={!hasPrev || loading}
                  onClick={() => loadUploads(Math.max(0, offset - PAGE_SIZE))}
                >
                  Previous
                </button>
                <button
                  type="button"
                  className="btn btn-secondary btn-sm"
                  disabled={!hasNext || loading}
                  onClick={() => loadUploads(offset + PAGE_SIZE)}
                >
                  Next
                </button>
              </div>
            </div>
          </>
        )}
      </section>

      {selectedUpload && (
        <section className="card" style={{ marginTop: 16 }}>
          <div className="section-header-row">
            <div>
              <h3 className="card-title">
                Preview: {selectedUpload.filename}
              </h3>
              <p className="card-text" style={{ fontSize: 12 }}>
                {String(selectedUpload.file_type || "").toUpperCase()} ·{" "}
                {formatBytes(selectedUpload.file_size)} · Expires{" "}
                {formatTimestamp(selectedUpload.expires_at)}
              </p>
            </div>
            <div className="button-group">
              <button
                type="button"
                className="btn btn-primary btn-sm"
                onClick={() => handleOpenWorkspace(selectedUpload)}
              >
                Open in Analysis
              </button>
              <button
                type="button"
                className="btn btn-secondary btn-sm"
                onClick={() => setSelectedUpload(null)}
              >
                Close
              </button>
            </div>
          </div>

          {sheets.length > 0 && (
            <div className="strategy-field" style={{ maxWidth: 260, marginTop: 12 }}>
              <label htmlFor="my-uploads-sheet" className="meta-label">
                Worksheet
              </label>
              <select
                id="my-uploads-sheet"
                className="form-control"
                value={sheetName || ""}
                onChange={handleSheetChange}
              >
                {sheets.map((s) => (
                  <option key={s} value={s}>
                    {s}
                  </option>
                ))}
              </select>
            </div>
          )}

          {previewLoading && (
            <p className="card-text" style={{ marginTop: 12 }}>
              Loading preview...
            </p>
          )}

          {previewError && (
            <div className="alert alert-error" role="alert" style={{ marginTop: 12 }}>
              {previewError}
            </div>
          )}

          {preview && !previewLoading && (
            <div className="table-scroll" style={{ marginTop: 12 }}>
              <table className="data-table">
                <thead>
                  <tr>
                    {(preview.columns || []).map((col) => (
                      <th key={col}>{col}</th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {(preview.preview || []).map((row, idx) => (
                    <tr key={idx}>
                      {(preview.columns || []).map((col) => (
                        <td key={col}>{formatCell(row?.[col])}</td>
                      ))}
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </section>
      )}
    </div>
  );
}
