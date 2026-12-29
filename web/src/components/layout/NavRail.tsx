import {
  Activity,
  Database,
  Globe2,
  Network,
  Radar,
  Search,
} from "lucide-react";
import { useTerminalStore } from "../../store/useTerminalStore";
import type { WorkspaceMode } from "../../types/api";

export function NavRail() {
  const workspace = useTerminalStore((s) => s.workspace);
  const setWorkspace = useTerminalStore((s) => s.setWorkspace);
  const setCommandPaletteOpen = useTerminalStore((s) => s.setCommandPaletteOpen);
  const alerts = useTerminalStore((s) => s.alerts);
  const alertMeta = useTerminalStore((s) => s.alertMeta);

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
    { id: "globe", label: "Spatial Globe", shortcut: "1", icon: Globe2 },
    { id: "graph", label: "Link Graph", shortcut: "2", icon: Network },
    {
      id: "signals",
      label: "Signals & Alerts",
      shortcut: "3",
      icon: Activity,
      badge: criticalCount > 0 ? criticalCount : alertMeta.activeV2 > 0 ? alertMeta.activeV2 : undefined,
      badgeCritical: criticalCount > 0,
    },
    {
      id: "sources",
      label: "Source Registry",
      shortcut: "4",
      icon: Database,
    },
    {
      id: "omniscience",
      label: "Omniscience v4",
      shortcut: "5",
      icon: Radar,
    },
  ];

  return (
    <nav className="nav-rail" aria-label="Primary workspaces">
      <div className="brand-mark" title="NETON">
        <svg width="16" height="16" viewBox="0 0 24 24" fill="none" aria-hidden="true">
          <circle cx="12" cy="12" r="8.5" stroke="#7C8798" strokeWidth="1.25" />
          <ellipse cx="12" cy="12" rx="8.5" ry="3.2" stroke="#E6EAF0" strokeWidth="1.1" transform="rotate(-24 12 12)" />
          <circle cx="12" cy="12" r="1.4" fill="#E6EAF0" />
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
            <Icon size={15} strokeWidth={active ? 1.6 : 1.3} />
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
        title="Search (⌘K)"
        aria-label="Open search palette"
      >
        <Search size={14} strokeWidth={1.35} />
      </button>
    </nav>
  );
}
