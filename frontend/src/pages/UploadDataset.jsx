import { useRef, useState } from "react";
import {
  ACCEPTED_EXTENSIONS,
  MAX_UPLOAD_SIZE_MB,
  fetchDatasetPreview,
  fetchWorkbookSheets,
  getApiErrorMessage,
  uploadDatasetFile,
} from "../api/datasets";
import { useAuth } from "../context/AuthContext";
import { useDataset } from "../context/DatasetContext";

function formatBytes(bytes) {
  if (typeof bytes !== "number" || Number.isNaN(bytes)) return "—";
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

function formatCell(value) {
  if (value === null || value === undefined || value === "") {
    return <span className="cell-muted">—</span>;
  }
  if (typeof value === "object") {
    return JSON.stringify(value);
  }
  return String(value);
}

export default function UploadDataset() {
  const { quota, setQuota, refreshQuota } = useAuth();
  const quotaExhausted = Boolean(quota && quota.remaining <= 0);
  const {
    uploadedDataset,
    setUploadedDataset,
    previewData,
    setPreviewData,
    availableSheets,
    setAvailableSheets,
    selectedSheetName,
    setSelectedSheetName,
    clearDataset,
  } = useDataset();

  const fileInputRef = useRef(null);
  const [isDragging, setIsDragging] = useState(false);
  const [isUploading, setIsUploading] = useState(false);
  const [uploadProgress, setUploadProgress] = useState(0);
  const [isLoadingPreview, setIsLoadingPreview] = useState(false);
  const [uploadError, setUploadError] = useState(null);
  const [previewError, setPreviewError] = useState(null);

  const loadPreviewForUpload = async (uploadId, sheetName = null) => {
    setIsLoadingPreview(true);
    setPreviewError(null);
    setPreviewData(null);

    try {
      const preview = await fetchDatasetPreview(uploadId, 5, sheetName);
      setPreviewData(preview);
    } catch (err) {
      setPreviewError(
        getApiErrorMessage(err, "Unable to load dataset preview.")
      );
    } finally {
      setIsLoadingPreview(false);
    }
  };

  const handleFile = async (file) => {
    if (!file || isUploading || quotaExhausted) return;

    setUploadError(null);
    setPreviewError(null);
    setUploadProgress(0);
    setIsUploading(true);

    try {
      const uploadResult = await uploadDatasetFile(file, (percent) => {
        setUploadProgress(percent);
      });

      setUploadProgress(100);
      setUploadedDataset(uploadResult);
      refreshQuota();
      setPreviewData(null);
      setIsUploading(false);

      let initialSheet = null;
      if (uploadResult.file_type === "xlsx") {
        try {
          const sheetInfo = await fetchWorkbookSheets(uploadResult.upload_id);
          setAvailableSheets(sheetInfo.sheets || []);
          initialSheet = sheetInfo.active_sheet || null;
          setSelectedSheetName(initialSheet);
        } catch (err) {
          setPreviewError(
            getApiErrorMessage(
              err,
              "Uploaded successfully, but failed to read worksheet names."
            )
          );
          return;
        }
      }

      await loadPreviewForUpload(uploadResult.upload_id, initialSheet);
    } catch (err) {
      if (err?.response?.status === 429 && err?.response?.data?.daily_limit != null) {
        setQuota({
          daily_limit: err.response.data.daily_limit,
          used: err.response.data.used,
          remaining: err.response.data.remaining,
          quota_date: err.response.data.quota_date,
          resets_at: err.response.data.resets_at,
        });
      }
      setUploadError(
        getApiErrorMessage(err, "Unable to upload the selected dataset.")
      );
      setUploadProgress(0);
      setIsUploading(false);
    } finally {
      if (fileInputRef.current) {
        fileInputRef.current.value = "";
      }
    }
  };

  const handleSheetChange = async (event) => {
    const nextSheet = event.target.value;
    if (!uploadedDataset?.upload_id || !nextSheet) return;
    setSelectedSheetName(nextSheet);
    await loadPreviewForUpload(uploadedDataset.upload_id, nextSheet);
  };

  const handleInputChange = (event) => {
    const file = event.target.files?.[0];
    if (file) {
      handleFile(file);
    }
  };

  const handleDragOver = (event) => {
    event.preventDefault();
    if (!isUploading) {
      setIsDragging(true);
    }
  };

  const handleDragLeave = (event) => {
    event.preventDefault();
    setIsDragging(false);
  };

  const handleDrop = (event) => {
    event.preventDefault();
    setIsDragging(false);
    if (isUploading) return;
    const file = event.dataTransfer.files?.[0];
    if (file) {
      handleFile(file);
    }
  };

  const handleReset = () => {
    clearDataset();
    setUploadError(null);
    setPreviewError(null);
    setUploadProgress(0);
    if (fileInputRef.current) {
      fileInputRef.current.value = "";
    }
  };

  const isXlsx = uploadedDataset?.file_type === "xlsx";

  return (
    <div>
      <div className="page-header page-header-row">
        <div>
          <h2 className="page-title">Upload Dataset</h2>
          <p className="page-subtitle">
            Upload a CSV, XLSX, or JSON dataset to inspect its columns and first
            rows. Maximum file size: {MAX_UPLOAD_SIZE_MB} MB. Uploads expire
            automatically after 24 hours.
          </p>
        </div>
        {quota && (
          <span className={`chip${quotaExhausted ? " status-warning" : ""}`}>
            Daily uploads: <strong>{quota.used} / {quota.daily_limit}</strong>
          </span>
        )}

        {uploadedDataset && !isUploading && (
          <button
            type="button"
            className="btn btn-secondary"
            onClick={handleReset}
          >
            Upload Another Dataset
          </button>
        )}
      </div>

      {!uploadedDataset && (
        <section className="card">
          <div
            className={`dropzone${isDragging ? " dragging" : ""}${
              isUploading ? " disabled" : ""
            }`}
            onDragOver={handleDragOver}
            onDragLeave={handleDragLeave}
            onDrop={handleDrop}
          >
            <input
              ref={fileInputRef}
              type="file"
              accept={ACCEPTED_EXTENSIONS.join(",")}
              onChange={handleInputChange}
              disabled={isUploading}
              className="file-input-hidden"
              aria-label="Choose dataset file"
            />

            <p className="dropzone-title">
              {isUploading
                ? "Uploading dataset..."
                : "Drag and drop your dataset here"}
            </p>
            <p className="dropzone-meta">
              Accepted formats: CSV, XLSX, JSON · Maximum size:{" "}
              {MAX_UPLOAD_SIZE_MB} MB
            </p>

            <button
              type="button"
              className="btn btn-primary"
              disabled={isUploading}
              onClick={() => fileInputRef.current?.click()}
            >
              {isUploading ? "Uploading..." : "Browse Files"}
            </button>

            {isUploading && (
              <div className="progress-wrapper" aria-live="polite">
                <div className="progress-track">
                  <div
                    className="progress-bar"
                    style={{ width: `${uploadProgress}%` }}
                  />
                </div>
                <span className="progress-label">{uploadProgress}%</span>
              </div>
            )}
          </div>

          {uploadError && (
            <div className="alert alert-error" role="alert">
              {uploadError}
            </div>
          )}
        </section>
      )}

      {uploadedDataset && (
        <>
          {quotaExhausted && (
        <div className="alert alert-warning" role="status" style={{ marginBottom: 16 }}>
          Daily upload limit reached ({quota.used} / {quota.daily_limit}). Your
          quota resets at{" "}
          <strong>
            {quota.resets_at
              ? new Date(quota.resets_at).toLocaleString()
              : "next midnight (Asia/Kolkata)"}
          </strong>
          .
        </div>
      )}

      <section className="card">
            <div className="section-header-row">
              <h3 className="card-title">Uploaded File</h3>
              <span className="status-badge status-success">
                {uploadedDataset.status}
              </span>
            </div>

            <div className="meta-grid">
              <div className="meta-item">
                <span className="meta-label">Original Filename</span>
                <span className="meta-value">{uploadedDataset.filename}</span>
              </div>
              <div className="meta-item">
                <span className="meta-label">Upload ID</span>
                <span className="meta-value meta-mono">
                  {uploadedDataset.upload_id}
                </span>
              </div>
              <div className="meta-item">
                <span className="meta-label">File Type</span>
                <span className="meta-value">
                  {String(uploadedDataset.file_type || "").toUpperCase()}
                </span>
              </div>
              <div className="meta-item">
                <span className="meta-label">Size</span>
                <span className="meta-value">
                  {formatBytes(uploadedDataset.size_bytes)}
                </span>
              </div>
            </div>

            {isXlsx && availableSheets.length > 0 && (
              <div className="strategy-controls">
                <div className="strategy-field" style={{ minWidth: 240 }}>
                  <label htmlFor="xlsx-sheet-select" className="meta-label">
                    Excel Worksheet ({availableSheets.length} available)
                  </label>
                  <select
                    id="xlsx-sheet-select"
                    className="form-control"
                    value={selectedSheetName || ""}
                    disabled={isLoadingPreview}
                    onChange={handleSheetChange}
                  >
                    {availableSheets.map((sheet) => (
                      <option key={sheet} value={sheet}>
                        {sheet}
                      </option>
                    ))}
                  </select>
                  <span className="field-help">
                    This worksheet will be used for preview, analysis, cleaning,
                    and comparison.
                  </span>
                </div>
              </div>
            )}
          </section>

          {quotaExhausted && (
        <div className="alert alert-warning" role="status" style={{ marginBottom: 16 }}>
          Daily upload limit reached ({quota.used} / {quota.daily_limit}). Your
          quota resets at{" "}
          <strong>
            {quota.resets_at
              ? new Date(quota.resets_at).toLocaleString()
              : "next midnight (Asia/Kolkata)"}
          </strong>
          .
        </div>
      )}

      <section className="card">
            <div className="section-header-row">
              <h3 className="card-title">
                Dataset Preview
                {isXlsx && selectedSheetName ? ` — ${selectedSheetName}` : ""}
              </h3>
              {previewData && (
                <span className="card-text">
                  Showing {previewData.returned_rows} row
                  {previewData.returned_rows === 1 ? "" : "s"} ·{" "}
                  {previewData.total_columns} column
                  {previewData.total_columns === 1 ? "" : "s"}
                </span>
              )}
            </div>

            {isLoadingPreview && (
              <p className="card-text">Loading dataset preview...</p>
            )}

            {previewError && (
              <div className="alert alert-error" role="alert">
                {previewError}
              </div>
            )}

            {previewData && !isLoadingPreview && (
              <>
                {previewData.columns.length === 0 ? (
                  <p className="card-text">
                    This dataset is empty and contains no columns to preview.
                  </p>
                ) : (
                  <>
                    <div className="chip-list">
                      {previewData.columns.map((column) => (
                        <span key={column} className="chip">
                          {column}
                        </span>
                      ))}
                    </div>

                    <div className="table-scroll">
                      <table className="data-table">
                        <thead>
                          <tr>
                            {previewData.columns.map((column) => (
                              <th key={column}>{column}</th>
                            ))}
                          </tr>
                        </thead>
                        <tbody>
                          {previewData.preview.map((row, rowIndex) => (
                            <tr key={rowIndex}>
                              {previewData.columns.map((column) => (
                                <td key={column}>{formatCell(row[column])}</td>
                              ))}
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  </>
                )}
              </>
            )}
          </section>
        </>
      )}
    </div>
  );
}
