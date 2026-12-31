import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import {
  fetchCleaningComparison,
  fetchDatasetPreview,
  fetchJobResult,
  fetchSavedAnalysis,
  fetchWorkspaceState,
  getApiErrorMessage,
} from "../api/datasets";

const DatasetContext = createContext(null);

const WORKSPACE_STORAGE_KEY = "dq_active_workspace";
const ACTIVE_JOB_STORAGE_KEY = "dq_active_analysis_job";
const ACTIVE_CLEANING_JOB_STORAGE_KEY = "dq_active_cleaning_job";

function readStoredWorkspaceRef() {
  try {
    const raw = window.sessionStorage.getItem(WORKSPACE_STORAGE_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw);
    if (!parsed || typeof parsed.uploadId !== "string" || !parsed.uploadId.trim()) {
      window.sessionStorage.removeItem(WORKSPACE_STORAGE_KEY);
      return null;
    }
    return {
      uploadId: parsed.uploadId,
      selectedSheetName:
        typeof parsed.selectedSheetName === "string" && parsed.selectedSheetName.trim()
          ? parsed.selectedSheetName
          : null,
    };
  } catch {
    return null;
  }
}

function persistWorkspaceRef(uploadId, selectedSheetName = null) {
  try {
    if (!uploadId) {
      window.sessionStorage.removeItem(WORKSPACE_STORAGE_KEY);
      return;
    }
    // Persist only the minimal workspace identifier and optional UI sheet preference.
    const payload = { uploadId };
    if (selectedSheetName) {
      payload.selectedSheetName = selectedSheetName;
    }
    window.sessionStorage.setItem(WORKSPACE_STORAGE_KEY, JSON.stringify(payload));
  } catch {
    // Ignore storage errors.
  }
}

function clearStoredWorkspaceRef() {
  try {
    window.sessionStorage.removeItem(WORKSPACE_STORAGE_KEY);
  } catch {
    // Ignore storage errors.
  }
}

function readStoredJobRef(storageKey) {
  try {
    const raw = window.sessionStorage.getItem(storageKey);
    if (!raw) return null;
    const parsed = JSON.parse(raw);
    if (
      !parsed ||
      typeof parsed.jobId !== "string" ||
      !parsed.jobId.trim() ||
      typeof parsed.uploadId !== "string" ||
      !parsed.uploadId.trim()
    ) {
      window.sessionStorage.removeItem(storageKey);
      return null;
    }
    return {
      jobId: parsed.jobId,
      uploadId: parsed.uploadId,
      createdAt:
        typeof parsed.createdAt === "string" ? parsed.createdAt : null,
      status: null,
      startedAt: null,
      completedAt: null,
      errorMessage: null,
      errorCode: null,
      resultAvailable: false,
      needsRecovery: true,
    };
  } catch {
    return null;
  }
}

function persistJobRef(storageKey, job) {
  try {
    if (!job?.jobId || !job?.uploadId) {
      window.sessionStorage.removeItem(storageKey);
      return;
    }
    // Persist only the minimal job reference — never datasets, responses, or config payloads.
    window.sessionStorage.setItem(
      storageKey,
      JSON.stringify({
        jobId: job.jobId,
        uploadId: job.uploadId,
        createdAt: job.createdAt || null,
      })
    );
  } catch {
    // Ignore storage errors (e.g. private browsing restrictions).
  }
}

function clearStoredJobRef(storageKey) {
  try {
    window.sessionStorage.removeItem(storageKey);
  } catch {
    // Ignore storage errors.
  }
}

function readStoredActiveJob() {
  return readStoredJobRef(ACTIVE_JOB_STORAGE_KEY);
}

function persistActiveJobRef(job) {
  persistJobRef(ACTIVE_JOB_STORAGE_KEY, job);
}

function clearStoredActiveJob() {
  clearStoredJobRef(ACTIVE_JOB_STORAGE_KEY);
}

export const DEFAULT_DUPLICATE_CONFIG = {
  mode: "all",
  keys: [],
};

export const DEFAULT_OUTLIER_CONFIG = {
  iqr_multiplier: "1.5",
  zscore_threshold: "3.0",
  modified_zscore_threshold: "3.5",
};

export const ALL_CHART_TYPES = [
  "histogram",
  "box",
  "scatter",
  "bar",
  "pie",
  "correlation_heatmap",
];

export const DEFAULT_EDA_CONFIG = {
  enabled_charts: [...ALL_CHART_TYPES],
  histogram_bins: "30",
  bar_top_n: "20",
  pie_top_n: "8",
  scatter_color_column: "",
  correlation_method: "pearson",
};

function duplicateConfigsMatch(a, b) {
  if (!a || !b) return false;
  if (a.mode !== b.mode) return false;
  if (a.mode === "all") return true;
  const keysA = [...(a.keys || [])].sort();
  const keysB = [...(b.keys || [])].sort();
  if (keysA.length !== keysB.length) return false;
  return keysA.every((key, idx) => key === keysB[idx]);
}

function normalizeSchemaConfigForCompare(config) {
  if (!config || typeof config !== "object") return "{}";
  const normalized = {};
  for (const col of Object.keys(config).sort()) {
    const entry = config[col] || {};
    const type = entry.type || "";
    const required = Boolean(entry.required);
    const min =
      entry.min === undefined || entry.min === null
        ? ""
        : String(entry.min).trim();
    const max =
      entry.max === undefined || entry.max === null
        ? ""
        : String(entry.max).trim();
    if (type || required || min || max) {
      normalized[col] = { type, required, min, max };
    }
  }
  return JSON.stringify(normalized);
}

function schemaOverridesToFrontendConfig(rawOverrides) {
  if (!rawOverrides || typeof rawOverrides !== "object") return {};
  const next = {};
  for (const [col, rules] of Object.entries(rawOverrides)) {
    if (!rules || typeof rules !== "object") continue;
    const type = typeof rules.type === "string" ? rules.type : "";
    const required = Boolean(rules.required);
    const min =
      rules.min === undefined || rules.min === null ? "" : String(rules.min);
    const max =
      rules.max === undefined || rules.max === null ? "" : String(rules.max);
    if (type || required || min || max) {
      next[col] = { type, required, min, max };
    }
  }
  return next;
}

function outlierConfigsMatch(a, b) {
  if (!a || !b) return true;
  const fields = [
    "iqr_multiplier",
    "zscore_threshold",
    "modified_zscore_threshold",
  ];
  return fields.every((field) => {
    const numA = Number(a[field]);
    const numB = Number(b[field]);
    if (!Number.isFinite(numA) || !Number.isFinite(numB)) {
      return String(a[field] ?? "").trim() === String(b[field] ?? "").trim();
    }
    return numA === numB;
  });
}

function edaConfigsMatch(a, b) {
  if (!a || !b) return true;
  const chartsA = [...(a.enabled_charts || [])].sort().join(",");
  const chartsB = [...(b.enabled_charts || [])].sort().join(",");
  if (chartsA !== chartsB) return false;
  if (
    String(a.correlation_method || "pearson") !==
    String(b.correlation_method || "pearson")
  ) {
    return false;
  }
  if (
    String(a.scatter_color_column || "") !==
    String(b.scatter_color_column || "")
  ) {
    return false;
  }
  for (const field of ["histogram_bins", "bar_top_n", "pie_top_n"]) {
    if (Number(a[field]) !== Number(b[field])) return false;
  }
  return true;
}

export function DatasetProvider({ children }) {
  const [uploadedDataset, setUploadedDatasetState] = useState(null);
  const [previewData, setPreviewData] = useState(null);
  const [availableSheets, setAvailableSheets] = useState([]);
  const [selectedSheetName, setSelectedSheetNameState] = useState(null);
  const [analysisSheetName, setAnalysisSheetName] = useState(null);
  const [analysisResult, setAnalysisResultState] = useState(null);
  const [analysisDuplicateConfig, setAnalysisDuplicateConfig] = useState(null);
  const [duplicateConfig, setDuplicateConfig] = useState(
    DEFAULT_DUPLICATE_CONFIG
  );
  const [schemaConfig, setSchemaConfig] = useState({});
  const [analysisSchemaConfig, setAnalysisSchemaConfig] = useState({});
  const [outlierConfig, setOutlierConfig] = useState(DEFAULT_OUTLIER_CONFIG);
  const [analysisOutlierConfig, setAnalysisOutlierConfig] = useState(null);
  const [edaConfig, setEdaConfig] = useState(DEFAULT_EDA_CONFIG);
  const [analysisEdaConfig, setAnalysisEdaConfig] = useState(null);
  const [cleaningResult, setCleaningResult] = useState(null);
  const [activeAnalysisJob, setActiveAnalysisJob] = useState(() =>
    readStoredActiveJob()
  );
  const [activeJobConfigSnapshot, setActiveJobConfigSnapshot] = useState(null);
  const [isJobPolling, setIsJobPolling] = useState(false);
  const [activeCleaningJob, setActiveCleaningJob] = useState(() =>
    readStoredJobRef(ACTIVE_CLEANING_JOB_STORAGE_KEY)
  );
  const [isCleaningJobPolling, setIsCleaningJobPolling] = useState(false);
  const [lastSuccessfulCleaningJobId, setLastSuccessfulCleaningJobId] =
    useState(null);
  const [isRestoringWorkspace, setIsRestoringWorkspace] = useState(false);
  const [workspaceError, setWorkspaceError] = useState(null);
  const [staleAnalysisInfo, setStaleAnalysisInfo] = useState(null);
  const [workspaceAnalysisAvailable, setWorkspaceAnalysisAvailable] =
    useState(false);
  const [workspaceCleaningAvailable, setWorkspaceCleaningAvailable] =
    useState(false);
  const restorationStartedRef = useRef(false);

  const clearWorkspaceError = useCallback(() => {
    setWorkspaceError(null);
  }, []);

  const clearActiveAnalysisJob = useCallback(() => {
    setActiveAnalysisJob(null);
    setActiveJobConfigSnapshot(null);
    setIsJobPolling(false);
    clearStoredActiveJob();
  }, []);

  const clearActiveCleaningJob = useCallback(() => {
    setActiveCleaningJob(null);
    setIsCleaningJobPolling(false);
    clearStoredJobRef(ACTIVE_CLEANING_JOB_STORAGE_KEY);
  }, []);

  const startCleaningJob = useCallback((job) => {
    const nextJob = {
      jobId: job.job_id,
      uploadId: job.upload_id,
      status: job.status || "queued",
      createdAt: job.created_at || new Date().toISOString(),
      startedAt: job.started_at || null,
      completedAt: job.completed_at || null,
      errorMessage: null,
      errorCode: null,
      resultAvailable: Boolean(job.result_available),
      needsRecovery: false,
    };
    setActiveCleaningJob(nextJob);
    persistJobRef(ACTIVE_CLEANING_JOB_STORAGE_KEY, nextJob);
  }, []);

  const updateActiveCleaningJob = useCallback((jobId, patch) => {
    setActiveCleaningJob((prev) => {
      if (!prev || prev.jobId !== jobId) return prev;
      return {
        ...prev,
        ...patch,
        needsRecovery: false,
      };
    });
  }, []);

  const completeCleaningJob = useCallback((jobId, result) => {
    setCleaningResult(result);
    setLastSuccessfulCleaningJobId(jobId);
    setWorkspaceCleaningAvailable(true);
    setActiveCleaningJob(null);
    setIsCleaningJobPolling(false);
    clearStoredJobRef(ACTIVE_CLEANING_JOB_STORAGE_KEY);
  }, []);

  const restoreDatasetFromCleaning = useCallback((result) => {
    if (!result?.upload_id) return;
    setUploadedDatasetState((prev) => {
      if (prev && prev.upload_id === result.upload_id) {
        return prev;
      }
      const filename = result.original_filename || "dataset";
      const extMatch = String(filename).toLowerCase().match(/\.(csv|xlsx|json)$/);
      return {
        upload_id: result.upload_id,
        filename,
        file_type: extMatch ? extMatch[1] : "",
        size_bytes: null,
        status: "cleaned",
        uploaded_at: null,
      };
    });
  }, []);

  const startAnalysisJob = useCallback((job, configSnapshot = null) => {
    const nextJob = {
      jobId: job.job_id,
      uploadId: job.upload_id,
      status: job.status || "queued",
      createdAt: job.created_at || new Date().toISOString(),
      startedAt: job.started_at || null,
      completedAt: job.completed_at || null,
      errorMessage: null,
      errorCode: null,
      resultAvailable: Boolean(job.result_available),
      needsRecovery: false,
    };
    setActiveAnalysisJob(nextJob);
    setActiveJobConfigSnapshot(configSnapshot);
    persistActiveJobRef(nextJob);
  }, []);

  const updateActiveAnalysisJob = useCallback((jobId, patch) => {
    setActiveAnalysisJob((prev) => {
      if (!prev || prev.jobId !== jobId) return prev;
      return {
        ...prev,
        ...patch,
        needsRecovery: false,
      };
    });
  }, []);

  const restoreDatasetFromAnalysis = useCallback((result) => {
    if (!result?.upload_id) return;
    setUploadedDatasetState((prev) => {
      if (prev && prev.upload_id === result.upload_id) {
        return prev;
      }
      const filename = result.dataset?.filename || "dataset";
      const extMatch = String(filename).toLowerCase().match(/\.(csv|xlsx|json)$/);
      return {
        upload_id: result.upload_id,
        filename,
        file_type: extMatch ? extMatch[1] : "",
        size_bytes: null,
        status: "analyzed",
        uploaded_at: null,
      };
    });
  }, []);

  const setSelectedSheetName = useCallback((sheetName) => {
    setSelectedSheetNameState(sheetName);
    const current = readStoredWorkspaceRef();
    if (current?.uploadId) {
      persistWorkspaceRef(current.uploadId, sheetName);
    }
  }, []);

  const setUploadedDataset = (dataset) => {
    setUploadedDatasetState(dataset);
    persistWorkspaceRef(dataset?.upload_id || null, null);
    setAvailableSheets([]);
    setSelectedSheetNameState(null);
    setAnalysisSheetName(null);
    setAnalysisResultState(null);
    setAnalysisDuplicateConfig(null);
    setDuplicateConfig(DEFAULT_DUPLICATE_CONFIG);
    setSchemaConfig({});
    setAnalysisSchemaConfig({});
    setOutlierConfig(DEFAULT_OUTLIER_CONFIG);
    setAnalysisOutlierConfig(null);
    setEdaConfig({
      ...DEFAULT_EDA_CONFIG,
      enabled_charts: [...ALL_CHART_TYPES],
    });
    setAnalysisEdaConfig(null);
    setCleaningResult(null);
    setLastSuccessfulCleaningJobId(null);
    setStaleAnalysisInfo(null);
    setWorkspaceError(null);
    setWorkspaceAnalysisAvailable(false);
    setWorkspaceCleaningAvailable(false);
    clearActiveAnalysisJob();
    clearActiveCleaningJob();
  };

  const setAnalysisResult = (
    result,
    usedDuplicateConfig = null,
    usedSchemaConfig = null,
    usedOutlierConfig = null,
    usedEdaConfig = null,
    usedSheetName = null
  ) => {
    setAnalysisResultState(result);
    setAnalysisSheetName(
      usedSheetName !== null ? usedSheetName : result?.sheet_name || null
    );

    if (usedDuplicateConfig) {
      setAnalysisDuplicateConfig({
        mode: usedDuplicateConfig.mode,
        keys: [...(usedDuplicateConfig.keys || [])],
      });
    } else if (result?.duplicates?.mode === "selected_keys") {
      setAnalysisDuplicateConfig({
        mode: "selected",
        keys: [...(result.duplicates.keys || [])],
      });
    } else if (result) {
      setAnalysisDuplicateConfig({ mode: "all", keys: [] });
    } else {
      setAnalysisDuplicateConfig(null);
    }

    if (usedSchemaConfig !== null) {
      setAnalysisSchemaConfig({ ...usedSchemaConfig });
    } else if (result?.schema_overrides) {
      const restoredSchemaCfg = schemaOverridesToFrontendConfig(
        result.schema_overrides
      );
      setSchemaConfig(restoredSchemaCfg);
      setAnalysisSchemaConfig(restoredSchemaCfg);
    } else {
      setAnalysisSchemaConfig({});
    }

    if (usedOutlierConfig !== null) {
      setAnalysisOutlierConfig({ ...usedOutlierConfig });
    } else if (result?.outlier_config) {
      setAnalysisOutlierConfig({
        iqr_multiplier: String(result.outlier_config.iqr_multiplier),
        zscore_threshold: String(result.outlier_config.zscore_threshold),
        modified_zscore_threshold: String(
          result.outlier_config.modified_zscore_threshold
        ),
      });
    } else if (result) {
      setAnalysisOutlierConfig(DEFAULT_OUTLIER_CONFIG);
    } else {
      setAnalysisOutlierConfig(null);
    }

    if (usedEdaConfig !== null) {
      setAnalysisEdaConfig({
        ...usedEdaConfig,
        enabled_charts: [...(usedEdaConfig.enabled_charts || [])],
      });
    } else if (result?.eda_config) {
      setAnalysisEdaConfig({
        enabled_charts: [
          ...(result.eda_config.enabled_charts || ALL_CHART_TYPES),
        ],
        histogram_bins: String(result.eda_config.histogram_bins ?? 30),
        bar_top_n: String(result.eda_config.bar_top_n ?? 20),
        pie_top_n: String(result.eda_config.pie_top_n ?? 8),
        scatter_color_column: result.eda_config.scatter_color_column || "",
        correlation_method: result.eda_config.correlation_method || "pearson",
      });
    } else if (result) {
      setAnalysisEdaConfig({
        ...DEFAULT_EDA_CONFIG,
        enabled_charts: [...ALL_CHART_TYPES],
      });
    } else {
      setAnalysisEdaConfig(null);
    }

    setCleaningResult(null);
    setLastSuccessfulCleaningJobId(null);
    setWorkspaceCleaningAvailable(false);
    setStaleAnalysisInfo(null);
    setWorkspaceAnalysisAvailable(Boolean(result));
  };

  const clearDataset = () => {
    setUploadedDatasetState(null);
    clearStoredWorkspaceRef();
    setPreviewData(null);
    setAvailableSheets([]);
    setSelectedSheetNameState(null);
    setAnalysisSheetName(null);
    setAnalysisResultState(null);
    setAnalysisDuplicateConfig(null);
    setDuplicateConfig(DEFAULT_DUPLICATE_CONFIG);
    setSchemaConfig({});
    setAnalysisSchemaConfig({});
    setOutlierConfig(DEFAULT_OUTLIER_CONFIG);
    setAnalysisOutlierConfig(null);
    setEdaConfig({
      ...DEFAULT_EDA_CONFIG,
      enabled_charts: [...ALL_CHART_TYPES],
    });
    setAnalysisEdaConfig(null);
    setCleaningResult(null);
    setLastSuccessfulCleaningJobId(null);
    setStaleAnalysisInfo(null);
    setWorkspaceError(null);
    setWorkspaceAnalysisAvailable(false);
    setWorkspaceCleaningAvailable(false);
    clearActiveAnalysisJob();
    clearActiveCleaningJob();
  };

  // Single-flight workspace restoration on initial application mount.
  useEffect(() => {
    if (restorationStartedRef.current) return;
    restorationStartedRef.current = true;

    const storedWorkspace = readStoredWorkspaceRef();
    const storedAnalysisJob = readStoredJobRef(ACTIVE_JOB_STORAGE_KEY);
    const storedCleaningJob = readStoredJobRef(ACTIVE_CLEANING_JOB_STORAGE_KEY);

    const candidateUploadId =
      storedWorkspace?.uploadId ||
      storedAnalysisJob?.uploadId ||
      storedCleaningJob?.uploadId ||
      null;

    if (!candidateUploadId) return undefined;

    let cancelled = false;
    setIsRestoringWorkspace(true);
    setWorkspaceError(null);

    const restore = async () => {
      let ws;
      try {
        ws = await fetchWorkspaceState(candidateUploadId);
      } catch (err) {
        if (cancelled) return;
        const status = err?.response?.status;
        if (status === 404 || status === 400) {
          // Upload no longer exists or ID is invalid — clear stale references.
          clearStoredWorkspaceRef();
          clearStoredActiveJob();
          clearStoredJobRef(ACTIVE_CLEANING_JOB_STORAGE_KEY);
          setActiveAnalysisJob(null);
          setActiveCleaningJob(null);
          setWorkspaceError(
            getApiErrorMessage(err, "Saved workspace dataset could not be found.")
          );
        } else {
          // Keep dq_active_workspace on transient network errors so refresh can retry.
          setWorkspaceError(
            getApiErrorMessage(
              err,
              "Unable to reach the server to restore your workspace."
            )
          );
        }
        setIsRestoringWorkspace(false);
        return;
      }

      if (cancelled) return;

      const upload = ws?.upload;
      if (!upload?.upload_id) {
        clearStoredWorkspaceRef();
        setIsRestoringWorkspace(false);
        return;
      }

      setUploadedDatasetState(upload);

      const sheets = Array.isArray(ws?.sheets?.available_sheets)
        ? ws.sheets.available_sheets
        : [];
      setAvailableSheets(sheets);

      let verifiedSheet = null;
      if (upload.file_type === "xlsx") {
        const preferred = storedWorkspace?.selectedSheetName;
        if (preferred && sheets.includes(preferred)) {
          verifiedSheet = preferred;
        } else {
          verifiedSheet = ws?.sheets?.selected_sheet || ws?.sheets?.active_sheet || null;
        }
      }
      setSelectedSheetNameState(verifiedSheet);
      persistWorkspaceRef(upload.upload_id, verifiedSheet);

      // Fresh preview for the verified worksheet (non-fatal).
      try {
        const preview = await fetchDatasetPreview(
          upload.upload_id,
          5,
          verifiedSheet
        );
        if (!cancelled) {
          setPreviewData(preview);
        }
      } catch {
        // Preview failure should not block workspace restoration.
      }

      if (cancelled) return;

      // Analysis state restoration.
      const analysisInfo = ws?.analysis || {};
      setWorkspaceAnalysisAvailable(Boolean(analysisInfo.has_current));
      if (analysisInfo.has_current) {
        try {
          const savedAnalysis = await fetchSavedAnalysis(upload.upload_id);
          if (!cancelled && savedAnalysis) {
            setAnalysisResultState(savedAnalysis);
            setAnalysisSheetName(savedAnalysis.sheet_name || verifiedSheet || null);

            const dupCfg =
              savedAnalysis?.duplicates?.mode === "selected_keys"
                ? {
                    mode: "selected",
                    keys: [...(savedAnalysis.duplicates.keys || [])],
                  }
                : { mode: "all", keys: [] };
            setDuplicateConfig(dupCfg);
            setAnalysisDuplicateConfig(dupCfg);

            const restoredSchemaCfg = schemaOverridesToFrontendConfig(
              savedAnalysis.schema_overrides
            );
            setSchemaConfig(restoredSchemaCfg);
            setAnalysisSchemaConfig(restoredSchemaCfg);

            const outCfg = savedAnalysis?.outlier_config
              ? {
                  iqr_multiplier: String(savedAnalysis.outlier_config.iqr_multiplier),
                  zscore_threshold: String(savedAnalysis.outlier_config.zscore_threshold),
                  modified_zscore_threshold: String(
                    savedAnalysis.outlier_config.modified_zscore_threshold
                  ),
                }
              : { ...DEFAULT_OUTLIER_CONFIG };
            setOutlierConfig(outCfg);
            setAnalysisOutlierConfig(outCfg);

            const edaCfg = savedAnalysis?.eda_config
              ? {
                  enabled_charts: [
                    ...(savedAnalysis.eda_config.enabled_charts || ALL_CHART_TYPES),
                  ],
                  histogram_bins: String(savedAnalysis.eda_config.histogram_bins ?? 30),
                  bar_top_n: String(savedAnalysis.eda_config.bar_top_n ?? 20),
                  pie_top_n: String(savedAnalysis.eda_config.pie_top_n ?? 8),
                  scatter_color_column:
                    savedAnalysis.eda_config.scatter_color_column || "",
                  correlation_method:
                    savedAnalysis.eda_config.correlation_method || "pearson",
                }
              : {
                  ...DEFAULT_EDA_CONFIG,
                  enabled_charts: [...ALL_CHART_TYPES],
                };
            setEdaConfig(edaCfg);
            setAnalysisEdaConfig(edaCfg);
            setStaleAnalysisInfo(null);
          }
        } catch (err) {
          if (!cancelled) {
            setWorkspaceError(
              getApiErrorMessage(
                err,
                "Saved analysis report could not be loaded."
              )
            );
          }
        }
      } else if (
        analysisInfo.has_stale &&
        analysisInfo.latest_job?.status === "failed"
      ) {
        setStaleAnalysisInfo({
          message:
            analysisInfo.latest_job.error_message ||
            "The latest analysis run failed. Earlier report is stale.",
          errorCode: analysisInfo.latest_job.error_code ?? null,
          jobId: analysisInfo.latest_job.job_id,
        });
      }

      if (cancelled) return;

      // Published cleaning generation restoration (independent of failed newer attempts).
      const cleaningInfo = ws?.cleaning || {};
      setWorkspaceCleaningAvailable(Boolean(cleaningInfo.available));
      if (cleaningInfo.available) {
        if (cleaningInfo.published_job_id) {
          try {
            const genResult = await fetchJobResult(cleaningInfo.published_job_id);
            if (!cancelled && genResult) {
              setCleaningResult(genResult);
              setLastSuccessfulCleaningJobId(cleaningInfo.published_job_id);
            }
          } catch {
            // Fall back to summary if job result is unavailable (e.g. legacy job_id).
            if (!cancelled && cleaningInfo.summary) {
              setCleaningResult({
                ...cleaningInfo.summary,
                message: "Cleaning completed successfully",
                comparison: null,
              });
              setLastSuccessfulCleaningJobId(cleaningInfo.published_job_id);
            }
          }
        } else if (cleaningInfo.summary) {
          let comparison = null;
          if (cleaningInfo.has_comparison) {
            try {
              comparison = await fetchCleaningComparison(upload.upload_id);
            } catch {
              comparison = null;
            }
          }
          if (!cancelled) {
            setCleaningResult({
              ...cleaningInfo.summary,
              message: "Cleaning completed successfully",
              comparison,
            });
          }
        }
      }

      if (cancelled) return;

      // Reconcile active or failed latest jobs without ever resubmitting them.
      const activeJob = ws?.active_job;
      if (activeJob?.job_type === "analysis") {
        setActiveAnalysisJob({
          jobId: activeJob.job_id,
          uploadId: activeJob.upload_id,
          status: activeJob.status,
          createdAt: activeJob.created_at,
          startedAt: activeJob.started_at,
          completedAt: activeJob.completed_at,
          errorMessage: null,
          errorCode: null,
          resultAvailable: false,
          needsRecovery: false,
        });
        persistActiveJobRef({
          jobId: activeJob.job_id,
          uploadId: activeJob.upload_id,
          createdAt: activeJob.created_at,
        });
        clearStoredJobRef(ACTIVE_CLEANING_JOB_STORAGE_KEY);
        setActiveCleaningJob(null);
      } else if (activeJob?.job_type === "cleaning") {
        setActiveCleaningJob({
          jobId: activeJob.job_id,
          uploadId: activeJob.upload_id,
          status: activeJob.status,
          createdAt: activeJob.created_at,
          startedAt: activeJob.started_at,
          completedAt: activeJob.completed_at,
          errorMessage: null,
          errorCode: null,
          resultAvailable: false,
          needsRecovery: false,
        });
        persistJobRef(ACTIVE_CLEANING_JOB_STORAGE_KEY, {
          jobId: activeJob.job_id,
          uploadId: activeJob.upload_id,
          createdAt: activeJob.created_at,
        });
        clearStoredActiveJob();
        setActiveAnalysisJob(null);
      } else {
        // No active job — clear stale active-job refs, but surface a failed latest cleaning attempt separately.
        clearStoredActiveJob();
        setActiveAnalysisJob(null);
        if (
          cleaningInfo.latest_job?.status === "failed" &&
          cleaningInfo.latest_job.job_id !== cleaningInfo.published_job_id
        ) {
          setActiveCleaningJob({
            jobId: cleaningInfo.latest_job.job_id,
            uploadId: cleaningInfo.latest_job.upload_id,
            status: "failed",
            createdAt: cleaningInfo.latest_job.created_at,
            startedAt: cleaningInfo.latest_job.started_at,
            completedAt: cleaningInfo.latest_job.completed_at,
            errorMessage: cleaningInfo.latest_job.error_message,
            errorCode: cleaningInfo.latest_job.error_code,
            resultAvailable: false,
            needsRecovery: false,
          });
        } else {
          clearStoredJobRef(ACTIVE_CLEANING_JOB_STORAGE_KEY);
          setActiveCleaningJob(null);
        }
      }

      if (!cancelled) {
        setIsRestoringWorkspace(false);
      }
    };

    restore();

    return () => {
      cancelled = true;
    };
  }, []);

  const isAnalysisOutdated = useMemo(() => {
    if (!analysisResult) return false;
    const isXlsx = uploadedDataset?.file_type === "xlsx";
    const sheetChanged =
      isXlsx &&
      Boolean(analysisSheetName) &&
      selectedSheetName !== analysisSheetName;
    const dupChanged =
      analysisDuplicateConfig &&
      !duplicateConfigsMatch(duplicateConfig, analysisDuplicateConfig);
    const schemaChanged =
      normalizeSchemaConfigForCompare(schemaConfig) !==
      normalizeSchemaConfigForCompare(analysisSchemaConfig);
    const outlierChanged =
      analysisOutlierConfig &&
      !outlierConfigsMatch(outlierConfig, analysisOutlierConfig);
    const edaChanged =
      analysisEdaConfig && !edaConfigsMatch(edaConfig, analysisEdaConfig);
    return Boolean(
      sheetChanged || dupChanged || schemaChanged || outlierChanged || edaChanged
    );
  }, [
    analysisResult,
    uploadedDataset,
    analysisSheetName,
    selectedSheetName,
    analysisDuplicateConfig,
    duplicateConfig,
    schemaConfig,
    analysisSchemaConfig,
    outlierConfig,
    analysisOutlierConfig,
    edaConfig,
    analysisEdaConfig,
  ]);

  return (
    <DatasetContext.Provider
      value={{
        uploadedDataset,
        setUploadedDataset,
        previewData,
        setPreviewData,
        availableSheets,
        setAvailableSheets,
        selectedSheetName,
        setSelectedSheetName,
        analysisSheetName,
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
        isAnalysisOutdated,
        cleaningResult,
        setCleaningResult,
        activeAnalysisJob,
        activeJobConfigSnapshot,
        isJobPolling,
        setIsJobPolling,
        startAnalysisJob,
        updateActiveAnalysisJob,
        clearActiveAnalysisJob,
        restoreDatasetFromAnalysis,
        activeCleaningJob,
        isCleaningJobPolling,
        setIsCleaningJobPolling,
        lastSuccessfulCleaningJobId,
        startCleaningJob,
        updateActiveCleaningJob,
        clearActiveCleaningJob,
        completeCleaningJob,
        restoreDatasetFromCleaning,
        isRestoringWorkspace,
        workspaceError,
        clearWorkspaceError,
        staleAnalysisInfo,
        workspaceAnalysisAvailable,
        workspaceCleaningAvailable,
        clearDataset,
      }}
    >
      {children}
    </DatasetContext.Provider>
  );
}

export function useDataset() {
  const context = useContext(DatasetContext);
  if (!context) {
    throw new Error("useDataset must be used within a DatasetProvider");
  }
  return context;
}
