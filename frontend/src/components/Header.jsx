export default function Header({ title, onMenuClick }) {
  return (
    <header className="app-header">
      <div className="header-left">
        <button
          type="button"
          className="menu-button"
          onClick={onMenuClick}
          aria-label="Toggle navigation menu"
        >
          Menu
        </button>
        <h1 className="header-title">{title}</h1>
      </div>
    </header>
  );
}
