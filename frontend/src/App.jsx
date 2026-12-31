import { Navigate, Route, Routes } from "react-router-dom";
import Layout from "./components/Layout";
import { useAuth } from "./context/AuthContext";
import Analysis from "./pages/Analysis";
import Cleaning from "./pages/Cleaning";
import Dashboard from "./pages/Dashboard";
import Exports from "./pages/Exports";
import Login from "./pages/Login";
import MyUploads from "./pages/MyUploads";
import Register from "./pages/Register";
import UploadDataset from "./pages/UploadDataset";

function ProtectedRoutes() {
  const { isAuthenticated, isAuthLoading } = useAuth();

  if (isAuthLoading) {
    return (
      <div style={{ padding: "48px 16px", textAlign: "center" }}>
        <p className="card-text">Checking session...</p>
      </div>
    );
  }

  if (!isAuthenticated) {
    return <Navigate to="/login" replace />;
  }

  return <Layout />;
}

export default function App() {
  const { isAuthenticated, isAuthLoading } = useAuth();

  return (
    <Routes>
      <Route
        path="/login"
        element={
          !isAuthLoading && isAuthenticated ? (
            <Navigate to="/" replace />
          ) : (
            <Login />
          )
        }
      />
      <Route
        path="/register"
        element={
          !isAuthLoading && isAuthenticated ? (
            <Navigate to="/" replace />
          ) : (
            <Register />
          )
        }
      />
      <Route element={<ProtectedRoutes />}>
        <Route path="/" element={<Dashboard />} />
        <Route path="/upload" element={<UploadDataset />} />
        <Route path="/uploads" element={<MyUploads />} />
        <Route path="/analysis" element={<Analysis />} />
        <Route path="/cleaning" element={<Cleaning />} />
        <Route path="/exports" element={<Exports />} />
      </Route>
      <Route path="*" element={<Navigate to="/" replace />} />
    </Routes>
  );
}
