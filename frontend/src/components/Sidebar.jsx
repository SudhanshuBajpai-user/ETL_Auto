import { NavLink } from "react-router-dom";

const NAV_ITEMS = [
  { to: "/", label: "Dashboard", end: true },
  { to: "/upload", label: "Upload Dataset" },
  { to: "/uploads", label: "My Uploads" },
  { to: "/analysis", label: "Analysis" },
  { to: "/cleaning", label: "Cleaning" },
  { to: "/exports", label: "Exports" },
];

export default function Sidebar({ isOpen, onClose }) {
  return (
    <>
      {isOpen && (
        <div
          className="sidebar-backdrop"
          onClick={onClose}
          aria-hidden="true"
        />
      )}
      <aside className={`sidebar${isOpen ? " open" : ""}`} aria-label="Primary">
        <div className="sidebar-brand">
          <span className="sidebar-logo" aria-hidden="true">
            DQ
          </span>
          <span className="sidebar-title">DataQuality</span>
        </div>

        <nav className="sidebar-nav">
          <div className="nav-section-label">Workspace</div>
          {NAV_ITEMS.map((item) => (
            <NavLink
              key={item.to}
              to={item.to}
              end={item.end}
              className={({ isActive }) =>
                `nav-link${isActive ? " active" : ""}`
              }
              onClick={onClose}
            >
              <span className="nav-dot" aria-hidden="true" />
              <span>{item.label}</span>
            </NavLink>
          ))}
        </nav>

        <div className="sidebar-footer">MVP Workspace · v0.1.0</div>
      </aside>
    </>
  );
}
