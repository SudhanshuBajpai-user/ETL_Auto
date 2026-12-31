import apiClient from "./client";

export const MAX_UPLOAD_SIZE_MB = 200;
export const ACCEPTED_EXTENSIONS = [".csv", ".xlsx", ".json"];

export async function registerAccount(email, password) {
  const response = await apiClient.post("/api/v1/auth/register", {
    email,
    password,
  });
  return response.data;
}

export async function loginAccount(email, password) {
  const response = await apiClient.post("/api/v1/auth/login", {
    email,
    password,
  });
  return response.data;
}

export async function logoutAccount() {
  const response = await apiClient.post("/api/v1/auth/logout");
  return response.data;
}

export async function fetchCurrentUser() {
  const response = await apiClient.get("/api/v1/auth/me");
  return response.data;
}

export async function fetchUploadQuota() {
  const response = await apiClient.get("/api/v1/auth/quota");
  return response.data;
}

// Exact actions supported by backend/app/services/cleaning_service.py
export const SUPPORTED_CLEANING_ACTIONS = new Set([
  "keep",
  "remove_rows",
  "fill_missing",
  "set_missing",
  "replace_invalid_with_missing",
  "replace_value",
  "cap_values",
]);

export function getApiErrorMessage(error, fallback = "Something went wrong.") {
  if (!error?.response) {
    return "Cannot connect to the backend server. Make sure FastAPI is running.";
  }

  const { status, data } = error.response;
  const detail =
    typeof data?.detail === "string"
      ? data.detail
      : Array.isArray(data?.detail)
        ? data.detail.map((item) => item.msg || String(item)).join("; ")
        : null;

  if (detail) {
    return detail;
  }

  if (status === 413) {
    return `File exceeds the ${MAX_UPLOAD_SIZE_MB} MB upload limit.`;
  }
  if (status === 429) {
    return data?.detail || "Daily upload limit reached. Please try again tomorrow.";
  }
  if (status === 410) {
    return data?.detail || "This upload has expired and is no longer available.";
  }
  if (status === 401) {
    return data?.detail || "Please sign in to continue.";
  }
  if (status === 403) {
    return data?.detail || "You do not have permission to perform this action.";
  }
  if (status === 415) {
    return "Unsupported file format. Upload a CSV, XLSX, or JSON file.";
  }
  if (status === 400) {
    return "The uploaded file or request is invalid.";
  }
  if (status === 404) {
    return "The requested dataset could not be found.";
  }

  return fallback;
}

async function getBlobErrorMessage(error, fallback = "Download failed.") {
  if (!error?.response) {
    return "Cannot connect to the backend server. Make sure FastAPI is running.";
  }

  const { data } = error.response;
  if (data instanceof Blob) {
    try {
      const text = await data.text();
      const parsed = JSON.parse(text);
      if (typeof parsed?.detail === "string") {
        return parsed.detail;
      }
    } catch {
      // Fall through to status-based message.
    }
  }

  return getApiErrorMessage(error, fallback);
}

function sanitizeFilename(name, fallback = "download") {
  const cleaned = String(name || "")
    .replace(/\\/g, "/")
    .split("/")
    .pop()
    .replace(/[\r\n"]/g, "")
    .trim();
  return cleaned || fallback;
}

function extractFilenameFromDisposition(header, fallback) {
  if (typeof header === "string" && header.trim()) {
    const utf8Match = header.match(/filename\*=UTF-8''([^;]+)/i);
    if (utf8Match?.[1]) {
      try {
        return sanitizeFilename(decodeURIComponent(utf8Match[1]), fallback);
      } catch {
        // Fall through to plain filename match.
      }
    }

    const match = header.match(/filename="?([^";]+)"?/i);
    if (match?.[1]) {
      return sanitizeFilename(match[1], fallback);
    }
  }

  return sanitizeFilename(fallback, "download");
}

function triggerBlobDownload(blob, filename) {
  const url = window.URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.setAttribute("download", sanitizeFilename(filename, "download"));
  document.body.appendChild(link);
  link.click();
  document.body.removeChild(link);
  window.setTimeout(() => {
    window.URL.revokeObjectURL(url);
  }, 100);
}

async function downloadExport(endpoint, fallbackFilename, errorFallback) {
  try {
    const response = await apiClient.get(endpoint, {
      responseType: "blob",
    });

    const filename = extractFilenameFromDisposition(
      response.headers?.["content-disposition"],
      fallbackFilename
    );
    const contentType = response.headers?.["content-type"] || response.data?.type;
    const blob =
      response.data instanceof Blob
        ? response.data
        : new Blob([response.data], { type: contentType || "application/octet-stream" });

    triggerBlobDownload(blob, filename);
    return { filename };
  } catch (error) {
    const message = await getBlobErrorMessage(error, errorFallback);
    throw new Error(message);
  }
}

export async function uploadDatasetFile(file, onUploadProgress) {
  const formData = new FormData();
  formData.append("file", file);

  const response = await apiClient.post("/api/v1/uploads", formData, {
    headers: {
      "Content-Type": "multipart/form-data",
    },
    onUploadProgress: (progressEvent) => {
      if (!onUploadProgress) return;
      if (progressEvent.total) {
        const percent = Math.round(
          (progressEvent.loaded * 100) / progressEvent.total
        );
        onUploadProgress(Math.min(percent, 100));
      }
    },
  });

  return response.data;
}

export async function fetchUserUploads(limit = 20, offset = 0) {
  const response = await apiClient.get("/api/v1/uploads", {
    params: { limit, offset },
  });
  return response.data;
}

export async function fetchUploadDetail(uploadId) {
  const response = await apiClient.get(
    `/api/v1/uploads/${encodeURIComponent(uploadId)}`
  );
  return response.data;
}

export async function fetchWorkspaceState(uploadId) {
  const response = await apiClient.get(
    `/api/v1/uploads/${encodeURIComponent(uploadId)}/workspace`
  );
  return response.data;
}

export async function fetchWorkbookSheets(uploadId) {
  const response = await apiClient.get(`/api/v1/uploads/${uploadId}/sheets`);
  return response.data;
}

export async function fetchDatasetPreview(uploadId, limit = 5, sheetName = null) {
  const params = { limit };
  if (sheetName) {
    params.sheet_name = sheetName;
  }

  const response = await apiClient.get(`/api/v1/uploads/${uploadId}/preview`, {
    params,
  });

  return response.data;
}

function buildAnalysisPayload(options = {}) {
  const payload = {};
  if (options.sheetName) {
    payload.sheet_name = options.sheetName;
  }
  if (Array.isArray(options.duplicateKeys) && options.duplicateKeys.length > 0) {
    payload.duplicate_keys = options.duplicateKeys;
  }
  if (
    options.schemaOverrides &&
    typeof options.schemaOverrides === "object" &&
    Object.keys(options.schemaOverrides).length > 0
  ) {
    payload.schema_overrides = options.schemaOverrides;
  }
  if (
    options.outlierConfig &&
    typeof options.outlierConfig === "object" &&
    Object.keys(options.outlierConfig).length > 0
  ) {
    payload.outlier_config = options.outlierConfig;
  }
  if (
    options.edaConfig &&
    typeof options.edaConfig === "object" &&
    Object.keys(options.edaConfig).length > 0
  ) {
    payload.eda_config = options.edaConfig;
  }
  return payload;
}

export async function analyzeDataset(uploadId, options = {}) {
  const payload = buildAnalysisPayload(options);
  const hasBody = Object.keys(payload).length > 0;
  const response = await apiClient.post(
    `/api/v1/uploads/${uploadId}/analyze`,
    hasBody ? payload : undefined
  );

  return response.data;
}

export async function submitAnalysisJob(uploadId, options = {}) {
  const payload = buildAnalysisPayload(options);
  const hasBody = Object.keys(payload).length > 0;
  const response = await apiClient.post(
    `/api/v1/uploads/${uploadId}/analysis-jobs`,
    hasBody ? payload : undefined
  );

  return response.data;
}

export async function fetchJobStatus(jobId) {
  const response = await apiClient.get(
    `/api/v1/jobs/${encodeURIComponent(jobId)}`
  );

  return response.data;
}

export async function fetchSavedAnalysis(uploadId) {
  const response = await apiClient.get(
    `/api/v1/uploads/${uploadId}/analysis`
  );

  return response.data;
}

function buildCleaningPayload(
  approvedRecommendationIds,
  sheetName = null,
  cleaningChoices = [],
  recommendationChoices = []
) {
  const payload = {
    approved_recommendation_ids: approvedRecommendationIds,
  };
  if (Array.isArray(cleaningChoices) && cleaningChoices.length > 0) {
    payload.cleaning_choices = cleaningChoices;
  }
  if (Array.isArray(recommendationChoices) && recommendationChoices.length > 0) {
    payload.recommendation_choices = recommendationChoices;
  }
  if (sheetName) {
    payload.sheet_name = sheetName;
  }
  return payload;
}

export async function cleanDataset(
  uploadId,
  approvedRecommendationIds,
  sheetName = null,
  cleaningChoices = [],
  recommendationChoices = []
) {
  const payload = buildCleaningPayload(
    approvedRecommendationIds,
    sheetName,
    cleaningChoices,
    recommendationChoices
  );

  const response = await apiClient.post(
    `/api/v1/uploads/${uploadId}/clean`,
    payload
  );

  return response.data;
}

export async function submitCleaningJob(
  uploadId,
  approvedRecommendationIds,
  sheetName = null,
  cleaningChoices = [],
  recommendationChoices = []
) {
  const payload = buildCleaningPayload(
    approvedRecommendationIds,
    sheetName,
    cleaningChoices,
    recommendationChoices
  );

  const response = await apiClient.post(
    `/api/v1/uploads/${uploadId}/cleaning-jobs`,
    payload
  );

  return response.data;
}

export async function fetchJobResult(jobId) {
  const response = await apiClient.get(
    `/api/v1/jobs/${encodeURIComponent(jobId)}/result`
  );

  return response.data;
}

export async function fetchAnalysisFigure(uploadId, figureId) {
  const response = await apiClient.get(
    `/api/v1/uploads/${uploadId}/figures/${encodeURIComponent(figureId)}`
  );
  return response.data?.figure;
}

export async function fetchCleaningComparison(uploadId) {
  const response = await apiClient.get(
    `/api/v1/uploads/${uploadId}/cleaning-comparison`
  );
  return response.data;
}

export async function downloadCleanedDataset(
  uploadId,
  fallbackFilename = "cleaned_dataset.csv"
) {
  return downloadExport(
    `/api/v1/uploads/${uploadId}/exports/cleaned`,
    fallbackFilename,
    "Unable to download the cleaned dataset."
  );
}

export async function downloadQualityReport(
  uploadId,
  fallbackFilename = "quality_report.json"
) {
  return downloadExport(
    `/api/v1/uploads/${uploadId}/exports/report`,
    fallbackFilename,
    "Unable to download the data quality report."
  );
}

export async function downloadEdaReport(
  uploadId,
  fallbackFilename = "eda_report.json"
) {
  return downloadExport(
    `/api/v1/uploads/${uploadId}/exports/eda`,
    fallbackFilename,
    "Unable to download the EDA report."
  );
}
