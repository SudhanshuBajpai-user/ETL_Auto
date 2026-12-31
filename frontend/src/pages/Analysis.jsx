import { useEffect, useMemo, useRef, useState } from "react";
import { Link } from "react-router-dom";
import {
  fetchJobStatus,
  fetchSavedAnalysis,
  getApiErrorMessage,
  submitAnalysisJob,
} from "../api/datasets";
import RemotePlotlyChart from "../components/RemotePlotlyChart";
import {
  ALL_CHART_TYPES,
  DEFAULT_EDA_CONFIG,
  DEFAULT_OUTLIER_CONFIG,
  useDataset,
} from "../context/DatasetContext";

const INITIAL_POLL_MS = 1800;
const SLOW_POLL_AFTER_MS = 30000;
const SLOW_POLL_MS = 5000;
const ERROR_RETRY_POLL_MS = 4000;

const CHART_TYPE_LABELS = {
  histogram: "Histogram",
  box: "Box plot",
  scatter: "Scatter plot",
  bar: "Bar chart",
  pie: "Pie chart",
  correlation_heatmap: "Correlation heatmap",
};

const NUMERIC_TYPES = new Set(["integer", "float"]);

function fmt(value, digits = 2) {
  if (value === null || value === undefined || value === "") {
    return "—";
  }
  if (typeof value === "number") {
    if (!Number.isFinite(value)) return "—";
    return Number.isInteger(value) ? String(value) : value.toFixed(digits);
  }
  return String(value);
}

function formatFigureLabel(key) {
  return String(key)
    .replace(/__/g, " · ")
    .replace(/_/g, " ")
    .replace(/\b\w/g, (ch) => ch.toUpperCase());
}

function formatDuplicateMode(mode) {
  if (mode === "exact") return "All columns (exact match)";
  if (mode === "selected_keys") return "Selected columns";
  return mode ? String(mode).replace(/_/g, " ") : "—";
}

function isNumericType(type) {
  return NUMERIC_TYPES.has(type);
}

export default function Analysis() {
  const {
    uploadedDataset,
    previewData,
    analysisResult,
    setAnalysisResult,
    duplicateConfig,
    setDuplicateConfig,
    schemaConfig,
    setSchemaConfig,
    outlierConfig,
    setOutlierConfig,
    edaConfig,
    setEdaConfig,
    selectedSheetName,
    isAnalysisOutdated,
    activeAnalysisJob,
    activeCleaningJob,
    activeJobConfigSnapshot,
    staleAnalysisInfo,
    isRestoringWorkspace,
    setIsJobPolling,
    startAnalysisJob,
    updateActiveAnalysisJob,
    clearActiveAnalysisJob,
    restoreDatasetFromAnalysis,
  } = useDataset();

  const [isSubmitting, setIsSubmitting] = useState(false);
  const [error, setError] = useState(null);
  const [pollWarning, setPollWarning] = useState(null);
  const [configError, setConfigError] = useState(null);
  const [schemaError, setSchemaError] = useState(null);
  const [outlierError, setOutlierError] = useState(null);
  const [edaError, setEdaError] = useState(null);
  const [corrMethod, setCorrMethod] = useState("pearson");

  const configSnapshotRef = useRef(activeJobConfigSnapshot);
  configSnapshotRef.current = activeJobConfigSnapshot;

  const isJobActive = Boolean(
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
  const isJobFailed = activeAnalysisJob?.status === "failed";
  const controlsDisabled = isSubmitting || isJobActive || isCleaningJobActive;

  const activeJobId = activeAnalysisJob?.jobId || null;
  const activeJobUploadId = activeAnalysisJob?.uploadId || null;
  const shouldPoll = Boolean(
    activeJobId &&
      activeJobUploadId &&
      (activeAnalysisJob.status === "queued" ||
        activeAnalysisJob.status === "running" ||
        activeAnalysisJob.needsRecovery)
  );

  // Never associate a persisted job with a different uploaded dataset.
  useEffect(() => {
    if (
      activeJobUploadId &&
      uploadedDataset?.upload_id &&
      uploadedDataset.upload_id !== activeJobUploadId
    ) {
      clearActiveAnalysisJob();
    }
  }, [activeJobUploadId, uploadedDataset?.upload_id, clearActiveAnalysisJob]);

  // Recursive setTimeout polling — prevents overlapping requests and survives navigation/refresh.
  useEffect(() => {
    if (!shouldPoll || !activeJobId || !activeJobUploadId) {
      setIsJobPolling(false);
      return undefined;
    }

    let cancelled = false;
    let timeoutId = null;
    const pollStartedAt = Date.now();

    setIsJobPolling(true);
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
          clearActiveAnalysisJob();
          setPollWarning(null);
          setError(
            getApiErrorMessage(
              err,
              "The analysis job could not be found or has expired."
            )
          );
          return;
        }
        // Transient network / server error — do not mark the backend job as failed.
        setPollWarning(
          "Temporary connection issue while checking analysis status. Retrying..."
        );
        scheduleNext(ERROR_RETRY_POLL_MS);
        return;
      }

      if (cancelled) return;
      setPollWarning(null);

      // Guard against unexpected upload mismatch.
      if (job.upload_id !== activeJobUploadId) {
        clearActiveAnalysisJob();
        setError("Analysis job metadata did not match the selected dataset.");
        return;
      }

      if (job.status === "queued" || job.status === "running") {
        updateActiveAnalysisJob(activeJobId, {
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
        updateActiveAnalysisJob(activeJobId, {
          status: "failed",
          startedAt: job.started_at || null,
          completedAt: job.completed_at || null,
          errorMessage:
            job.error_message || "The analysis job failed during processing.",
          errorCode: job.error_code ?? null,
          resultAvailable: false,
        });
        setIsJobPolling(false);
        return;
      }

      if (job.status === "succeeded") {
        if (job.result_available !== true) {
          updateActiveAnalysisJob(activeJobId, {
            status: "failed",
            startedAt: job.started_at || null,
            completedAt: job.completed_at || null,
            errorMessage:
              "The analysis job finished, but its result file is not available.",
            errorCode: 404,
            resultAvailable: false,
          });
          setIsJobPolling(false);
          return;
        }

        try {
          const result = await fetchSavedAnalysis(job.upload_id);
          if (cancelled) return;
          const snapshot = configSnapshotRef.current;
          restoreDatasetFromAnalysis(result);
          setAnalysisResult(
            result,
            snapshot?.duplicateConfig || null,
            snapshot?.schemaConfig ?? null,
            snapshot?.outlierConfig ?? null,
            snapshot?.edaConfig ?? null,
            snapshot?.sheetName ?? null
          );
          setError(null);
          clearActiveAnalysisJob();
        } catch (err) {
          if (cancelled) return;
          updateActiveAnalysisJob(activeJobId, {
            status: "failed",
            startedAt: job.started_at || null,
            completedAt: job.completed_at || null,
            errorMessage: getApiErrorMessage(
              err,
              "Analysis completed, but the saved report could not be loaded."
            ),
            errorCode: err?.response?.status ?? null,
            resultAvailable: false,
          });
          setIsJobPolling(false);
        }
        return;
      }

      // Unexpected status: keep user informed and stop polling.
      clearActiveAnalysisJob();
      setError(`Received unexpected job status: "${job.status}".`);
    };

    pollOnce();

    return () => {
      cancelled = true;
      if (timeoutId !== null) {
        window.clearTimeout(timeoutId);
      }
      setIsJobPolling(false);
    };
  }, [
    shouldPoll,
    activeJobId,
    activeJobUploadId,
    setIsJobPolling,
    updateActiveAnalysisJob,
    clearActiveAnalysisJob,
    restoreDatasetFromAnalysis,
    setAnalysisResult,
  ]);

  const availableColumns = useMemo(() => {
    if (Array.isArray(previewData?.columns) && previewData.columns.length > 0) {
      return previewData.columns;
    }
    if (
      Array.isArray(analysisResult?.dataset?.columns) &&
      analysisResult.dataset.columns.length > 0
    ) {
      return analysisResult.dataset.columns;
    }
    return [];
  }, [previewData, analysisResult]);

  const inferredSchema = useMemo(
    () =>
      analysisResult?.inferred_schema &&
      typeof analysisResult.inferred_schema === "object"
        ? analysisResult.inferred_schema
        : {},
    [analysisResult]
  );

  const handleDuplicateModeChange = (mode) => {
    setConfigError(null);
    setDuplicateConfig((prev) => ({
      mode,
      keys: mode === "all" ? [] : prev.keys,
    }));
  };

  const handleToggleDuplicateKey = (column) => {
    setConfigError(null);
    setDuplicateConfig((prev) => {
      const exists = prev.keys.includes(column);
      return {
        ...prev,
        keys: exists
          ? prev.keys.filter((key) => key !== column)
          : [...prev.keys, column],
      };
    });
  };

  const updateColumnSchema = (column, patch) => {
    setSchemaError(null);
    setSchemaConfig((prev) => {
      const current = prev[column] || {
        type: "",
        required: false,
        min: "",
        max: "",
      };
      const updated = { ...current, ...patch };
      // Clear min/max when explicitly switching to a non-numeric type
      if (patch.type && !isNumericType(patch.type)) {
        updated.min = "";
        updated.max = "";
      }
      return {
        ...prev,
        [column]: updated,
      };
    });
  };

  const resetColumnSchema = (column) => {
    setSchemaError(null);
    setSchemaConfig((prev) => {
      const next = { ...prev };
      delete next[column];
      return next;
    });
  };

  const resetAllSchema = () => {
    setSchemaError(null);
    setSchemaConfig({});
  };

  const handleOutlierChange = (field, value) => {
    setOutlierError(null);
    setOutlierConfig((prev) => ({
      ...prev,
      [field]: value,
    }));
  };

  const handleRestoreOutlierDefaults = () => {
    setOutlierError(null);
    setOutlierConfig(DEFAULT_OUTLIER_CONFIG);
  };

  const buildValidatedOutlierConfig = () => {
    const fields = [
      { key: "iqr_multiplier", label: "IQR multiplier" },
      { key: "zscore_threshold", label: "Z-score threshold" },
      { key: "modified_zscore_threshold", label: "Modified Z-score threshold" },
    ];
    const parsed = {};

    for (const { key, label } of fields) {
      const raw = String(outlierConfig[key] ?? "").trim();
      if (!raw) {
        return { error: `${label} is required.` };
      }
      const num = Number(raw);
      if (!Number.isFinite(num) || num <= 0) {
        return {
          error: `${label} must be a finite number greater than zero.`,
        };
      }
      parsed[key] = num;
    }

    return { config: parsed };
  };

  const handleToggleChart = (chartType) => {
    setEdaError(null);
    setEdaConfig((prev) => {
      const exists = prev.enabled_charts.includes(chartType);
      return {
        ...prev,
        enabled_charts: exists
          ? prev.enabled_charts.filter((c) => c !== chartType)
          : [...prev.enabled_charts, chartType],
      };
    });
  };

  const handleEdaFieldChange = (field, value) => {
    setEdaError(null);
    setEdaConfig((prev) => ({
      ...prev,
      [field]: value,
    }));
  };

  const handleRestoreEdaDefaults = () => {
    setEdaError(null);
    setEdaConfig({
      ...DEFAULT_EDA_CONFIG,
      enabled_charts: [...ALL_CHART_TYPES],
    });
  };

  const buildValidatedEdaConfig = () => {
    const intSpecs = [
      { key: "histogram_bins", label: "Histogram bins", min: 1, max: 200 },
      { key: "bar_top_n", label: "Bar chart top categories", min: 1, max: 100 },
      { key: "pie_top_n", label: "Pie chart top categories", min: 2, max: 50 },
    ];

    const parsed = {
      enabled_charts: Array.from(new Set(edaConfig.enabled_charts)),
      scatter_color_column: edaConfig.scatter_color_column || null,
      correlation_method: edaConfig.correlation_method || "pearson",
    };

    for (const spec of intSpecs) {
      const raw = String(edaConfig[spec.key] ?? "").trim();
      if (!raw || !/^\d+$/.test(raw)) {
        return {
          error: `${spec.label} must be an integer between ${spec.min} and ${spec.max}.`,
        };
      }
      const val = Number(raw);
      if (val < spec.min || val > spec.max) {
        return {
          error: `${spec.label} must be between ${spec.min} and ${spec.max}.`,
        };
      }
      parsed[spec.key] = val;
    }

    return { config: parsed };
  };

  const buildValidatedSchemaOverrides = () => {
    const overrides = {};

    for (const column of availableColumns) {
      const entry = schemaConfig[column];
      if (!entry) continue;

      const override = {};
      const selectedType = entry.type || "";
      const inferredType = inferredSchema[column] || "unknown";
      const effectiveType = selectedType || inferredType;
      const numeric = isNumericType(effectiveType);

      if (selectedType) {
        override.type = selectedType;
      }
      if (entry.required) {
        override.required = true;
      }

      const rawMin = String(entry.min ?? "").trim();
      const rawMax = String(entry.max ?? "").trim();

      if (rawMin || rawMax) {
        if (!numeric) {
          return {
            error: `Minimum and maximum constraints are only supported for numeric columns (column "${column}" is ${effectiveType}).`,
          };
        }

        let parsedMin;
        let parsedMax;

        if (rawMin) {
          parsedMin = Number(rawMin);
          if (!Number.isFinite(parsedMin)) {
            return {
              error: `Minimum value for column "${column}" must be a finite number.`,
            };
          }
          override.min = parsedMin;
        }

        if (rawMax) {
          parsedMax = Number(rawMax);
          if (!Number.isFinite(parsedMax)) {
            return {
              error: `Maximum value for column "${column}" must be a finite number.`,
            };
          }
          override.max = parsedMax;
        }

        if (
          parsedMin !== undefined &&
          parsedMax !== undefined &&
          parsedMin > parsedMax
        ) {
          return {
            error: `Minimum cannot exceed maximum for column "${column}".`,
          };
        }
      }

      if (Object.keys(override).length > 0) {
        overrides[column] = override;
      }
    }

    return { overrides };
  };

  const handleRunAnalysis = async () => {
    if (
      !uploadedDataset?.upload_id ||
      isSubmitting ||
      isJobActive ||
      isCleaningJobActive
    ) {
      return;
    }

    setError(null);
    setPollWarning(null);
    setConfigError(null);
    setSchemaError(null);
    setOutlierError(null);
    setEdaError(null);

    const requestOptions = {};
    const snapshotDuplicate = { mode: duplicateConfig.mode, keys: [] };
    const effectiveSheetName =
      uploadedDataset.file_type === "xlsx" ? selectedSheetName : null;

    if (effectiveSheetName) {
      requestOptions.sheetName = effectiveSheetName;
    }

    if (duplicateConfig.mode === "selected") {
      const uniqueKeys = Array.from(new Set(duplicateConfig.keys));
      if (uniqueKeys.length === 0) {
        setConfigError(
          "Select at least one column for duplicate detection, or switch to All columns."
        );
        return;
      }
      if (availableColumns.length > 0) {
        const invalidKeys = uniqueKeys.filter(
          (key) => !availableColumns.includes(key)
        );
        if (invalidKeys.length > 0) {
          setConfigError(
            `Invalid column(s) selected: ${invalidKeys.join(", ")}.`
          );
          return;
        }
      }
      requestOptions.duplicateKeys = uniqueKeys;
      snapshotDuplicate.keys = uniqueKeys;
    }

    const { overrides, error: schemaValidationError } =
      buildValidatedSchemaOverrides();
    if (schemaValidationError) {
      setSchemaError(schemaValidationError);
      return;
    }
    if (Object.keys(overrides).length > 0) {
      requestOptions.schemaOverrides = overrides;
    }

    const { config: parsedOutlierConfig, error: outlierValidationError } =
      buildValidatedOutlierConfig();
    if (outlierValidationError) {
      setOutlierError(outlierValidationError);
      return;
    }
    requestOptions.outlierConfig = parsedOutlierConfig;

    const { config: parsedEdaConfig, error: edaValidationError } =
      buildValidatedEdaConfig();
    if (edaValidationError) {
      setEdaError(edaValidationError);
      return;
    }
    requestOptions.edaConfig = parsedEdaConfig;

    const configSnapshot = {
      duplicateConfig: snapshotDuplicate,
      schemaConfig: { ...schemaConfig },
      outlierConfig: { ...outlierConfig },
      edaConfig: {
        ...edaConfig,
        enabled_charts: [...edaConfig.enabled_charts],
      },
      sheetName: effectiveSheetName,
    };

    setIsSubmitting(true);

    try {
      const job = await submitAnalysisJob(
        uploadedDataset.upload_id,
        requestOptions
      );
      startAnalysisJob(job, configSnapshot);
    } catch (err) {
      setError(
        getApiErrorMessage(err, "Unable to submit the analysis job.")
      );
    } finally {
      setIsSubmitting(false);
    }
  };

  if (!uploadedDataset && activeAnalysisJob) {
    return (
      <div>
        <div className="page-header">
          <h2 className="page-title">Analysis &amp; EDA</h2>
          <p className="page-subtitle">
            Recovering status for your active analysis job.
          </p>
        </div>

        <section className="card job-status-card" role="status">
          <div className="job-status-row">
            {isJobActive && <span className="spinner" aria-hidden="true" />}
            <div>
              <h3 className="card-title" style={{ marginBottom: 4 }}>
                {activeAnalysisJob.status === "queued"
                  ? "Analysis Queued"
                  : activeAnalysisJob.status === "running"
                    ? "Analysis Running"
                    : activeAnalysisJob.status === "failed"
                      ? "Analysis Failed"
                      : "Checking Job Status"}
              </h3>
              <p className="card-text">
                {activeAnalysisJob.status === "queued"
                  ? "Analysis is queued and waiting to start."
                  : activeAnalysisJob.status === "running"
                    ? "Analysis is running. You can navigate to other pages while processing continues."
                    : activeAnalysisJob.status === "failed"
                      ? activeAnalysisJob.errorMessage ||
                        "The analysis job failed during processing."
                      : "Checking the latest status of your analysis job with the server..."}
              </p>
            </div>
          </div>

          <div className="job-status-meta">
            <span>
              Job ID: <code>{activeAnalysisJob.jobId}</code>
            </span>
            {activeAnalysisJob.createdAt && (
              <span>
                Submitted:{" "}
                {new Date(activeAnalysisJob.createdAt).toLocaleTimeString()}
              </span>
            )}
          </div>

          {pollWarning && (
            <div className="alert alert-warning" role="status">
              {pollWarning}
            </div>
          )}

          {isJobFailed && (
            <div className="button-group" style={{ marginTop: 14 }}>
              <button
                type="button"
                className="btn btn-secondary btn-sm"
                onClick={clearActiveAnalysisJob}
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
          <h2 className="page-title">Analysis</h2>
          <p className="page-subtitle">
            Review data quality checks, profiling metrics, correlations, and EDA
            visualizations for an uploaded dataset.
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
            No dataset is currently loaded. Upload a CSV, XLSX, or JSON file to
            run automated quality and exploratory analysis.
          </p>
          <Link to="/upload" className="btn btn-primary" style={{ marginTop: 18 }}>
            Go to Upload Dataset
          </Link>
        </section>
      </div>
    );
  }

  const dataset = analysisResult?.dataset || null;
  const schema = analysisResult?.schema || {};
  const validation = analysisResult?.validation || null;
  const duplicates = analysisResult?.duplicates || null;
  const profilingCols = analysisResult?.profiling?.columns || {};
  const eda = analysisResult?.eda || null;
  const edaStatsCols = eda?.statistics?.columns || {};
  const correlations = eda?.correlations || null;
  const chartRecs = Array.isArray(eda?.chart_recommendations)
    ? eda.chart_recommendations
    : [];
  const embeddedFigures =
    eda?.figures && typeof eda.figures === "object" ? eda.figures : {};
  const figureIds = Array.isArray(eda?.figure_ids) && eda.figure_ids.length > 0
    ? eda.figure_ids
    : Object.keys(embeddedFigures);

  const schemaEntries = Object.entries(schema);
  const totalMissingValues = Object.values(edaStatsCols).reduce(
    (sum, col) =>
      sum + (typeof col?.missing_count === "number" ? col.missing_count : 0),
    0
  );

  const numericColumns = Object.entries(edaStatsCols).filter(
    ([, col]) => col?.kind === "numeric"
  );
  const categoricalColumns = Object.entries(edaStatsCols).filter(
    ([, col]) => col?.kind === "categorical"
  );

  const activeCorr = correlations?.[corrMethod] || null;
  const hasCorrMatrix =
    activeCorr &&
    Array.isArray(activeCorr.columns) &&
    activeCorr.columns.length >= 2 &&
    Array.isArray(activeCorr.matrix);

  const hasAnySchemaOverride = Object.keys(schemaConfig).length > 0;

  return (
    <div>
      <div className="page-header page-header-row">
        <div>
          <h2 className="page-title">Analysis &amp; EDA</h2>
          <p className="page-subtitle">
            Automated data quality checks, statistical profiling, correlations,
            and visualizations for <strong>{uploadedDataset.filename}</strong>.
          </p>
        </div>

        <button
          type="button"
          className="btn btn-primary"
          onClick={handleRunAnalysis}
          disabled={controlsDisabled}
        >
          {isSubmitting
            ? "Submitting..."
            : activeAnalysisJob?.status === "queued"
              ? "Queued..."
              : activeAnalysisJob?.status === "running"
                ? "Running Analysis..."
                : activeAnalysisJob?.needsRecovery
                  ? "Checking Status..."
                  : analysisResult
                    ? "Re-run Analysis"
                    : "Run Analysis"}
        </button>
      </div>

      {/* Duplicate Detection Configuration */}
      <section className="card" style={{ marginBottom: 16 }}>
        <div className="section-header-row">
          <h3 className="card-title">Duplicate Detection Settings</h3>
          {isAnalysisOutdated && (
            <span className="status-badge status-warning">Outdated results</span>
          )}
        </div>

        <p className="card-text" style={{ fontSize: 13, marginBottom: 12 }}>
          Choose how duplicate records are identified before running analysis.
          <strong> All columns</strong> matches only completely identical rows.
          <strong> Selected columns</strong> flags records that share the same
          values in your chosen key column(s), even if other fields differ (for
          example, matching on <code>email</code>).
        </p>

        <div
          className="radio-group"
          role="radiogroup"
          aria-label="Duplicate detection mode"
        >
          <label className="radio-option">
            <input
              type="radio"
              name="duplicate-mode"
              value="all"
              checked={duplicateConfig.mode === "all"}
              disabled={controlsDisabled}
              onChange={() => handleDuplicateModeChange("all")}
            />
            <span>All columns (default)</span>
          </label>

          <label className="radio-option">
            <input
              type="radio"
              name="duplicate-mode"
              value="selected"
              checked={duplicateConfig.mode === "selected"}
              disabled={controlsDisabled || availableColumns.length === 0}
              onChange={() => handleDuplicateModeChange("selected")}
            />
            <span>Selected columns</span>
          </label>
        </div>

        {duplicateConfig.mode === "selected" && (
          <div style={{ marginTop: 14 }}>
            <div className="meta-label" style={{ marginBottom: 8 }}>
              Select Duplicate Key Columns ({duplicateConfig.keys.length}{" "}
              selected)
            </div>
            {availableColumns.length === 0 ? (
              <p className="card-text" style={{ fontSize: 13 }}>
                No columns available yet. Preview the dataset or run analysis
                with All columns first.
              </p>
            ) : (
              <div className="checkbox-grid">
                {availableColumns.map((column) => {
                  const checked = duplicateConfig.keys.includes(column);
                  return (
                    <label
                      key={column}
                      className={`checkbox-pill${checked ? " checked" : ""}`}
                    >
                      <input
                        type="checkbox"
                        checked={checked}
                        disabled={controlsDisabled}
                        onChange={() => handleToggleDuplicateKey(column)}
                      />
                      <span>{column}</span>
                    </label>
                  );
                })}
              </div>
            )}
          </div>
        )}

        {configError && (
          <div className="alert alert-error" role="alert">
            {configError}
          </div>
        )}

        {isAnalysisOutdated && !configError && !schemaError && (
          <div className="alert alert-warning" role="status">
            Analysis settings have changed since the last run. Click{" "}
            <strong>Re-run Analysis</strong> to update validation, duplicate
            counts, profiling, and cleaning recommendations.
          </div>
        )}
      </section>

      {/* Schema & Validation Settings */}
      {availableColumns.length > 0 && (
        <section className="card" style={{ marginBottom: 16 }}>
          <div className="section-header-row">
            <h3 className="card-title">Schema &amp; Validation Settings</h3>
            <button
              type="button"
              className="btn btn-secondary btn-sm"
              onClick={resetAllSchema}
              disabled={controlsDisabled || !hasAnySchemaOverride}
            >
              Reset All
            </button>
          </div>

          <p className="card-text" style={{ fontSize: 13, marginBottom: 14 }}>
            Optionally override inferred column types, mark required fields, or
            set numeric minimum/maximum validation bounds. Changes take effect
            when you click <strong>Run Analysis</strong> /{" "}
            <strong>Re-run Analysis</strong>.
          </p>

          <div className="table-scroll">
            <table className="data-table">
              <thead>
                <tr>
                  <th>Column</th>
                  <th>Inferred Type</th>
                  <th>Expected Type</th>
                  <th>Required</th>
                  <th>Min</th>
                  <th>Max</th>
                  <th>Action</th>
                </tr>
              </thead>
              <tbody>
                {availableColumns.map((column) => {
                  const inferredType = inferredSchema[column] || "—";
                  const entry = schemaConfig[column] || {
                    type: "",
                    required: false,
                    min: "",
                    max: "",
                  };
                  const effectiveType = entry.type || inferredSchema[column] || "";
                  const numeric = isNumericType(effectiveType);
                  const hasOverride = Boolean(schemaConfig[column]);

                  return (
                    <tr key={column}>
                      <td>
                        <strong>{column}</strong>
                      </td>
                      <td>
                        <span className="chip">{inferredType}</span>
                      </td>
                      <td>
                        <select
                          className="form-control form-control-sm"
                          value={entry.type || ""}
                          disabled={controlsDisabled}
                          aria-label={`Expected type for ${column}`}
                          onChange={(event) =>
                            updateColumnSchema(column, {
                              type: event.target.value,
                            })
                          }
                        >
                          <option value="">Use inferred type</option>
                          <option value="integer">Integer</option>
                          <option value="float">Float</option>
                          <option value="string">String</option>
                          <option value="boolean">Boolean</option>
                        </select>
                      </td>
                      <td>
                        <input
                          type="checkbox"
                          checked={Boolean(entry.required)}
                          disabled={controlsDisabled}
                          aria-label={`Mark ${column} as required`}
                          onChange={(event) =>
                            updateColumnSchema(column, {
                              required: event.target.checked,
                            })
                          }
                        />
                      </td>
                      <td>
                        {numeric ? (
                          <input
                            type="number"
                            step="any"
                            className="form-control form-control-sm bound-input"
                            placeholder="None"
                            value={entry.min ?? ""}
                            disabled={controlsDisabled}
                            aria-label={`Minimum value for ${column}`}
                            onChange={(event) =>
                              updateColumnSchema(column, {
                                min: event.target.value,
                              })
                            }
                          />
                        ) : (
                          <span className="cell-muted">—</span>
                        )}
                      </td>
                      <td>
                        {numeric ? (
                          <input
                            type="number"
                            step="any"
                            className="form-control form-control-sm bound-input"
                            placeholder="None"
                            value={entry.max ?? ""}
                            disabled={controlsDisabled}
                            aria-label={`Maximum value for ${column}`}
                            onChange={(event) =>
                              updateColumnSchema(column, {
                                max: event.target.value,
                              })
                            }
                          />
                        ) : (
                          <span className="cell-muted">—</span>
                        )}
                      </td>
                      <td>
                        <button
                          type="button"
                          className="btn btn-secondary btn-sm"
                          disabled={controlsDisabled || !hasOverride}
                          onClick={() => resetColumnSchema(column)}
                        >
                          Reset
                        </button>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>

          {schemaError && (
            <div className="alert alert-error" role="alert">
              {schemaError}
            </div>
          )}
        </section>
      )}

      {/* Advanced Settings: Outlier Detection Thresholds */}
      <details className="card advanced-details" style={{ marginBottom: 16 }}>
        <summary className="advanced-summary">
          <span>Advanced Settings — Outlier Detection</span>
          <span className="chip">
            IQR {outlierConfig.iqr_multiplier} · Z {outlierConfig.zscore_threshold} · Mod Z{" "}
            {outlierConfig.modified_zscore_threshold}
          </span>
        </summary>

        <div className="advanced-body">
          <div className="section-header-row">
            <p className="card-text" style={{ fontSize: 13 }}>
              Adjust thresholds used by the numeric profiler and outlier
              recommendations. Smaller values flag more outliers; larger values
              are more permissive.
            </p>
            <button
              type="button"
              className="btn btn-secondary btn-sm"
              disabled={controlsDisabled}
              onClick={handleRestoreOutlierDefaults}
            >
              Restore Defaults
            </button>
          </div>

          <div className="outlier-grid">
            <div className="strategy-field">
              <label htmlFor="outlier-iqr" className="meta-label">
                IQR Multiplier (default: 1.5)
              </label>
              <input
                id="outlier-iqr"
                type="number"
                step="any"
                min="0.0001"
                className="form-control"
                value={outlierConfig.iqr_multiplier}
                disabled={controlsDisabled}
                onChange={(event) =>
                  handleOutlierChange("iqr_multiplier", event.target.value)
                }
              />
              <span className="field-help">
                Flags values outside Q1 − k×IQR and Q3 + k×IQR (min 4 values).
              </span>
            </div>

            <div className="strategy-field">
              <label htmlFor="outlier-zscore" className="meta-label">
                Z-score Threshold (default: 3.0)
              </label>
              <input
                id="outlier-zscore"
                type="number"
                step="any"
                min="0.0001"
                className="form-control"
                value={outlierConfig.zscore_threshold}
                disabled={controlsDisabled}
                onChange={(event) =>
                  handleOutlierChange("zscore_threshold", event.target.value)
                }
              />
              <span className="field-help">
                Flags values more than N standard deviations from the mean.
              </span>
            </div>

            <div className="strategy-field">
              <label htmlFor="outlier-modz" className="meta-label">
                Modified Z-score Threshold (default: 3.5)
              </label>
              <input
                id="outlier-modz"
                type="number"
                step="any"
                min="0.0001"
                className="form-control"
                value={outlierConfig.modified_zscore_threshold}
                disabled={controlsDisabled}
                onChange={(event) =>
                  handleOutlierChange(
                    "modified_zscore_threshold",
                    event.target.value
                  )
                }
              />
              <span className="field-help">
                Robust median/MAD-based score for skewed distributions.
              </span>
            </div>
          </div>

          {outlierError && (
            <div className="alert alert-error" role="alert">
              {outlierError}
            </div>
          )}
        </div>
      </details>

      {/* Visualization Settings */}
      <details className="card advanced-details" style={{ marginBottom: 16 }}>
        <summary className="advanced-summary">
          <span>Visualization Settings</span>
          <span className="chip">
            {edaConfig.enabled_charts.length} / {ALL_CHART_TYPES.length} charts ·{" "}
            {edaConfig.correlation_method}
          </span>
        </summary>

        <div className="advanced-body">
          <div className="section-header-row">
            <p className="card-text" style={{ fontSize: 13 }}>
              Choose which visualizations to generate and customize their
              parameters. Changes apply on the next analysis run.
            </p>
            <button
              type="button"
              className="btn btn-secondary btn-sm"
              disabled={controlsDisabled}
              onClick={handleRestoreEdaDefaults}
            >
              Restore Defaults
            </button>
          </div>

          <div style={{ marginBottom: 14 }}>
            <div className="meta-label" style={{ marginBottom: 8 }}>
              Enabled Chart Types
            </div>
            <div className="checkbox-grid">
              {ALL_CHART_TYPES.map((chartType) => {
                const checked = edaConfig.enabled_charts.includes(chartType);
                return (
                  <label
                    key={chartType}
                    className={`checkbox-pill${checked ? " checked" : ""}`}
                  >
                    <input
                      type="checkbox"
                      checked={checked}
                      disabled={controlsDisabled}
                      onChange={() => handleToggleChart(chartType)}
                    />
                    <span>{CHART_TYPE_LABELS[chartType] || chartType}</span>
                  </label>
                );
              })}
            </div>
          </div>

          <div className="outlier-grid">
            <div className="strategy-field">
              <label htmlFor="eda-hist-bins" className="meta-label">
                Histogram Bins (default: 30)
              </label>
              <input
                id="eda-hist-bins"
                type="number"
                min="1"
                max="200"
                step="1"
                className="form-control"
                value={edaConfig.histogram_bins}
                disabled={controlsDisabled}
                onChange={(event) =>
                  handleEdaFieldChange("histogram_bins", event.target.value)
                }
              />
              <span className="field-help">Integer between 1 and 200.</span>
            </div>

            <div className="strategy-field">
              <label htmlFor="eda-bar-top" className="meta-label">
                Bar Chart Categories (default: 20)
              </label>
              <input
                id="eda-bar-top"
                type="number"
                min="1"
                max="100"
                step="1"
                className="form-control"
                value={edaConfig.bar_top_n}
                disabled={controlsDisabled}
                onChange={(event) =>
                  handleEdaFieldChange("bar_top_n", event.target.value)
                }
              />
              <span className="field-help">Top N categories (1–100).</span>
            </div>

            <div className="strategy-field">
              <label htmlFor="eda-pie-top" className="meta-label">
                Pie Chart Categories (default: 8)
              </label>
              <input
                id="eda-pie-top"
                type="number"
                min="2"
                max="50"
                step="1"
                className="form-control"
                value={edaConfig.pie_top_n}
                disabled={controlsDisabled}
                onChange={(event) =>
                  handleEdaFieldChange("pie_top_n", event.target.value)
                }
              />
              <span className="field-help">Top N categories (2–50).</span>
            </div>

            <div className="strategy-field">
              <label htmlFor="eda-scatter-color" className="meta-label">
                Scatter Color Column
              </label>
              <select
                id="eda-scatter-color"
                className="form-control"
                value={edaConfig.scatter_color_column}
                disabled={controlsDisabled || availableColumns.length === 0}
                onChange={(event) =>
                  handleEdaFieldChange(
                    "scatter_color_column",
                    event.target.value
                  )
                }
              >
                <option value="">No color grouping</option>
                {availableColumns.map((col) => (
                  <option key={col} value={col}>
                    {col}
                  </option>
                ))}
              </select>
              <span className="field-help">
                Optional column to color scatter plot points.
              </span>
            </div>

            <div className="strategy-field">
              <span className="meta-label">Correlation Heatmap Method</span>
              <div className="segmented-control" role="radiogroup" aria-label="Correlation heatmap method">
                <button
                  type="button"
                  role="radio"
                  aria-checked={edaConfig.correlation_method === "pearson"}
                  className={`segment-btn${
                    edaConfig.correlation_method === "pearson" ? " active" : ""
                  }`}
                  disabled={controlsDisabled}
                  onClick={() =>
                    handleEdaFieldChange("correlation_method", "pearson")
                  }
                >
                  Pearson
                </button>
                <button
                  type="button"
                  role="radio"
                  aria-checked={edaConfig.correlation_method === "spearman"}
                  className={`segment-btn${
                    edaConfig.correlation_method === "spearman" ? " active" : ""
                  }`}
                  disabled={controlsDisabled}
                  onClick={() =>
                    handleEdaFieldChange("correlation_method", "spearman")
                  }
                >
                  Spearman
                </button>
              </div>
              <span className="field-help">
                Applies to the heatmap figure; both tables remain available.
              </span>
            </div>
          </div>

          {edaError && (
            <div className="alert alert-error" role="alert">
              {edaError}
            </div>
          )}
        </div>
      </details>

      {error && (
        <div
          className="alert alert-error"
          role="alert"
          style={{ marginBottom: 16 }}
        >
          {error}
        </div>
      )}

      {isRestoringWorkspace && (
        <div className="alert alert-info" role="status" style={{ marginBottom: 16 }}>
          Restoring workspace and saved analysis state...
        </div>
      )}

      {staleAnalysisInfo && !isJobActive && !isJobFailed && (
        <div className="alert alert-warning" role="alert" style={{ marginBottom: 16 }}>
          <strong>Previous analysis report is stale.</strong>{" "}
          {staleAnalysisInfo.message} Click <strong>Run Analysis</strong> to
          generate a fresh report.
        </div>
      )}

      {isCleaningJobActive && (
        <div
          className="alert alert-info"
          role="status"
          style={{ marginBottom: 16 }}
        >
          A cleaning job is currently active for this dataset. Wait for it to
          finish before running a new analysis.{" "}
          <Link to="/cleaning" className="card-link" style={{ display: "inline", marginTop: 0 }}>
            View Cleaning →
          </Link>
        </div>
      )}

      {isJobActive && (
        <section className="card job-status-card" role="status">
          <div className="job-status-row">
            <span className="spinner" aria-hidden="true" />
            <div>
              <h3 className="card-title" style={{ marginBottom: 4 }}>
                {activeAnalysisJob.status === "queued"
                  ? "Analysis Queued"
                  : activeAnalysisJob.status === "running"
                    ? "Analysis Running"
                    : "Checking Job Status"}
              </h3>
              <p className="card-text">
                {activeAnalysisJob.status === "queued"
                  ? "Analysis is queued and waiting to start."
                  : activeAnalysisJob.status === "running"
                    ? "Analysis is running. You can navigate to other pages while processing continues."
                    : "Checking the latest status of your analysis job with the server..."}
              </p>
            </div>
          </div>
          <div className="job-status-meta">
            <span>
              Job ID: <code>{activeAnalysisJob.jobId}</code>
            </span>
            {activeAnalysisJob.createdAt && (
              <span>
                Submitted:{" "}
                {new Date(activeAnalysisJob.createdAt).toLocaleTimeString()}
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

      {isJobFailed && (
        <section className="card job-status-card" role="alert">
          <div className="section-header-row">
            <h3 className="card-title" style={{ color: "#b91c1c" }}>
              Analysis Job Failed
            </h3>
            <div className="button-group">
              <button
                type="button"
                className="btn btn-secondary btn-sm"
                onClick={clearActiveAnalysisJob}
              >
                Dismiss
              </button>
              <button
                type="button"
                className="btn btn-primary btn-sm"
                onClick={handleRunAnalysis}
                disabled={controlsDisabled}
              >
                Retry Analysis
              </button>
            </div>
          </div>
          <p className="card-text">
            {activeAnalysisJob.errorMessage ||
              "The analysis job failed during processing."}
          </p>
          <div className="job-status-meta">
            <span>
              Job ID: <code>{activeAnalysisJob.jobId}</code>
            </span>
            {activeAnalysisJob.errorCode != null && (
              <span>Code: {activeAnalysisJob.errorCode}</span>
            )}
          </div>
          {analysisResult && (
            <div className="alert alert-warning" style={{ marginTop: 12 }}>
              Previous analysis result shown below — it does{" "}
              <strong>not</strong> reflect the failed re-analysis job.
            </div>
          )}
        </section>
      )}

      {!analysisResult && !isJobActive && !isJobFailed && (
        <section className="card empty-state">
          <span className="empty-state-badge">Ready</span>
          <h3>Ready to Analyze</h3>
          <p>
            Click <strong>Run Analysis</strong> to inspect data quality,
            descriptive statistics, correlations, and generated visualizations.
          </p>
        </section>
      )}

      {analysisResult && (
        <>
          {isJobActive && (
            <div
              className="alert alert-warning"
              role="status"
              style={{ marginBottom: 16 }}
            >
              Showing previous analysis results while the new analysis job runs.
            </div>
          )}
          {/* A. Dataset Overview */}
          <section className="card">
            <h3 className="card-title" style={{ marginBottom: 14 }}>
              Dataset Overview
            </h3>
            <div className="kpi-grid">
              <div className="kpi-card">
                <span className="meta-label">Filename</span>
                <span className="kpi-value kpi-value-text">
                  {dataset?.filename || uploadedDataset.filename}
                </span>
              </div>
              <div className="kpi-card">
                <span className="meta-label">Total Records</span>
                <span className="kpi-value">
                  {fmt(dataset?.total_records)}
                </span>
              </div>
              <div className="kpi-card">
                <span className="meta-label">Total Columns</span>
                <span className="kpi-value">
                  {Array.isArray(dataset?.columns)
                    ? dataset.columns.length
                    : schemaEntries.length}
                </span>
              </div>
              <div className="kpi-card">
                <span className="meta-label">File Type</span>
                <span className="kpi-value kpi-value-text">
                  {String(uploadedDataset.file_type || "—").toUpperCase()}
                </span>
              </div>
            </div>
          </section>

          {/* B. Data Quality Summary */}
          {(validation || duplicates) && (
            <section className="card">
              <div className="section-header-row">
                <h3 className="card-title">Data Quality Summary</h3>
                {duplicates?.mode && (
                  <span className="chip">
                    Duplicate mode: {formatDuplicateMode(duplicates.mode)}
                  </span>
                )}
              </div>

              <div className="kpi-grid">
                <div className="kpi-card">
                  <span className="meta-label">Valid Records</span>
                  <span className="kpi-value">
                    {fmt(validation?.valid_count)}
                  </span>
                </div>
                <div className="kpi-card">
                  <span className="meta-label">Invalid Records</span>
                  <span className="kpi-value">
                    {fmt(validation?.invalid_count)}
                  </span>
                </div>
                <div className="kpi-card">
                  <span className="meta-label">Missing Values</span>
                  <span className="kpi-value">{fmt(totalMissingValues)}</span>
                </div>
                <div className="kpi-card">
                  <span className="meta-label">Duplicate Records</span>
                  <span className="kpi-value">
                    {fmt(duplicates?.duplicate_count)}
                  </span>
                </div>
              </div>

              {duplicates && (
                <div className="duplicate-summary-meta">
                  <span>
                    Mode:{" "}
                    <strong>{formatDuplicateMode(duplicates.mode)}</strong>
                  </span>
                  {Array.isArray(duplicates.keys) &&
                    duplicates.keys.length > 0 && (
                      <span>
                        Key columns:{" "}
                        <strong>{duplicates.keys.join(", ")}</strong>
                      </span>
                    )}
                  {typeof duplicates.skipped_records === "number" && (
                    <span>
                      Skipped records:{" "}
                      <strong>{duplicates.skipped_records}</strong>
                    </span>
                  )}
                </div>
              )}

              {Array.isArray(validation?.invalid_records_preview) &&
                validation.invalid_records_preview.length > 0 && (
                  <div style={{ marginTop: 18 }}>
                    <h4 className="subsection-title">
                      Invalid Records Sample (showing{" "}
                      {validation.invalid_records_preview.length} of{" "}
                      {validation.invalid_count})
                    </h4>
                    <div className="table-scroll">
                      <table className="data-table">
                        <thead>
                          <tr>
                            <th>Row</th>
                            <th>Errors</th>
                            <th>Record</th>
                          </tr>
                        </thead>
                        <tbody>
                          {validation.invalid_records_preview.map((item, idx) => (
                            <tr key={`${item.row_index}-${idx}`}>
                              <td>{item.row_index}</td>
                              <td>
                                {Array.isArray(item.errors)
                                  ? item.errors.join("; ")
                                  : "—"}
                              </td>
                              <td className="meta-mono">
                                {JSON.stringify(item.record)}
                              </td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  </div>
                )}
            </section>
          )}

          {/* C. Final Merged Schema */}
          {schemaEntries.length > 0 && (
            <section className="card">
              <h3 className="card-title" style={{ marginBottom: 14 }}>
                Final Schema
              </h3>
              <div className="table-scroll">
                <table className="data-table">
                  <thead>
                    <tr>
                      <th>Column</th>
                      <th>Inferred Type</th>
                      <th>Final Type</th>
                      <th>Required</th>
                      <th>Constraints</th>
                      <th>Missing</th>
                      <th>Invalid</th>
                    </tr>
                  </thead>
                  <tbody>
                    {schemaEntries.map(([col, rules]) => {
                      const stat = edaStatsCols[col];
                      const prof = profilingCols[col];
                      const inferredType = inferredSchema[col] || rules?.type || "unknown";
                      const finalType = rules?.type || "unknown";
                      const constraints = [];
                      if (rules?.min !== undefined && rules?.min !== null) {
                        constraints.push(`min: ${rules.min}`);
                      }
                      if (rules?.max !== undefined && rules?.max !== null) {
                        constraints.push(`max: ${rules.max}`);
                      }
                      return (
                        <tr key={col}>
                          <td>
                            <strong>{col}</strong>
                          </td>
                          <td>
                            <span className="chip">{inferredType}</span>
                          </td>
                          <td>
                            <span className="chip">{finalType}</span>
                          </td>
                          <td>{rules?.required ? "Yes" : "No"}</td>
                          <td>
                            {constraints.length > 0
                              ? constraints.join(", ")
                              : "—"}
                          </td>
                          <td>{fmt(stat?.missing_count ?? prof?.missing_count)}</td>
                          <td>
                            {stat?.invalid_count !== undefined
                              ? fmt(stat.invalid_count)
                              : prof?.invalid_count !== undefined
                                ? fmt(prof.invalid_count)
                                : "—"}
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            </section>
          )}

          {/* D. Numeric Column Profiling & Descriptive Statistics */}
          {numericColumns.length > 0 && (
            <section className="card">
              <div className="section-header-row">
                <h3 className="card-title">
                  Numeric Column Profiling &amp; Statistics
                </h3>
                {analysisResult.outlier_config && (
                  <span className="chip">
                    Thresholds: IQR {analysisResult.outlier_config.iqr_multiplier}{" "}
                    · Z {analysisResult.outlier_config.zscore_threshold} · Mod Z{" "}
                    {analysisResult.outlier_config.modified_zscore_threshold}
                  </span>
                )}
              </div>
              <div className="table-scroll">
                <table className="data-table">
                  <thead>
                    <tr>
                      <th>Column</th>
                      <th>Count</th>
                      <th>Mean</th>
                      <th>Median</th>
                      <th>Mode</th>
                      <th>Std</th>
                      <th>Min</th>
                      <th>Q1</th>
                      <th>Q3</th>
                      <th>Max</th>
                      <th>Outliers (IQR / Z / Mod Z)</th>
                    </tr>
                  </thead>
                  <tbody>
                    {numericColumns.map(([col, info]) => {
                      const s = info?.statistics || {};
                      const anomalies = profilingCols[col]?.anomalies || {};
                      const iqrCount = anomalies.iqr?.count;
                      const zCount = anomalies.zscore?.count;
                      const mzCount = anomalies.modified_zscore?.count;
                      const outlierLabel =
                        iqrCount !== undefined ||
                        zCount !== undefined ||
                        mzCount !== undefined
                          ? `${fmt(iqrCount)} / ${fmt(zCount)} / ${fmt(mzCount)}`
                          : "—";
                      return (
                        <tr key={col}>
                          <td>
                            <strong>{col}</strong>
                          </td>
                          <td>{fmt(s.count)}</td>
                          <td>{fmt(s.mean)}</td>
                          <td>{fmt(s.median)}</td>
                          <td>{fmt(s.mode)}</td>
                          <td>{fmt(s.std)}</td>
                          <td>{fmt(s.min)}</td>
                          <td>{fmt(s.q1)}</td>
                          <td>{fmt(s.q3)}</td>
                          <td>{fmt(s.max)}</td>
                          <td>{outlierLabel}</td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            </section>
          )}

          {/* D2. Categorical Column Statistics */}
          {categoricalColumns.length > 0 && (
            <section className="card">
              <h3 className="card-title" style={{ marginBottom: 14 }}>
                Categorical Column Statistics
              </h3>
              <div className="table-scroll">
                <table className="data-table">
                  <thead>
                    <tr>
                      <th>Column</th>
                      <th>Count</th>
                      <th>Unique</th>
                      <th>Mode</th>
                      <th>Mode Frequency</th>
                      <th>Top Values</th>
                    </tr>
                  </thead>
                  <tbody>
                    {categoricalColumns.map(([col, info]) => {
                      const s = info?.statistics || {};
                      const topValues = Array.isArray(s.top_values)
                        ? s.top_values
                            .slice(0, 3)
                            .map((tv) => `${tv.value} (${tv.frequency})`)
                            .join(", ")
                        : "—";
                      return (
                        <tr key={col}>
                          <td>
                            <strong>{col}</strong>
                          </td>
                          <td>{fmt(s.count)}</td>
                          <td>{fmt(s.unique_count)}</td>
                          <td>{fmt(s.mode)}</td>
                          <td>{fmt(s.mode_frequency)}</td>
                          <td>{topValues || "—"}</td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            </section>
          )}

          {/* E1. Correlations */}
          {hasCorrMatrix && (
            <section className="card">
              <div className="section-header-row">
                <h3 className="card-title">Correlations</h3>
                <div className="segmented-control" role="tablist">
                  <button
                    type="button"
                    role="tab"
                    aria-selected={corrMethod === "pearson"}
                    className={`segment-btn${corrMethod === "pearson" ? " active" : ""}`}
                    onClick={() => setCorrMethod("pearson")}
                  >
                    Pearson
                  </button>
                  <button
                    type="button"
                    role="tab"
                    aria-selected={corrMethod === "spearman"}
                    className={`segment-btn${corrMethod === "spearman" ? " active" : ""}`}
                    onClick={() => setCorrMethod("spearman")}
                  >
                    Spearman
                  </button>
                </div>
              </div>

              <div className="table-scroll">
                <table className="data-table">
                  <thead>
                    <tr>
                      <th>Column</th>
                      {activeCorr.columns.map((col) => (
                        <th key={col}>{col}</th>
                      ))}
                    </tr>
                  </thead>
                  <tbody>
                    {activeCorr.columns.map((rowCol, i) => (
                      <tr key={rowCol}>
                        <td>
                          <strong>{rowCol}</strong>
                        </td>
                        {activeCorr.columns.map((colCol, j) => (
                          <td key={colCol}>
                            {fmt(activeCorr.matrix[i]?.[j], 3)}
                          </td>
                        ))}
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
              {correlations?.note && (
                <p className="card-text" style={{ marginTop: 10, fontSize: 12 }}>
                  {correlations.note}
                </p>
              )}
            </section>
          )}

          {/* E2. Chart Recommendations */}
          {chartRecs.length > 0 && (
            <section className="card">
              <h3 className="card-title" style={{ marginBottom: 14 }}>
                Recommended Charts
              </h3>
              <div className="rec-chip-grid">
                {chartRecs.map((rec, idx) => (
                  <div key={`${rec.chart}-${idx}`} className="rec-card">
                    <div className="rec-card-header">
                      <span className="chip">{rec.chart}</span>
                      <span className="meta-label">
                        {Array.isArray(rec.columns)
                          ? rec.columns.join(", ")
                          : ""}
                      </span>
                    </div>
                    <p className="card-text" style={{ fontSize: 13 }}>
                      {rec.reason}
                    </p>
                  </div>
                ))}
              </div>
            </section>
          )}

          {/* E3. Visualizations */}
          <section className="card">
            <div className="section-header-row">
              <h3 className="card-title">Visualizations</h3>
              {analysisResult.eda_config && (
                <span className="chip">
                  Bins: {analysisResult.eda_config.histogram_bins} · Bar top:{" "}
                  {analysisResult.eda_config.bar_top_n} · Pie top:{" "}
                  {analysisResult.eda_config.pie_top_n} · Heatmap:{" "}
                  {analysisResult.eda_config.correlation_method}
                </span>
              )}
            </div>

            {figureIds.length === 0 ? (
              <div className="chart-fallback">
                No visualizations were generated for the current dataset and
                chart selection. Enable chart types in Visualization Settings or
                verify the dataset has suitable numeric/categorical columns.
              </div>
            ) : (
              <div className="chart-grid">
                {figureIds.map((figId) => (
                  <div key={figId} className="chart-card">
                    <div className="chart-card-title">
                      {formatFigureLabel(figId)}
                    </div>
                    <RemotePlotlyChart
                      uploadId={analysisResult.upload_id || uploadedDataset.upload_id}
                      figureId={figId}
                      inlineFigure={embeddedFigures[figId]}
                      title={formatFigureLabel(figId)}
                    />
                  </div>
                ))}
              </div>
            )}
          </section>
        </>
      )}
    </div>
  );
}
