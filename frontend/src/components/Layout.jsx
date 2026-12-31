import { useState } from "react";
import { Outlet, useLocation } from "react-router-dom";
import Header from "./Header";
import Sidebar from "./Sidebar";

const PAGE_TITLES = {
  "/": "Dashboard",
  "/upload": "Upload Dataset",
  "/uploads": "My Uploads",
  "/analysis": "Analysis",
  "/cleaning": "Cleaning",
  "/exports": "Exports",
};

export default function Layout() {
  const [sidebarOpen, setSidebarOpen] = useState(false);
  const location = useLocation();
  const title = PAGE_TITLES[location.pathname] || "DataQuality";

  return (
    <div className="app-shell">
      <Sidebar isOpen={sidebarOpen} onClose={() => setSidebarOpen(false)} />

      <div className="app-main">
        <Header
          title={title}
          onMenuClick={() => setSidebarOpen((open) => !open)}
        />
        <main className="app-content">
          <Outlet />
        </main>
      </div>
    </div>
  );
}
