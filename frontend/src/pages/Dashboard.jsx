import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { fetchUserUploads } from "../api/datasets";
import { useAuth } from "../context/AuthContext";
import { useDataset } from "../context/DatasetContext";

const WORKFLOW_STEPS = [
  {
    step: "Step 1",
    title: "Upload Dataset",
    description: "Upload a CSV, Excel (.xlsx), or JSON file and preview rows.",
    to: "/upload",
    linkLabel: "Go to Upload",
  },
  {
    step: "Step 2",
    title: "Quality & EDA Analysis",
    description:
      "Inspect inferred schema, missing values, duplicates, outliers, and statistics.",
    to: "/analysis",
    linkLabel: "Go to Analysis",
  },
  {
    step: "Step 3",
    title: "User-Approved Cleaning",
    description:
      "Review generated recommendations and approve only the transformations you want.",
    to: "/cleaning",
    linkLabel: "Go to Cleaning",
  },
  {
    step: "Step 4",
    title: "Exports",
    description:
      "Download the cleaned dataset along with the quality and EDA reports.",
    to: "/exports",
    linkLabel: "Go to Exports",
  },
];

export default function Dashboard() {
  const { user, quota, logout } = useAuth();
  const {
    uploadedDataset,
    analysisResult,
    cleaningResult,
    activeAnalysisJob,
    activeCleaningJob,
    isRestoringWorkspace,
    workspaceError,
    clearWorkspaceError,
    staleAnalysisInfo,
  } = useDataset();
  const [recentUploads, setRecentUploads] = useState([]);
  const [recentError, setRecentError] = useState(null);

  useEffect(() => {
    let cancelled = false;
    fetchUserUploads(5, 0)
      .then((data) => {
        if (!cancelled) {
          setRecentUploads(Array.isArray(data?.items) ? data.items : []);
          setRecentError(null);
        }
      })
      .catch(() => {
        if (!cancelled) {
          setRecentError("Unable to load recent uploads.");
        }
      });
    return () => {
      cancelled = true;
    };
  }, [uploadedDataset?.upload_id]);

  const isJobActive =
    activeAnalysisJob &&
    (activeAnalysisJob.status === "queued" ||
      activeAnalysisJob.status === "running" ||
      activeAnalysisJob.needsRecovery);
  const isCleaningJobActive =
    activeCleaningJob &&
    (activeCleaningJob.status === "queued" ||
      activeCleaningJob.status === "running" ||
      activeCleaningJob.needsRecovery);

  return (
    <div>
      <div className="page-header page-header-row">
        <div>
          <h2 className="page-title">Automated Data Quality &amp; EDA</h2>
          <p className="page-subtitle">
            Upload datasets, analyze data quality automatically, approve cleaning
            recommendations, and export cleaned data and reports.
          </p>
        </div>

        <div className="button-group">
          {quota && (
            <span className="chip">
              Daily uploads: <strong>{quota.used} / {quota.daily_limit}</strong>
            </span>
          )}
          {user?.email && <span className="chip">{user.email}</span>}
          <button
            type="button"
            className="btn btn-secondary btn-sm"
            onClick={logout}
          >
            Logout
          </button>
        </div>
      </div>

      <section className="card">
        <div className="section-header-row">
          <h3 className="card-title">Current Dataset</h3>
          {uploadedDataset && (
            <span className="status-badge status-success">
              {uploadedDataset.status}
            </span>
          )}
        </div>

        {uploadedDataset ? (
          <div className="meta-grid">
            <div className="meta-item">
              <span className="meta-label">Filename</span>
              <span className="meta-value">{uploadedDataset.filename}</span>
            </div>
            <div className="meta-item">
              <span className="meta-label">Type</span>
              <span className="meta-value">
                {String(uploadedDataset.file_type || "").toUpperCase()}
              </span>
            </div>
            <div className="meta-item">
              <span className="meta-label">Status</span>
              <span className="meta-value">{uploadedDataset.status}</span>
            </div>
          </div>
        ) : (
          <p className="card-text">
            No dataset is loaded yet. Upload a CSV, XLSX, or JSON file to get
            started.
          </p>
        )}

        {isRestoringWorkspace && (
          <div className="alert alert-info" role="status" style={{ marginTop: 14 }}>
            Restoring your saved workspace...
          </div>
        )}

        {workspaceError && (
          <div className="alert alert-warning" role="alert" style={{ marginTop: 14 }}>
            <span>{workspaceError} </span>
            <button
              type="button"
              className="btn btn-secondary btn-sm"
              onClick={clearWorkspaceError}
              style={{ marginLeft: 8 }}
            >
              Dismiss
            </button>
          </div>
        )}

        {staleAnalysisInfo && !isJobActive && (
          <div className="alert alert-warning" role="status" style={{ marginTop: 14 }}>
            The latest analysis failed and the earlier report is stale.{" "}
            <Link to="/analysis" className="card-link" style={{ display: "inline", marginTop: 0 }}>
              Re-run Analysis →
            </Link>
          </div>
        )}

        {uploadedDataset && (analysisResult || cleaningResult) && (
          <div className="duplicate-summary-meta">
            <span>
              Analysis: <strong>{analysisResult ? "Current" : staleAnalysisInfo ? "Stale" : "Not run"}</strong>
            </span>
            <span>
              Cleaning: <strong>{cleaningResult ? "Completed" : "Not completed"}</strong>
            </span>
          </div>
        )}

        {isJobActive && (
          <div className="alert alert-info" role="status" style={{ marginTop: 14 }}>
            <span>
              An analysis job (<code>{activeAnalysisJob.jobId}</code>) is{" "}
              <strong>
                {activeAnalysisJob.status || "being checked"}
              </strong>
              .{" "}
            </span>
            <Link to="/analysis" className="card-link" style={{ display: "inline", marginTop: 0 }}>
              View progress →
            </Link>
          </div>
        )}

        {isCleaningJobActive && (
          <div className="alert alert-info" role="status" style={{ marginTop: 14 }}>
            <span>
              A cleaning job (<code>{activeCleaningJob.jobId}</code>) is{" "}
              <strong>
                {activeCleaningJob.status || "being checked"}
              </strong>
              .{" "}
            </span>
            <Link to="/cleaning" className="card-link" style={{ display: "inline", marginTop: 0 }}>
              View progress →
            </Link>
          </div>
        )}
      </section>

      <section className="card" style={{ marginTop: 16 }}>
        <div className="section-header-row">
          <h3 className="card-title">Recent Uploads</h3>
          <Link className="card-link" to="/uploads" style={{ marginTop: 0 }}>
            View all →
          </Link>
        </div>
        {recentError ? (
          <p className="card-text">{recentError}</p>
        ) : recentUploads.length === 0 ? (
          <p className="card-text">No active uploads yet.</p>
        ) : (
          <div className="table-scroll">
            <table className="data-table">
              <thead>
                <tr>
                  <th>Filename</th>
                  <th>Format</th>
                  <th>Uploaded</th>
                  <th>Expires</th>
                </tr>
              </thead>
              <tbody>
                {recentUploads.map((item) => (
                  <tr key={item.upload_id}>
                    <td>
                      <strong>{item.filename}</strong>
                    </td>
                    <td>
                      <span className="chip">
                        {String(item.file_type || "").toUpperCase()}
                      </span>
                    </td>
                    <td>
                      {item.uploaded_at
                        ? new Date(item.uploaded_at).toLocaleString()
                        : "—"}
                    </td>
                    <td>
                      {item.expires_at
                        ? new Date(item.expires_at).toLocaleString()
                        : "—"}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>

      <div className="workflow-grid">
        {WORKFLOW_STEPS.map((item) => (
          <section key={item.to} className="card">
            <div className="step-label">{item.step}</div>
            <h3 className="card-title">{item.title}</h3>
            <p className="card-text">{item.description}</p>
            <Link className="card-link" to={item.to}>
              {item.linkLabel} →
            </Link>
          </section>
        ))}
      </div>
    </div>
  );
}
