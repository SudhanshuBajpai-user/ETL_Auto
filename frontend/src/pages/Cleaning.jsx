import { useEffect, useMemo, useState } from "react";
import { Link } from "react-router-dom";
import {
  SUPPORTED_CLEANING_ACTIONS,
  fetchJobResult,
  fetchJobStatus,
  getApiErrorMessage,
  submitCleaningJob,
} from "../api/datasets";
import { useDataset } from "../context/DatasetContext";

const INITIAL_POLL_MS = 1800;
const SLOW_POLL_AFTER_MS = 30000;
const SLOW_POLL_MS = 5000;
const ERROR_RETRY_POLL_MS = 4000;

const NUMERIC_TYPES = new Set(["integer", "float"]);

const NUMERIC_STRATEGY_OPTIONS = [
  { value: "mean", label: "Mean" },
  { value: "median", label: "Median" },
  { value: "constant", label: "Constant value" },
];

const CATEGORICAL_STRATEGY_OPTIONS = [
  { value: "mode", label: "Mode" },
  { value: "constant", label: "Constant value" },
];

function formatLabel(value) {
  if (!value) return "—";
  return String(value)
    .replace(/_/g, " ")
    .replace(/\b\w/g, (ch) => ch.toUpperCase());
}

function getActionLabel(action, issue) {
  if (action === "keep") {
    return issue === "duplicate_records"
      ? "Keep duplicate records"
      : "Keep original values";
  }
  if (action === "remove_rows") {
    return issue === "duplicate_records"
      ? "Remove subsequent duplicates"
      : "Remove affected rows";
  }
  if (action === "cap_values") {
    return "Cap values (IQR bounds)";
  }
  if (action === "set_missing") {
    return "Set invalid values to missing";
  }
  if (action === "replace_invalid_with_missing") {
    return "Replace invalid values with missing";
  }
  if (action === "fill_missing") {
    return "Fill missing values";
  }
  if (action === "replace_value") {
    return "Replace value";
  }
  return formatLabel(action);
}

function getAvailableAlternatives(rec) {
  if (!Array.isArray(rec?.alternatives)) return [];
  const seen = new Set();
  const valid = [];
  for (const alt of rec.alternatives) {
    if (
      alt &&
      typeof alt === "object" &&
      typeof alt.action === "string" &&
      SUPPORTED_CLEANING_ACTIONS.has(alt.action) &&
      !seen.has(alt.action)
    ) {
      seen.add(alt.action);
      valid.push(alt);
    }
  }
  return valid;
}

function isMissingValueRecommendation(rec) {
  return (
    rec?.issue === "missing_values" &&
    rec?.suggested_action === "fill_missing" &&
    Boolean(rec?.column)
  );
}

function isDefaultActionSupported(rec) {
  return Boolean(
    rec &&
      typeof rec.id === "string" &&
      SUPPORTED_CLEANING_ACTIONS.has(rec.suggested_action)
  );
}

function isNumericColumn(colType) {
  return NUMERIC_TYPES.has(colType);
}

function getStrategyOptions(colType) {
  return isNumericColumn(colType)
    ? NUMERIC_STRATEGY_OPTIONS
    : CATEGORICAL_STRATEGY_OPTIONS;
}

function getDefaultStrategy(rec, colType) {
  const recommended = rec?.parameters?.strategy;
  const options = getStrategyOptions(colType).map((opt) => opt.value);
  if (recommended && options.includes(recommended)) {
    return recommended;
  }
  return isNumericColumn(colType) ? "median" : "mode";
}

function fmtMetric(value, digits = 2) {
  if (value === null || value === undefined) return "—";
  if (typeof value === "number") {
    if (!Number.isFinite(value)) return "—";
    return Number.isInteger(value) ? String(value) : value.toFixed(digits);
  }
  return String(value);
}

function fmtDelta(delta, digits = 2) {
  if (delta === null || delta === undefined) return "—";
  if (typeof delta !== "number" || !Number.isFinite(delta)) return "—";
  if (delta === 0) return "0";
  const prefix = delta > 0 ? "+" : "";
  return `${prefix}${Number.isInteger(delta) ? String(delta) : delta.toFixed(digits)}`;
}

function fmtPair(pair, digits = 2) {
  if (!pair || (pair.before === null && pair.after === null)) return "—";
  return `${fmtMetric(pair.before, digits)} → ${fmtMetric(pair.after, digits)}`;
}

function parseConstantInput(rawValue, colType) {
  const text = String(rawValue ?? "").trim();
  if (!text) {
    return { error: "Enter a constant replacement value." };
  }

  if (colType === "integer") {
    if (!/^-?\d+$/.test(text)) {
      return { error: "Enter a valid integer value." };
    }
    return { value: Number(text) };
  }

  if (colType === "float") {
    const parsed = Number(text);
    if (!Number.isFinite(parsed)) {
      return { error: "Enter a valid numeric value." };
    }
    return { value: parsed };
  }

  if (colType === "boolean") {
    const lowered = text.toLowerCase();
    if (lowered === "true") return { value: true };
    if (lowered === "false") return { value: false };
    return { error: 'Enter "true" or "false".' };
  }

  return { value: text };
}

export default function Cleaning() {
  const {
    uploadedDataset,
    analysisResult,
    selectedSheetName,
    cleaningResult,
    activeAnalysisJob,
    activeCleaningJob,
    setIsCleaningJobPolling,
    startCleaningJob,
    updateActiveCleaningJob,
    clearActiveCleaningJob,
    completeCleaningJob,
    restoreDatasetFromCleaning,
  } = useDataset();

  const [selectedIds, setSelectedIds] = useState([]);
  const [strategyById, setStrategyById] = useState({});
  const [constantById, setConstantById] = useState({});
  const [actionById, setActionById] = useState({});
  const [validationErrors, setValidationErrors] = useState({});
  const [isSubmitting, setIsSubmitting] = useState(false);
  const [error, setError] = useState(null);
  const [pollWarning, setPollWarning] = useState(null);

  const isAnalysisJobActive = Boolean(
    activeAnalysisJob &&
      (activeAnalysisJob.status === "queued" ||
        activeAnalysisJob.status === "running" ||
        activeAnalysisJob.needsRecovery)
  );
  const isCleaningJobActive = Boolean(
    activeCleaningJob &&
      (activeCleaningJob.status === "queued" ||
        activeCleaningJob.status === "running" ||
        activeCleaningJob.needsRecovery)
  );
  const isCleaningJobFailed = activeCleaningJob?.status === "failed";
  const controlsDisabled =
    isSubmitting || isCleaningJobActive || isAnalysisJobActive;

  const activeJobId = activeCleaningJob?.jobId || null;
  const activeJobUploadId = activeCleaningJob?.uploadId || null;
  const shouldPoll = Boolean(
    activeJobId &&
      activeJobUploadId &&
      (activeCleaningJob.status === "queued" ||
        activeCleaningJob.status === "running" ||
        activeCleaningJob.needsRecovery)
  );

  // Never associate a persisted cleaning job with a different uploaded dataset.
  useEffect(() => {
    if (
      activeJobUploadId &&
      uploadedDataset?.upload_id &&
      uploadedDataset.upload_id !== activeJobUploadId
    ) {
      clearActiveCleaningJob();
    }
  }, [activeJobUploadId, uploadedDataset?.upload_id, clearActiveCleaningJob]);

  // Recursive setTimeout polling matching Phase 18D.
  useEffect(() => {
    if (!shouldPoll || !activeJobId || !activeJobUploadId) {
      setIsCleaningJobPolling(false);
      return undefined;
    }

    let cancelled = false;
    let timeoutId = null;
    const pollStartedAt = Date.now();

    setIsCleaningJobPolling(true);
    setPollWarning(null);

    const scheduleNext = (delayMs) => {
      if (cancelled) return;
      timeoutId = window.setTimeout(pollOnce, delayMs);
    };

    const getNextDelay = () => {
      const elapsed = Date.now() - pollStartedAt;
      return elapsed >= SLOW_POLL_AFTER_MS ? SLOW_POLL_MS : INITIAL_POLL_MS;
    };

    const pollOnce = async () => {
      if (cancelled) return;

      let job;
      try {
        job = await fetchJobStatus(activeJobId);
      } catch (err) {
        if (cancelled) return;
        const status = err?.response?.status;
        if (status === 404 || status === 400) {
          clearActiveCleaningJob();
          setPollWarning(null);
          setError(
            getApiErrorMessage(
              err,
              "The cleaning job could not be found or has expired."
            )
          );
          return;
        }
        setPollWarning(
          "Temporary connection issue while checking cleaning status. Retrying..."
        );
        scheduleNext(ERROR_RETRY_POLL_MS);
        return;
      }

      if (cancelled) return;
      setPollWarning(null);

      if (job.upload_id !== activeJobUploadId || job.job_type !== "cleaning") {
        clearActiveCleaningJob();
        setError("Cleaning job metadata did not match the selected dataset.");
        return;
      }

      if (job.status === "queued" || job.status === "running") {
        updateActiveCleaningJob(activeJobId, {
          status: job.status,
          startedAt: job.started_at || null,
          completedAt: job.completed_at || null,
          errorMessage: null,
          errorCode: null,
          resultAvailable: false,
        });
        scheduleNext(getNextDelay());
        return;
      }

      if (job.status === "failed") {
        updateActiveCleaningJob(activeJobId, {
          status: "failed",
          startedAt: job.started_at || null,
          completedAt: job.completed_at || null,
          errorMessage:
            job.error_message || "The cleaning job failed during processing.",
          errorCode: job.error_code ?? null,
          resultAvailable: false,
        });
        setIsCleaningJobPolling(false);
        return;
      }

      if (job.status === "succeeded") {
        if (job.result_available !== true) {
          updateActiveCleaningJob(activeJobId, {
            status: "failed",
            startedAt: job.started_at || null,
            completedAt: job.completed_at || null,
            errorMessage:
              "The cleaning job finished, but its committed result is not available.",
            errorCode: 404,
            resultAvailable: false,
          });
          setIsCleaningJobPolling(false);
          return;
        }

        try {
          const result = await fetchJobResult(activeJobId);
          if (cancelled) return;
          restoreDatasetFromCleaning(result);
          completeCleaningJob(activeJobId, result);
          setError(null);
        } catch (err) {
          if (cancelled) return;
          updateActiveCleaningJob(activeJobId, {
            status: "failed",
            startedAt: job.started_at || null,
            completedAt: job.completed_at || null,
            errorMessage: getApiErrorMessage(
              err,
              "Cleaning completed, but its job result could not be loaded."
            ),
            errorCode: err?.response?.status ?? null,
            resultAvailable: false,
          });
          setIsCleaningJobPolling(false);
        }
        return;
      }

      clearActiveCleaningJob();
      setError(`Received unexpected cleaning job status: "${job.status}".`);
    };

    pollOnce();

    return () => {
      cancelled = true;
      if (timeoutId !== null) {
        window.clearTimeout(timeoutId);
      }
      setIsCleaningJobPolling(false);
    };
  }, [
    shouldPoll,
    activeJobId,
    activeJobUploadId,
    setIsCleaningJobPolling,
    updateActiveCleaningJob,
    clearActiveCleaningJob,
    completeCleaningJob,
    restoreDatasetFromCleaning,
  ]);

  const schema = useMemo(
    () =>
      analysisResult?.schema && typeof analysisResult.schema === "object"
        ? analysisResult.schema
        : {},
    [analysisResult]
  );

  const recommendations = useMemo(
    () =>
      Array.isArray(analysisResult?.recommendations)
        ? analysisResult.recommendations
        : [],
    [analysisResult]
  );

  const getColumnType = (rec) => schema[rec?.column]?.type || "unknown";

  const getSelectedStrategy = (rec) => {
    const colType = getColumnType(rec);
    return strategyById[rec.id] || getDefaultStrategy(rec, colType);
  };

  const getSelectedAlternativeAction = (rec) => {
    if (Object.prototype.hasOwnProperty.call(actionById, rec.id)) {
      return actionById[rec.id];
    }
    if (isDefaultActionSupported(rec)) {
      return rec.suggested_action;
    }
    return "";
  };

  const isRecommendationExecutable = (rec) => {
    if (isMissingValueRecommendation(rec)) return true;
    const selectedAction = getSelectedAlternativeAction(rec);
    if (selectedAction && SUPPORTED_CLEANING_ACTIONS.has(selectedAction)) {
      return true;
    }
    return isDefaultActionSupported(rec);
  };

  const executableRecs = recommendations.filter(isRecommendationExecutable);
  const needsActionChoiceRecs = recommendations.filter(
    (rec) => !isRecommendationExecutable(rec)
  );

  const toggleSelection = (recId) => {
    setSelectedIds((prev) =>
      prev.includes(recId)
        ? prev.filter((id) => id !== recId)
        : [...prev, recId]
    );
    setValidationErrors((prev) => {
      if (!prev[recId]) return prev;
      const next = { ...prev };
      delete next[recId];
      return next;
    });
  };

  const handleStrategyChange = (recId, nextStrategy) => {
    setStrategyById((prev) => ({
      ...prev,
      [recId]: nextStrategy,
    }));
    setValidationErrors((prev) => {
      if (!prev[recId]) return prev;
      const next = { ...prev };
      delete next[recId];
      return next;
    });
  };

  const handleConstantChange = (recId, nextValue) => {
    setConstantById((prev) => ({
      ...prev,
      [recId]: nextValue,
    }));
    setValidationErrors((prev) => {
      if (!prev[recId]) return prev;
      const next = { ...prev };
      delete next[recId];
      return next;
    });
  };

  const handleActionChange = (rec, nextAction) => {
    setActionById((prev) => ({
      ...prev,
      [rec.id]: nextAction,
    }));
    // If user clears the choice on a recommendation whose default is unsupported, deselect it
    if (!nextAction && !isDefaultActionSupported(rec)) {
      setSelectedIds((prev) => prev.filter((id) => id !== rec.id));
    }
  };

  const handleSelectAllExecutable = () => {
    setSelectedIds(executableRecs.map((rec) => rec.id));
  };

  const handleClearSelection = () => {
    setSelectedIds([]);
    setValidationErrors({});
  };

  const handleApplyCleaning = async () => {
    if (
      !uploadedDataset?.upload_id ||
      !analysisResult ||
      isSubmitting ||
      isCleaningJobActive ||
      isAnalysisJobActive
    ) {
      return;
    }
    if (selectedIds.length === 0) return;

    setError(null);
    setPollWarning(null);

    const nextValidationErrors = {};
    const cleaningChoices = [];
    const recommendationChoices = [];
    const snapshotIds = [...selectedIds];

    for (const recId of snapshotIds) {
      const rec = recommendations.find((item) => item.id === recId);
      if (!rec) continue;

      if (isMissingValueRecommendation(rec)) {
        const colType = getColumnType(rec);
        const strategy = getSelectedStrategy(rec);

        if (strategy === "constant") {
          const parsed = parseConstantInput(constantById[recId], colType);
          if (parsed.error) {
            nextValidationErrors[recId] = parsed.error;
            continue;
          }
          cleaningChoices.push({
            recommendation_id: recId,
            strategy: "constant",
            value: parsed.value,
          });
        } else {
          cleaningChoices.push({
            recommendation_id: recId,
            strategy,
          });
        }
      } else {
        const selectedAction = getSelectedAlternativeAction(rec);
        if (!selectedAction || !SUPPORTED_CLEANING_ACTIONS.has(selectedAction)) {
          nextValidationErrors[recId] =
            "Select an executable alternative action first.";
          continue;
        }
        const alternatives = getAvailableAlternatives(rec);
        const hasAlt = alternatives.some((alt) => alt.action === selectedAction);
        if (hasAlt) {
          recommendationChoices.push({
            recommendation_id: recId,
            selected_action: selectedAction,
          });
        }
      }
    }

    if (Object.keys(nextValidationErrors).length > 0) {
      setValidationErrors(nextValidationErrors);
      setError("Please fix the highlighted choices before applying cleaning.");
      return;
    }

    setValidationErrors({});
    setIsSubmitting(true);

    try {
      const effectiveSheetName =
        uploadedDataset.file_type === "xlsx"
          ? analysisResult.sheet_name || selectedSheetName
          : null;
      const job = await submitCleaningJob(
        uploadedDataset.upload_id,
        snapshotIds,
        effectiveSheetName,
        cleaningChoices,
        recommendationChoices
      );
      startCleaningJob(job);
    } catch (err) {
      // Preserve user selections and entered values on failure.
      if (err?.response?.status === 409) {
        setError(
          getApiErrorMessage(
            err,
            "Another analysis or cleaning operation is already running for this dataset."
          )
        );
      } else {
        setError(
          getApiErrorMessage(err, "Unable to submit the cleaning job.")
        );
      }
    } finally {
      setIsSubmitting(false);
    }
  };

  if (!uploadedDataset && activeCleaningJob) {
    return (
      <div>
        <div className="page-header">
          <h2 className="page-title">Cleaning</h2>
          <p className="page-subtitle">
            Recovering status for your active cleaning job.
          </p>
        </div>

        <section className="card job-status-card" role="status">
          <div className="job-status-row">
            {isCleaningJobActive && <span className="spinner" aria-hidden="true" />}
            <div>
              <h3 className="card-title" style={{ marginBottom: 4 }}>
                {activeCleaningJob.status === "queued"
                  ? "Cleaning Queued"
                  : activeCleaningJob.status === "running"
                    ? "Cleaning Running"
                    : activeCleaningJob.status === "failed"
                      ? "Cleaning Failed"
                      : "Checking Cleaning Job Status"}
              </h3>
              <p className="card-text">
                {activeCleaningJob.status === "queued"
                  ? "Cleaning is queued and waiting to start."
                  : activeCleaningJob.status === "running"
                    ? "Cleaning and comparison are running. You can navigate to other pages while processing continues."
                    : activeCleaningJob.status === "failed"
                      ? activeCleaningJob.errorMessage ||
                        "The cleaning job failed during processing."
                      : "Checking the latest status of your cleaning job with the server..."}
              </p>
            </div>
          </div>

          <div className="job-status-meta">
            <span>
              Job ID: <code>{activeCleaningJob.jobId}</code>
            </span>
            {activeCleaningJob.createdAt && (
              <span>
                Submitted:{" "}
                {new Date(activeCleaningJob.createdAt).toLocaleTimeString()}
              </span>
            )}
          </div>

          {pollWarning && (
            <div className="alert alert-warning" role="status">
              {pollWarning}
            </div>
          )}

          {isCleaningJobFailed && (
            <div className="button-group" style={{ marginTop: 14 }}>
              <button
                type="button"
                className="btn btn-secondary btn-sm"
                onClick={clearActiveCleaningJob}
              >
                Dismiss
              </button>
              <Link to="/upload" className="btn btn-primary btn-sm">
                Upload Dataset
              </Link>
            </div>
          )}
        </section>
      </div>
    );
  }

  if (!uploadedDataset) {
    return (
      <div>
        <div className="page-header">
          <h2 className="page-title">Cleaning</h2>
          <p className="page-subtitle">
            Inspect generated data-cleaning recommendations and approve the
            actions you want applied.
          </p>
        </div>

        {error && (
          <div
            className="alert alert-error"
            role="alert"
            style={{ marginBottom: 16 }}
          >
            {error}
          </div>
        )}

        <section className="card empty-state">
          <span className="empty-state-badge">No Dataset</span>
          <h3>Upload a Dataset First</h3>
          <p>
            No dataset is currently loaded. Upload a CSV, XLSX, or JSON file and
            run analysis before applying cleaning recommendations.
          </p>
          <Link to="/upload" className="btn btn-primary" style={{ marginTop: 18 }}>
            Go to Upload Dataset
          </Link>
        </section>
      </div>
    );
  }

  if (!analysisResult) {
    return (
      <div>
        <div className="page-header">
          <h2 className="page-title">Cleaning</h2>
          <p className="page-subtitle">
            Inspect generated data-cleaning recommendations for{" "}
            <strong>{uploadedDataset.filename}</strong>.
          </p>
        </div>

        {isCleaningJobActive && (
          <section className="card job-status-card" role="status">
            <div className="job-status-row">
              <span className="spinner" aria-hidden="true" />
              <div>
                <h3 className="card-title" style={{ marginBottom: 4 }}>
                  {activeCleaningJob.status === "queued"
                    ? "Cleaning Queued"
                    : activeCleaningJob.status === "running"
                      ? "Cleaning Running"
                      : "Checking Cleaning Job Status"}
                </h3>
                <p className="card-text">
                  {activeCleaningJob.status === "queued"
                    ? "Cleaning is queued and waiting to start."
                    : activeCleaningJob.status === "running"
                      ? "Cleaning and comparison are running. You can navigate to other pages while processing continues."
                      : "Checking the latest status of your cleaning job with the server..."}
                </p>
              </div>
            </div>
          </section>
        )}

        {cleaningResult ? (
          <section className="card">
            <div
              className="alert alert-success"
              role="status"
              style={{ marginTop: 0, marginBottom: 16 }}
            >
              {cleaningResult.message || "Cleaning completed successfully."}
            </div>
            <h3 className="card-title" style={{ marginBottom: 12 }}>
              Latest Cleaning Result
            </h3>
            <p className="card-text">
              Output: <code>{cleaningResult.cleaned_filename}</code> · Rows:{" "}
              {cleaningResult.original_records} → {cleaningResult.cleaned_records}
            </p>
            <div className="button-group" style={{ marginTop: 14 }}>
              <Link to="/exports" className="btn btn-primary btn-sm">
                Go to Exports
              </Link>
              <Link to="/analysis" className="btn btn-secondary btn-sm">
                Go to Analysis
              </Link>
            </div>
          </section>
        ) : (
          <section className="card empty-state">
            <span className="empty-state-badge">Analysis Required</span>
            <h3>Run Analysis First</h3>
            <p>
              Cleaning recommendations are generated by the analysis pipeline. Run
              analysis on this dataset to review and approve cleaning actions.
            </p>
            <Link to="/analysis" className="btn btn-primary" style={{ marginTop: 18 }}>
              Go to Analysis
            </Link>
          </section>
        )}
      </div>
    );
  }

  const dataset = analysisResult.dataset || {};
  const totalColumns = Array.isArray(dataset.columns)
    ? dataset.columns.length
    : Object.keys(schema).length;

  const rowsRemoved =
    cleaningResult &&
    typeof cleaningResult.original_records === "number" &&
    typeof cleaningResult.cleaned_records === "number"
      ? cleaningResult.original_records - cleaningResult.cleaned_records
      : null;

  const multipleRemoveRowsApplied =
    Array.isArray(cleaningResult?.applied_transformations) &&
    cleaningResult.applied_transformations.filter(
      (item) => item.action === "remove_rows"
    ).length > 1;

  return (
    <div>
      <div className="page-header">
        <h2 className="page-title">Cleaning</h2>
        <p className="page-subtitle">
          Review generated recommendations, customize imputation strategies or
          choose alternative actions, and approve only what you want applied.
          Cleaning always starts from the original uploaded dataset.
        </p>
      </div>

      {/* A. Dataset Information */}
      <section className="card">
        <div className="section-header-row">
          <h3 className="card-title">Dataset Summary</h3>
          <span className="status-badge status-success">Analyzed</span>
        </div>

        <div className="meta-grid">
          <div className="meta-item">
            <span className="meta-label">Original Filename</span>
            <span className="meta-value">
              {dataset.filename || uploadedDataset.filename}
            </span>
          </div>
          <div className="meta-item">
            <span className="meta-label">Total Records</span>
            <span className="meta-value">{dataset.total_records ?? "—"}</span>
          </div>
          <div className="meta-item">
            <span className="meta-label">Total Columns</span>
            <span className="meta-value">{totalColumns}</span>
          </div>
          <div className="meta-item">
            <span className="meta-label">Recommendations</span>
            <span className="meta-value">{recommendations.length}</span>
          </div>
        </div>
      </section>

      {/* B. Selection Summary & Recommendations */}
      <section className="card">
        <div className="section-header-row">
          <div>
            <h3 className="card-title">Cleaning Recommendations</h3>
            <p className="card-text" style={{ fontSize: 13, marginTop: 2 }}>
              Selected: <strong>{selectedIds.length}</strong> · Ready:{" "}
              <strong>{executableRecs.length}</strong> · Action needed:{" "}
              <strong>{needsActionChoiceRecs.length}</strong>
            </p>
          </div>

          <div className="button-group">
            {executableRecs.length > 0 && (
              <>
                <button
                  type="button"
                  className="btn btn-secondary btn-sm"
                  onClick={handleSelectAllExecutable}
                  disabled={controlsDisabled}
                >
                  Select Ready
                </button>
                <button
                  type="button"
                  className="btn btn-secondary btn-sm"
                  onClick={handleClearSelection}
                  disabled={controlsDisabled || selectedIds.length === 0}
                >
                  Clear
                </button>
              </>
            )}
            <button
              type="button"
              className="btn btn-primary"
              onClick={handleApplyCleaning}
              disabled={controlsDisabled || selectedIds.length === 0}
            >
              {isSubmitting
                ? "Submitting..."
                : activeCleaningJob?.status === "queued"
                  ? "Queued..."
                  : activeCleaningJob?.status === "running"
                    ? "Running..."
                    : activeCleaningJob?.needsRecovery
                      ? "Checking Status..."
                      : "Apply Selected Cleaning"}
            </button>
          </div>
        </div>

        {isAnalysisJobActive && (
          <div
            className="alert alert-info"
            role="status"
            style={{ marginBottom: 14, marginTop: 0 }}
          >
            An analysis job is currently active for this dataset. Wait for it to
            finish before starting cleaning.{" "}
            <Link to="/analysis" className="card-link" style={{ display: "inline", marginTop: 0 }}>
              View Analysis →
            </Link>
          </div>
        )}

        {isCleaningJobActive && (
          <section className="card job-status-card" role="status" style={{ marginBottom: 14 }}>
            <div className="job-status-row">
              <span className="spinner" aria-hidden="true" />
              <div>
                <h4 className="subsection-title" style={{ marginBottom: 2 }}>
                  {activeCleaningJob.status === "queued"
                    ? "Cleaning Queued"
                    : activeCleaningJob.status === "running"
                      ? "Cleaning Running"
                      : "Checking Cleaning Job Status"}
                </h4>
                <p className="card-text" style={{ fontSize: 13 }}>
                  {activeCleaningJob.status === "queued"
                    ? "Cleaning is queued and waiting to start."
                    : activeCleaningJob.status === "running"
                      ? "Cleaning and comparison are running. You can navigate to other pages while processing continues."
                      : "Checking the latest status of your cleaning job with the server..."}
                </p>
              </div>
            </div>
            <div className="job-status-meta">
              <span>
                Job ID: <code>{activeCleaningJob.jobId}</code>
              </span>
              {activeCleaningJob.createdAt && (
                <span>
                  Submitted:{" "}
                  {new Date(activeCleaningJob.createdAt).toLocaleTimeString()}
                </span>
              )}
            </div>
            {pollWarning && (
              <div className="alert alert-warning" role="status">
                {pollWarning}
              </div>
            )}
          </section>
        )}

        {isCleaningJobFailed && (
          <div
            className="alert alert-error"
            role="alert"
            style={{ marginBottom: 14, marginTop: 0 }}
          >
            <div className="section-header-row">
              <strong>Cleaning Job Failed</strong>
              <div className="button-group">
                <button
                  type="button"
                  className="btn btn-secondary btn-sm"
                  onClick={clearActiveCleaningJob}
                >
                  Dismiss
                </button>
                <button
                  type="button"
                  className="btn btn-primary btn-sm"
                  onClick={handleApplyCleaning}
                  disabled={controlsDisabled || selectedIds.length === 0}
                >
                  Retry Cleaning
                </button>
              </div>
            </div>
            <p style={{ margin: "6px 0 0" }}>
              {activeCleaningJob.errorMessage ||
                "The cleaning job failed during processing."}
              {activeCleaningJob.errorCode != null
                ? ` (Code: ${activeCleaningJob.errorCode})`
                : ""}
            </p>
            {cleaningResult && (
              <p style={{ margin: "6px 0 0", fontSize: 12 }}>
                An earlier successful cleaning generation remains available below
                and in Exports — it does <strong>not</strong> reflect this failed
                attempt.
              </p>
            )}
          </div>
        )}

        {error && (
          <div
            className="alert alert-error"
            role="alert"
            style={{ marginBottom: 14, marginTop: 0 }}
          >
            {error}
          </div>
        )}

        {recommendations.length === 0 ? (
          <div className="empty-state" style={{ padding: "28px 16px" }}>
            <h3>No Cleaning Recommendations</h3>
            <p>
              The analyzer did not report any missing values, invalid types,
              duplicates, range violations, or outliers requiring attention.
            </p>
          </div>
        ) : (
          <div className="rec-list">
            {recommendations.map((rec) => {
              const isMissingRec = isMissingValueRecommendation(rec);
              const alternatives = getAvailableAlternatives(rec);
              const defaultSupported = isDefaultActionSupported(rec);
              const executable = isRecommendationExecutable(rec);
              const checked = selectedIds.includes(rec.id);
              const colType = getColumnType(rec);
              const strategyOptions = getStrategyOptions(colType);
              const recommendedStrategy =
                rec?.parameters?.strategy ||
                (isNumericColumn(colType) ? "median" : "mode");
              const selectedStrategy = isMissingRec
                ? getSelectedStrategy(rec)
                : null;
              const selectedAction = !isMissingRec
                ? getSelectedAlternativeAction(rec)
                : null;
              const itemError = validationErrors[rec.id];

              return (
                <div
                  key={rec.id}
                  className={`rec-item${checked ? " selected" : ""}${
                    !executable ? " disabled" : ""
                  }`}
                >
                  <div className="rec-item-check">
                    <input
                      type="checkbox"
                      checked={checked}
                      disabled={!executable || controlsDisabled}
                      onChange={() => toggleSelection(rec.id)}
                      aria-label={`Select recommendation ${rec.id}`}
                    />
                  </div>

                  <div className="rec-item-body">
                    <div className="rec-item-top">
                      <div className="rec-item-title-group">
                        <span className="meta-mono chip">{rec.id}</span>
                        <strong>{formatLabel(rec.issue)}</strong>
                        {rec.column && (
                          <span className="chip">Column: {rec.column}</span>
                        )}
                        {rec.column && (
                          <span className="chip">Type: {colType}</span>
                        )}
                      </div>
                      <span
                        className={`status-badge ${
                          executable ? "status-success" : "status-warning"
                        }`}
                      >
                        {executable
                          ? defaultSupported
                            ? "Auto-applicable"
                            : "Alternative selected"
                          : "Choose action"}
                      </span>
                    </div>

                    {rec.message && (
                      <p className="card-text" style={{ marginTop: 6 }}>
                        {rec.message}
                      </p>
                    )}

                    <div className="rec-item-meta">
                      <span>
                        Default suggestion:{" "}
                        <code>{rec.suggested_action || "—"}</code>
                      </span>
                      {typeof rec.count === "number" && (
                        <span>
                          Affected records: <strong>{rec.count}</strong>
                        </span>
                      )}
                      {isMissingRec && (
                        <span>
                          Recommended strategy:{" "}
                          <code>{recommendedStrategy}</code>
                        </span>
                      )}
                    </div>

                    {/* Phase 6: Configurable Missing-Value Strategy */}
                    {isMissingRec && (
                      <div className="strategy-controls">
                        <div className="strategy-field">
                          <label
                            htmlFor={`strategy-${rec.id}`}
                            className="meta-label"
                          >
                            Imputation Strategy
                          </label>
                          <select
                            id={`strategy-${rec.id}`}
                            className="form-control"
                            value={selectedStrategy}
                            disabled={controlsDisabled}
                            onChange={(event) =>
                              handleStrategyChange(rec.id, event.target.value)
                            }
                          >
                            {strategyOptions.map((opt) => (
                              <option key={opt.value} value={opt.value}>
                                {opt.label}
                              </option>
                            ))}
                          </select>
                        </div>

                        {selectedStrategy === "constant" && (
                          <div className="strategy-field">
                            <label
                              htmlFor={`constant-${rec.id}`}
                              className="meta-label"
                            >
                              Constant Value ({colType})
                            </label>
                            <input
                              id={`constant-${rec.id}`}
                              type={
                                colType === "integer" || colType === "float"
                                  ? "number"
                                  : "text"
                              }
                              step={colType === "integer" ? "1" : "any"}
                              className={`form-control${
                                itemError ? " input-error" : ""
                              }`}
                              placeholder={
                                isNumericColumn(colType)
                                  ? "e.g., 0"
                                  : colType === "boolean"
                                    ? "true or false"
                                    : "e.g., UNKNOWN"
                              }
                              value={constantById[rec.id] ?? ""}
                              disabled={controlsDisabled}
                              onChange={(event) =>
                                handleConstantChange(rec.id, event.target.value)
                              }
                            />
                            {itemError && (
                              <span className="field-error" role="alert">
                                {itemError}
                              </span>
                            )}
                          </div>
                        )}
                      </div>
                    )}

                    {/* Phase 7: Alternative Action Selection for non-missing recommendations */}
                    {!isMissingRec && alternatives.length > 0 && (
                      <div className="strategy-controls">
                        <div className="strategy-field" style={{ minWidth: 240 }}>
                          <label
                            htmlFor={`action-${rec.id}`}
                            className="meta-label"
                          >
                            Action to Apply
                          </label>
                          <select
                            id={`action-${rec.id}`}
                            className={`form-control${
                              itemError ? " input-error" : ""
                            }`}
                            value={selectedAction}
                            disabled={controlsDisabled}
                            onChange={(event) =>
                              handleActionChange(rec, event.target.value)
                            }
                          >
                            {!defaultSupported && (
                              <option value="">
                                Select an action to enable...
                              </option>
                            )}
                            {alternatives.map((alt) => (
                              <option key={alt.action} value={alt.action}>
                                {getActionLabel(alt.action, rec.issue)}
                              </option>
                            ))}
                          </select>
                          {itemError && (
                            <span className="field-error" role="alert">
                              {itemError}
                            </span>
                          )}
                        </div>
                      </div>
                    )}

                    {!isMissingRec && !defaultSupported && !selectedAction && (
                      <p className="rec-manual-note">
                        The default action ({rec.suggested_action}) requires
                        manual review. Choose an alternative action above to
                        enable selection.
                      </p>
                    )}
                  </div>
                </div>
              );
            })}
          </div>
        )}
      </section>

      {/* C. Cleaning Result */}
      {cleaningResult && (
        <section className="card">
          <div
            className={`alert ${
              isCleaningJobFailed || isCleaningJobActive
                ? "alert-warning"
                : "alert-success"
            }`}
            role="status"
            style={{ marginTop: 0, marginBottom: 16 }}
          >
            {isCleaningJobFailed
              ? "Earlier successful cleaning generation shown below — the latest cleaning attempt failed."
              : isCleaningJobActive
                ? "Earlier successful cleaning generation shown below while the new cleaning job runs."
                : cleaningResult.message || "Cleaning completed successfully."}
          </div>

          <h3 className="card-title" style={{ marginBottom: 14 }}>
            Cleaning Result
          </h3>

          <div className="kpi-grid">
            <div className="kpi-card">
              <span className="meta-label">Rows Before</span>
              <span className="kpi-value">
                {cleaningResult.original_records ?? "—"}
              </span>
            </div>
            <div className="kpi-card">
              <span className="meta-label">Rows After</span>
              <span className="kpi-value">
                {cleaningResult.cleaned_records ?? "—"}
              </span>
            </div>
            <div className="kpi-card">
              <span className="meta-label">Rows Removed</span>
              <span className="kpi-value">
                {rowsRemoved !== null ? rowsRemoved : "—"}
              </span>
            </div>
            <div className="kpi-card">
              <span className="meta-label">Output File</span>
              <span className="kpi-value kpi-value-text meta-mono">
                {cleaningResult.cleaned_filename || "—"}
              </span>
            </div>
          </div>

          {multipleRemoveRowsApplied && (
            <p className="card-text" style={{ marginTop: 12, fontSize: 12 }}>
              Note: When multiple row-removal actions run together, the engine
              logs the cumulative removed row count on subsequent{" "}
              <code>remove_rows</code> entries. Refer to{" "}
              <strong>Rows Removed</strong> above for the exact total.
            </p>
          )}

          {Array.isArray(cleaningResult.applied_transformations) &&
            cleaningResult.applied_transformations.length > 0 && (
              <div style={{ marginTop: 18 }}>
                <h4 className="subsection-title">Applied Recommendations</h4>
                <div className="table-scroll">
                  <table className="data-table">
                    <thead>
                      <tr>
                        <th>ID</th>
                        <th>Issue</th>
                        <th>Column</th>
                        <th>Action</th>
                        <th>Strategy / Replacement</th>
                        <th>
                          {multipleRemoveRowsApplied
                            ? "Affected Rows (cumulative for remove_rows)"
                            : "Affected Rows"}
                        </th>
                      </tr>
                    </thead>
                    <tbody>
                      {cleaningResult.applied_transformations.map((item, idx) => {
                        const logEntry = Array.isArray(
                          cleaningResult.transformation_log
                        )
                          ? cleaningResult.transformation_log[idx]
                          : null;
                        const strategyLabel =
                          logEntry?.strategy || item.strategy || "—";
                        const replacementLabel =
                          logEntry && logEntry.replacement !== undefined
                            ? ` (${logEntry.replacement})`
                            : "";
                        return (
                          <tr key={`${item.recommendation_id}-${idx}`}>
                            <td className="meta-mono">
                              {item.recommendation_id}
                            </td>
                            <td>{formatLabel(item.issue)}</td>
                            <td>{item.column || "—"}</td>
                            <td>
                              {getActionLabel(item.action, item.issue)} (
                              <code>{item.action}</code>)
                            </td>
                            <td>
                              {strategyLabel !== "—" ? (
                                <span>
                                  <code>{strategyLabel}</code>
                                  {replacementLabel}
                                </span>
                              ) : (
                                "—"
                              )}
                            </td>
                            <td>
                              {logEntry &&
                              typeof logEntry.affected_count === "number"
                                ? logEntry.affected_count
                                : "—"}
                            </td>
                          </tr>
                        );
                      })}
                    </tbody>
                  </table>
                </div>
              </div>
            )}
        </section>
      )}

      {/* D. Before vs After Cleaning Comparison */}
      {cleaningResult && cleaningResult.comparison_status === "failed" && (
        <section className="card">
          <h3 className="card-title" style={{ marginBottom: 10 }}>
            Before vs After Cleaning
          </h3>
          <div className="alert alert-warning" role="alert" style={{ marginTop: 0 }}>
            Cleaning completed successfully and your cleaned dataset was saved,
            but the comparison analysis could not be generated
            {cleaningResult.comparison_error
              ? `: ${cleaningResult.comparison_error}`
              : "."}
          </div>
        </section>
      )}

      {cleaningResult &&
        cleaningResult.comparison_status === "completed" &&
        cleaningResult.comparison && (
          <section className="card">
            <div className="section-header-row">
              <h3 className="card-title">Before vs After Cleaning</h3>
              <span className="chip">
                {cleaningResult.comparison.dataset?.source_sheet_name
                  ? `Sheet: ${cleaningResult.comparison.dataset.source_sheet_name} → ${cleaningResult.comparison.dataset.cleaned_sheet_name || "Cleaned Data"}`
                  : "Neutral comparison · same analysis config"}
              </span>
            </div>

            <div className="kpi-grid" style={{ marginBottom: 18 }}>
              <div className="kpi-card">
                <span className="meta-label">Original Records</span>
                <span className="kpi-value">
                  {fmtMetric(cleaningResult.comparison.dataset?.total_records?.before)}
                </span>
              </div>
              <div className="kpi-card">
                <span className="meta-label">Cleaned Records</span>
                <span className="kpi-value">
                  {fmtMetric(cleaningResult.comparison.dataset?.total_records?.after)}
                </span>
              </div>
              <div className="kpi-card">
                <span className="meta-label">Rows Removed</span>
                <span className="kpi-value">
                  {fmtMetric(cleaningResult.comparison.dataset?.rows_removed)}
                </span>
              </div>
              <div className="kpi-card">
                <span className="meta-label">Columns</span>
                <span className="kpi-value">
                  {fmtPair(cleaningResult.comparison.dataset?.total_columns)}
                </span>
              </div>
            </div>

            <h4 className="subsection-title">Quality Summary</h4>
            <div className="table-scroll" style={{ marginBottom: 18 }}>
              <table className="data-table">
                <thead>
                  <tr>
                    <th>Metric</th>
                    <th>Before</th>
                    <th>After</th>
                    <th>Change</th>
                  </tr>
                </thead>
                <tbody>
                  {[
                    ["Valid Records", cleaningResult.comparison.quality?.valid_records],
                    ["Invalid Records", cleaningResult.comparison.quality?.invalid_records],
                    ["Missing Values", cleaningResult.comparison.quality?.missing_values],
                    ["Duplicate Records", cleaningResult.comparison.quality?.duplicate_records],
                    ["Outliers (IQR)", cleaningResult.comparison.quality?.outliers_iqr],
                    ["Outliers (Z-score)", cleaningResult.comparison.quality?.outliers_zscore],
                    [
                      "Outliers (Modified Z-score)",
                      cleaningResult.comparison.quality?.outliers_modified_zscore,
                    ],
                  ].map(([label, pair]) => (
                    <tr key={label}>
                      <td>
                        <strong>{label}</strong>
                      </td>
                      <td>{fmtMetric(pair?.before)}</td>
                      <td>{fmtMetric(pair?.after)}</td>
                      <td>
                        <span className="chip">{fmtDelta(pair?.delta)}</span>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>

            {cleaningResult.comparison.columns &&
              Object.keys(cleaningResult.comparison.columns).length > 0 && (
                <>
                  <h4 className="subsection-title">Column-Level Comparison</h4>
                  <div className="table-scroll">
                    <table className="data-table">
                      <thead>
                        <tr>
                          <th>Column</th>
                          <th>Missing</th>
                          <th>Invalid</th>
                          <th>Mean</th>
                          <th>Median</th>
                          <th>Min</th>
                          <th>Max</th>
                          <th>Unique</th>
                          <th>IQR Outliers</th>
                        </tr>
                      </thead>
                      <tbody>
                        {Object.entries(cleaningResult.comparison.columns).map(
                          ([col, data]) => (
                            <tr key={col}>
                              <td>
                                <strong>{col}</strong>
                              </td>
                              <td>{fmtPair(data.missing_count)}</td>
                              <td>{fmtPair(data.invalid_count)}</td>
                              <td>{fmtPair(data.mean)}</td>
                              <td>{fmtPair(data.median)}</td>
                              <td>{fmtPair(data.min)}</td>
                              <td>{fmtPair(data.max)}</td>
                              <td>{fmtPair(data.unique_count)}</td>
                              <td>{fmtPair(data.outliers_iqr)}</td>
                            </tr>
                          )
                        )}
                      </tbody>
                    </table>
                  </div>
                </>
              )}

            <p className="card-text" style={{ marginTop: 12, fontSize: 12 }}>
              Changes are reported neutrally without an aggregate quality score.
              Fewer outliers or removed rows do not automatically indicate
              better data quality.
            </p>
          </section>
        )}
    </div>
  );
}
