import { useState } from "react";
import { Link } from "react-router-dom";
import {
  downloadCleanedDataset,
  downloadEdaReport,
  downloadQualityReport,
} from "../api/datasets";
import { useDataset } from "../context/DatasetContext";

function getFilenameStem(filename) {
  const base = String(filename || "dataset")
    .replace(/\\/g, "/")
    .split("/")
    .pop();
  const dotIndex = base.lastIndexOf(".");
  return dotIndex > 0 ? base.slice(0, dotIndex) : base;
}

function getExtension(filename, fileType) {
  const base = String(filename || "");
  const dotIndex = base.lastIndexOf(".");
  if (dotIndex > 0) {
    return base.slice(dotIndex).toLowerCase();
  }
  return fileType ? `.${String(fileType).toLowerCase()}` : ".csv";
}

function createInitialExportState() {
  return {
    cleaned: { loading: false, error: null, success: null },
    report: { loading: false, error: null, success: null },
    eda: { loading: false, error: null, success: null },
  };
}

export default function Exports() {
  const {
    uploadedDataset,
    analysisResult,
    cleaningResult,
    activeCleaningJob,
    workspaceAnalysisAvailable,
    workspaceCleaningAvailable,
    isRestoringWorkspace,
  } = useDataset();
  const [exportState, setExportState] = useState(createInitialExportState);
  const isCleaningJobActive = Boolean(
    activeCleaningJob &&
      (activeCleaningJob.status === "queued" ||
        activeCleaningJob.status === "running" ||
        activeCleaningJob.needsRecovery)
  );
  const isCleaningJobFailed = activeCleaningJob?.status === "failed";

  const runExport = async (key, action) => {
    if (exportState[key].loading) return;

    setExportState((prev) => ({
      ...prev,
      [key]: { loading: true, error: null, success: null },
    }));

    try {
      const { filename } = await action();
      setExportState((prev) => ({
        ...prev,
        [key]: {
          loading: false,
          error: null,
          success: `Download started: ${filename}`,
        },
      }));
    } catch (err) {
      setExportState((prev) => ({
        ...prev,
        [key]: {
          loading: false,
          error: err?.message || "Download failed.",
          success: null,
        },
      }));
    }
  };

  if (!uploadedDataset) {
    return (
      <div>
        <div className="page-header">
          <h2 className="page-title">Exports</h2>
          <p className="page-subtitle">
            Download cleaned datasets, data quality reports, and EDA reports.
          </p>
        </div>

        <section className="card empty-state">
          <span className="empty-state-badge">No Dataset</span>
          <h3>Upload a Dataset First</h3>
          <p>
            No dataset is currently loaded. Upload a CSV, XLSX, or JSON file to
            analyze, clean, and export results.
          </p>
          <Link to="/upload" className="btn btn-primary" style={{ marginTop: 18 }}>
            Go to Upload Dataset
          </Link>
        </section>
      </div>
    );
  }

  const stem = getFilenameStem(uploadedDataset.filename);
  const ext = getExtension(uploadedDataset.filename, uploadedDataset.file_type);
  const hasAnalysis = Boolean(analysisResult || workspaceAnalysisAvailable);
  const hasCleaning = Boolean(cleaningResult || workspaceCleaningAvailable);

  const cleanedFallbackName = `cleaned_${stem}${ext}`;
  const qualityFallbackName = `${stem}_quality_report.json`;
  const edaFallbackName = `${stem}_eda_report.json`;

  const exportItems = [
    {
      key: "cleaned",
      title: "Cleaned Dataset",
      description:
        uploadedDataset.file_type === "xlsx"
          ? "Downloads an XLSX workbook containing the cleaned selected worksheet (stored in a sheet named 'Cleaned Data', not the entire original multi-sheet workbook)."
          : uploadedDataset.file_type === "csv"
            ? "Downloads the cleaned CSV file. For spreadsheet safety, text cells starting with formula characters (=, +, -, @, tab, or carriage return) are prefixed with a leading apostrophe (') without altering numeric values or internal reports."
            : "Downloads the cleaned version of the uploaded dataset in its original file format (CSV, XLSX, or JSON).",
      metaLabel: hasCleaning
        ? `Output: ${cleaningResult?.cleaned_filename || cleanedFallbackName}`
        : "Complete Cleaning first to generate this file.",
      available: hasCleaning,
      unavailableBadge: "Cleaning required",
      buttonLabel: "Download Cleaned Dataset",
      helperLink: hasAnalysis
        ? { to: "/cleaning", label: "Go to Cleaning →" }
        : { to: "/analysis", label: "Go to Analysis →" },
      onDownload: () =>
        runExport("cleaned", () =>
          downloadCleanedDataset(uploadedDataset.upload_id, cleanedFallbackName)
        ),
    },
    {
      key: "report",
      title: "Quality Report",
      description:
        "Downloads the data quality analysis report as JSON, including summary metrics, duplicate stats, profiling, and recommendations.",
      metaLabel: hasAnalysis
        ? `File: ${qualityFallbackName}`
        : "Run Analysis first to generate this report.",
      available: hasAnalysis,
      unavailableBadge: "Analysis required",
      buttonLabel: "Download Quality Report",
      helperLink: { to: "/analysis", label: "Go to Analysis →" },
      onDownload: () =>
        runExport("report", () =>
          downloadQualityReport(uploadedDataset.upload_id, qualityFallbackName)
        ),
    },
    {
      key: "eda",
      title: "EDA Report",
      description:
        "Downloads the exploratory data analysis report as JSON, including descriptive statistics, correlations, chart recommendations, and figures.",
      metaLabel: hasAnalysis
        ? `File: ${edaFallbackName}`
        : "Run Analysis first to generate this report.",
      available: hasAnalysis,
      unavailableBadge: "Analysis required",
      buttonLabel: "Download EDA Report",
      helperLink: { to: "/analysis", label: "Go to Analysis →" },
      onDownload: () =>
        runExport("eda", () =>
          downloadEdaReport(uploadedDataset.upload_id, edaFallbackName)
        ),
    },
  ];

  return (
    <div>
      <div className="page-header">
        <h2 className="page-title">Exports</h2>
        <p className="page-subtitle">
          Download outputs for <strong>{uploadedDataset.filename}</strong>.
          Quality and EDA reports are available after analysis; the cleaned
          dataset is available after cleaning.
        </p>
      </div>

      <section className="card">
        <div className="meta-grid">
          <div className="meta-item">
            <span className="meta-label">Dataset</span>
            <span className="meta-value">{uploadedDataset.filename}</span>
          </div>
          <div className="meta-item">
            <span className="meta-label">Analysis Status</span>
            <span className="meta-value">
              {hasAnalysis ? "Completed" : "Not run"}
            </span>
          </div>
          <div className="meta-item">
            <span className="meta-label">Cleaning Status</span>
            <span className="meta-value">
              {hasCleaning ? "Completed" : "Not completed"}
            </span>
          </div>
        </div>
      </section>

      {isRestoringWorkspace && (
        <div className="alert alert-info" role="status" style={{ marginBottom: 16 }}>
          Checking saved workspace and export availability...
        </div>
      )}

      {isCleaningJobActive && (
        <div className="alert alert-info" role="status" style={{ marginBottom: 16 }}>
          A new cleaning job is currently running.{" "}
          {hasCleaning
            ? "The download below still points to your earlier published cleaning generation until the new job finishes."
            : "The cleaned dataset download will be enabled when it finishes."}
        </div>
      )}

      {isCleaningJobFailed && hasCleaning && (
        <div className="alert alert-warning" role="status" style={{ marginBottom: 16 }}>
          The latest cleaning attempt failed, but your previous successful
          cleaning generation remains available to download.
        </div>
      )}

      <div className="exports-grid">
        {exportItems.map((item) => {
          const state = exportState[item.key];
          return (
            <section key={item.key} className="card export-card">
              <div className="export-card-body">
                <div className="section-header-row">
                  <h3 className="card-title">{item.title}</h3>
                  <span
                    className={`status-badge ${
                      item.available ? "status-success" : "status-warning"
                    }`}
                  >
                    {item.available ? "Available" : item.unavailableBadge}
                  </span>
                </div>

                <p className="card-text">{item.description}</p>
                <p className="export-meta meta-mono">{item.metaLabel}</p>

                {state.error && (
                  <div className="alert alert-error" role="alert">
                    {state.error}
                  </div>
                )}

                {state.success && (
                  <div className="alert alert-success" role="status">
                    {state.success}
                  </div>
                )}
              </div>

              <div className="export-card-footer">
                <button
                  type="button"
                  className="btn btn-primary"
                  disabled={!item.available || state.loading}
                  onClick={item.onDownload}
                >
                  {state.loading ? "Downloading..." : item.buttonLabel}
                </button>

                {!item.available && item.helperLink && (
                  <Link className="card-link" to={item.helperLink.to} style={{ marginTop: 0 }}>
                    {item.helperLink.label}
                  </Link>
                )}
              </div>
            </section>
          );
        })}
      </div>
    </div>
  );
}
