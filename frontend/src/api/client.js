import axios from "axios";

// Use same-origin relative URLs in Vite dev mode (proxied via vite.config.js)
// so HttpOnly SameSite=Lax cookies and CSRF cookies always share the frontend origin.
const API_BASE_URL = import.meta.env.DEV
  ? ""
  : import.meta.env.VITE_API_BASE_URL || "";

function readCookie(name) {
  const escaped = name.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  const match = document.cookie.match(new RegExp(`(?:^|; )${escaped}=([^;]*)`));
  return match ? decodeURIComponent(match[1]) : null;
}

const apiClient = axios.create({
  baseURL: API_BASE_URL,
  timeout: 30000,
  withCredentials: true,
  headers: {
    Accept: "application/json",
  },
});

const NO_REFRESH_PATHS = [
  "/api/v1/auth/login",
  "/api/v1/auth/register",
  "/api/v1/auth/refresh",
  "/api/v1/auth/logout",
];

// In-memory CSRF token only (never stored in localStorage or sessionStorage).
let inMemoryCsrfToken = null;
let refreshPromise = null;
let onAuthFailureCallback = null;
let lastRefreshSuccessAt = 0;

const authChannel =
  typeof BroadcastChannel !== "undefined"
    ? new BroadcastChannel("dq_auth_channel")
    : null;

if (authChannel) {
  authChannel.onmessage = (event) => {
    const data = event?.data;
    if (!data || typeof data !== "object") return;
    if (data.type === "refresh_succeeded") {
      lastRefreshSuccessAt = Date.now();
      if (typeof data.csrfToken === "string") {
        inMemoryCsrfToken = data.csrfToken;
      }
    } else if (data.type === "auth_failed" || data.type === "logged_out") {
      inMemoryCsrfToken = null;
      if (onAuthFailureCallback) {
        onAuthFailureCallback();
      }
    }
  };
}

export function setCsrfToken(token) {
  inMemoryCsrfToken = typeof token === "string" && token ? token : null;
}

export function getCsrfToken() {
  return inMemoryCsrfToken || readCookie("dq_csrf");
}

export function notifyLoggedOut() {
  inMemoryCsrfToken = null;
  if (authChannel) {
    authChannel.postMessage({ type: "logged_out" });
  }
}

export function setOnAuthFailure(callback) {
  onAuthFailureCallback = typeof callback === "function" ? callback : null;
}

apiClient.interceptors.request.use((config) => {
  const method = String(config.method || "get").toLowerCase();
  if (["post", "put", "patch", "delete"].includes(method)) {
    const csrfToken = getCsrfToken();
    if (csrfToken) {
      config.headers = config.headers || {};
      config.headers["X-CSRF-Token"] = csrfToken;
    }
  }
  return config;
});

async function performSingleRefresh(startedAt) {
  // If another tab just rotated tokens while we waited for the lock, skip calling /refresh again.
  if (lastRefreshSuccessAt >= startedAt) {
    return;
  }
  const csrfToken = getCsrfToken();
  if (!csrfToken) {
    throw new Error("No active session CSRF token available for refresh.");
  }
  const res = await apiClient.post("/api/v1/auth/refresh", undefined, {
    headers: { "X-CSRF-Token": csrfToken },
  });
  const nextCsrf = res?.data?.csrf_token;
  if (nextCsrf) {
    setCsrfToken(nextCsrf);
  }
  lastRefreshSuccessAt = Date.now();
  if (authChannel) {
    authChannel.postMessage({
      type: "refresh_succeeded",
      csrfToken: nextCsrf || null,
    });
  }
}

function runCoordinatedRefresh() {
  if (!refreshPromise) {
    const startedAt = Date.now();
    const run = async () => {
      if (typeof navigator !== "undefined" && navigator.locks?.request) {
        await navigator.locks.request("dq_jwt_refresh", async () => {
          await performSingleRefresh(startedAt);
        });
      } else {
        await performSingleRefresh(startedAt);
      }
    };
    refreshPromise = run().finally(() => {
      refreshPromise = null;
    });
  }
  return refreshPromise;
}

apiClient.interceptors.response.use(
  (response) => response,
  async (error) => {
    const status = error?.response?.status;
    const originalRequest = error?.config;
    const url = String(originalRequest?.url || "");

    const isInitialUnauthenticatedMe =
      url.includes("/api/v1/auth/me") && !getCsrfToken();

    const shouldSkipRefresh =
      status !== 401 ||
      !originalRequest ||
      originalRequest._retry ||
      isInitialUnauthenticatedMe ||
      NO_REFRESH_PATHS.some((path) => url.includes(path));

    if (shouldSkipRefresh) {
      return Promise.reject(error);
    }

    originalRequest._retry = true;

    try {
      await runCoordinatedRefresh();
      return apiClient(originalRequest);
    } catch (refreshError) {
      setCsrfToken(null);
      if (authChannel) {
        authChannel.postMessage({ type: "auth_failed" });
      }
      if (onAuthFailureCallback) {
        onAuthFailureCallback();
      }
      return Promise.reject(refreshError);
    }
  }
);

export { API_BASE_URL };
export default apiClient;
