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
  const alertMeta = useTerminalStore((s) => s.alertMeta);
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
      badge: criticalCount > 0 ? criticalCount : alertMeta.activeV2 > 0 ? alertMeta.activeV2 : undefined,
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
        <svg width="18" height="18" viewBox="0 0 24 24" fill="none" aria-hidden="true">
          <circle cx="12" cy="12" r="8.8" stroke="#9aa3ae" strokeWidth="1.2" />
          <ellipse cx="12" cy="12" rx="8.8" ry="3.4" stroke="#6b7280" strokeWidth="1" transform="rotate(-24 12 12)" />
          <circle cx="12" cy="12" r="1.8" fill="#e4e7eb" />
          <rect x="17.5" y="7" width="2.8" height="2.8" fill="#c93b43" />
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
            <Icon size={17} strokeWidth={active ? 2 : 1.6} />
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
        <Search size={16} strokeWidth={1.65} />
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
          <Sparkles size={15} />
        </button>
      )}
    </nav>
  );
}
