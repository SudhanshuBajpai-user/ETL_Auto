import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useRef,
  useState,
} from "react";
import {
  notifyLoggedOut,
  setCsrfToken,
  setOnAuthFailure,
} from "../api/client";
import {
  fetchCurrentUser,
  fetchUploadQuota,
  loginAccount,
  logoutAccount,
  registerAccount,
} from "../api/datasets";

const AuthContext = createContext(null);

export function AuthProvider({ children }) {
  const [user, setUser] = useState(null);
  const [quota, setQuota] = useState(null);
  const [isAuthLoading, setIsAuthLoading] = useState(true);
  const initStartedRef = useRef(false);

  const restoreSession = useCallback(async () => {
    setIsAuthLoading(true);
    try {
      const data = await fetchCurrentUser();
      setCsrfToken(data?.csrf_token || null);
      setUser(data?.user || null);
      setQuota(data?.quota || null);
    } catch {
      setCsrfToken(null);
      setUser(null);
      setQuota(null);
    } finally {
      setIsAuthLoading(false);
    }
  }, []);

  useEffect(() => {
    setOnAuthFailure(() => {
      setUser(null);
      setQuota(null);
    });
    return () => setOnAuthFailure(null);
  }, []);

  useEffect(() => {
    if (initStartedRef.current) return;
    initStartedRef.current = true;
    restoreSession();
  }, [restoreSession]);

  const login = useCallback(async (email, password) => {
    const data = await loginAccount(email, password);
    setCsrfToken(data?.csrf_token || null);
    setUser(data?.user || null);
    setQuota(data?.quota || null);
    return data;
  }, []);

  const register = useCallback(async (email, password) => {
    const data = await registerAccount(email, password);
    setCsrfToken(data?.csrf_token || null);
    setUser(data?.user || null);
    setQuota(data?.quota || null);
    return data;
  }, []);

  const logout = useCallback(async () => {
    try {
      await logoutAccount();
    } finally {
      notifyLoggedOut();
      setUser(null);
      setQuota(null);
    }
  }, []);

  const refreshQuota = useCallback(async () => {
    try {
      const next = await fetchUploadQuota();
      setQuota(next || null);
      return next;
    } catch {
      return null;
    }
  }, []);

  return (
    <AuthContext.Provider
      value={{
        user,
        quota,
        setQuota,
        isAuthLoading,
        isAuthenticated: Boolean(user),
        login,
        register,
        logout,
        refreshQuota,
      }}
    >
      {children}
    </AuthContext.Provider>
  );
}

export function useAuth() {
  const ctx = useContext(AuthContext);
  if (!ctx) {
    throw new Error("useAuth must be used within an AuthProvider");
  }
  return ctx;
}
