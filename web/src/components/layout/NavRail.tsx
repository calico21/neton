import {
  Activity,
  Database,
  Globe2,
  Network,
  Search,
  Sparkles,
} from "lucide-react";
import { useTerminalStore } from "../../store/useTerminalStore";
import type { WorkspaceMode } from "../../types/api";

export function NavRail() {
  const workspace = useTerminalStore((s) => s.workspace);
  const setWorkspace = useTerminalStore((s) => s.setWorkspace);
  const setCommandPaletteOpen = useTerminalStore((s) => s.setCommandPaletteOpen);
  const alerts = useTerminalStore((s) => s.alerts);
  const sources = useTerminalStore((s) => s.sources);
  const selection = useTerminalStore((s) => s.selection);
  const focusedAlert = useTerminalStore((s) => s.focusedAlert);
  const clearFocus = useTerminalStore((s) => s.clearFocus);

  const criticalCount = alerts.filter(
    (a) => a.severity === "critical" && !a.suppressed_reason
  ).length;

  const navItems: {
    id: WorkspaceMode;
    label: string;
    shortcut: string;
    icon: typeof Globe2;
    badge?: number | string;
    badgeCritical?: boolean;
  }[] = [
    { id: "globe", label: "Spatial Globe Terminal", shortcut: "1", icon: Globe2 },
    { id: "graph", label: "Link Analysis Graph", shortcut: "2", icon: Network },
    {
      id: "signals",
      label: "Signals, Alerts & Macro",
      shortcut: "3",
      icon: Activity,
      badge: criticalCount > 0 ? criticalCount : alerts.length > 0 ? alerts.length : undefined,
      badgeCritical: criticalCount > 0,
    },
    {
      id: "sources",
      label: "Canonical Source Registry",
      shortcut: "4",
      icon: Database,
      badge: sources.length > 0 ? sources.length : undefined,
    },
  ];

  return (
    <nav className="nav-rail" aria-label="Primary workspaces">
      <div className="brand-mark" title="NETON — Bitemporal Intelligence Terminal">
        <svg width="22" height="22" viewBox="0 0 24 24" fill="none" aria-hidden="true">
          <circle cx="12" cy="12" r="9.2" stroke="#38bdf8" strokeWidth="1.4" strokeOpacity="0.65" />
          <ellipse cx="12" cy="12" rx="9.2" ry="4" stroke="#7dd3fc" strokeWidth="1.1" transform="rotate(-24 12 12)" />
          <circle cx="12" cy="12" r="2.2" fill="#e0f2fe" />
          <circle cx="18.8" cy="8.2" r="1.5" fill="#f43f5e" />
        </svg>
      </div>

      {navItems.map((item) => {
        const Icon = item.icon;
        const active = workspace === item.id;
        return (
          <button
            key={item.id}
            type="button"
            className={`rail-btn ${active ? "active" : ""}`}
            onClick={() => setWorkspace(item.id)}
            title={`${item.label} (${item.shortcut})`}
            aria-label={item.label}
            aria-current={active ? "page" : undefined}
          >
            <Icon size={19} strokeWidth={active ? 2.1 : 1.75} />
            {item.badge !== undefined && (
              <span className={`rail-badge ${item.badgeCritical ? "critical" : ""}`}>
                {item.badge}
              </span>
            )}
          </button>
        );
      })}

      <div className="rail-divider" />

      <button
        type="button"
        className="rail-btn"
        onClick={() => setCommandPaletteOpen(true)}
        title="Search Entities, OFAC SDN & Commands (⌘K)"
        aria-label="Open search palette"
      >
        <Search size={18} strokeWidth={1.8} />
      </button>

      <div className="rail-spacer" />

      {(selection || focusedAlert) && (
        <button
          type="button"
          className="rail-btn active"
          onClick={clearFocus}
          title="Focus Mode Active — Click to Clear (Esc)"
          aria-label="Clear focus mode"
        >
          <Sparkles size={17} />
        </button>
      )}
    </nav>
  );
}
