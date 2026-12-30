"use client";

import dynamic from "next/dynamic";
import React, { useCallback, useEffect, useMemo, useState } from "react";
import {
  Activity,
  Clock,
  Globe2,
  Layers,
  Network,
  Radio,
  Satellite,
  ShieldAlert,
  TrendingUp,
} from "lucide-react";
import {
  formatRelativeAge,
  formatUtcShort,
  loadNetonBundle,
  loadRoiDetections,
} from "@/lib/data_client";
import type {
  ChipArtifact,
  NetonBundle,
  OverpassEvent,
  RoiDetectionsPayload,
  SurpriseEvent,
} from "@/lib/types";
import { simulateClientWhatIf, type WhatIfResult } from "@/lib/whatif_math";
import { RoiDrawer } from "@/components/inspector/RoiDrawer";
import { SatellitePanel } from "@/components/inspector/SatellitePanel";
import { CausalGraphPanel } from "@/components/graph/CausalGraphPanel";
import { TimeTravelBar } from "@/components/timetravel/TimeTravelBar";
import { SensorHealthPanel } from "@/components/health/SensorHealthPanel";
import { MarketShadowTab } from "@/components/market/MarketShadowTab";

const OrbitalGlobe = dynamic(
  () => import("@/components/globe/OrbitalGlobe").then((m) => m.OrbitalGlobe),
  {
    ssr: false,
    loading: () => (
      <div className="flex h-full w-full items-center justify-center bg-obsidian text-xs font-mono text-textMuted">
        INITIALIZING 3D WGS-84 ORBITAL ENGINE...
      </div>
    ),
  },
);

type ActiveTab = "globe" | "graph" | "health" | "market";

const DEFAULT_LAYERS: Record<string, boolean> = {
  h3: true,
  arcs: true,
  portwatch: true,
  ais: true,
  adsb: true,
  asam: true,
  firms: true,
};

const LAYER_META: Array<{ key: string; label: string; color: string }> = [
  { key: "h3", label: "H3 ROI Polygons", color: "bg-signalCyan" },
  { key: "arcs", label: "Leontief Supply Arcs", color: "bg-sky-400" },
  { key: "portwatch", label: "PortWatch Chokepoints", color: "bg-emerald-400" },
  { key: "ais", label: "Digitraffic AIS (Baltic)", color: "bg-teal-300" },
  { key: "adsb", label: "ADS-B Aircraft", color: "bg-amber-300" },
  { key: "asam", label: "NGA ASAM Alerts", color: "bg-rose-400" },
  { key: "firms", label: "FIRMS Thermal (VIIRS)", color: "bg-orange-400" },
];

export function TerminalShell() {
  const [bundle, setBundle] = useState<NetonBundle | null>(null);
  const [loading, setLoading] = useState(true);
  const [activeTab, setActiveTab] = useState<ActiveTab>("globe");
  const [enabledLayers, setEnabledLayers] = useState<Record<string, boolean>>(DEFAULT_LAYERS);
  const [roiColorMode, setRoiColorMode] = useState<"surprise" | "countdown">("surprise");
  const [selectedRoiId, setSelectedRoiId] = useState<string | null>(null);
  const [selectedNoradId, setSelectedNoradId] = useState<number | null>(null);
  const [detections, setDetections] = useState<RoiDetectionsPayload | null>(null);
  const [whatIfResult, setWhatIfResult] = useState<WhatIfResult | null>(null);
  const [focusTarget, setFocusTarget] = useState<{
    lat: number;
    lon: number;
    altMeters?: number;
    nonce: number;
  } | null>(null);

  // Dual-time state
  const [liveMode, setLiveMode] = useState(true);
  const [tVCutoff, setTVCutoff] = useState<string>("");
  const [tKCutoff, setTKCutoff] = useState<string>("");

  // Refresh bundle on mount
  useEffect(() => {
    let active = true;
    (async () => {
      const data = await loadNetonBundle();
      if (!active) return;
      setBundle(data);
      const maxTv =
        data.surprise?.events
          .map((e) => e.acquired_at_utc)
          .sort()
          .at(-1) ||
        data.manifest?.generated_at_utc ||
        new Date().toISOString();
      const maxTk = data.manifest?.generated_at_utc || new Date().toISOString();
      setTVCutoff(maxTv);
      setTKCutoff(maxTk);
      setLoading(false);

      // Background live proxy refresh for TLEs & layers (best-effort, zero crash)
      try {
        const [tlesRes, layersRes] = await Promise.allSettled([
          fetch("/api/live/tles"),
          fetch("/api/live/layers"),
        ]);
        if (!active) return;
        if (tlesRes.status === "fulfilled" && tlesRes.value.ok) {
          const liveTles = await tlesRes.value.json();
          if (Array.isArray(liveTles?.satellites) && liveTles.satellites.length > 0) {
            setBundle((prev) => (prev ? { ...prev, tles: liveTles } : prev));
          }
        }
        if (layersRes.status === "fulfilled" && layersRes.value.ok) {
          const liveLayers = await layersRes.value.json();
          if (liveLayers?.layers) {
            setBundle((prev) => (prev ? { ...prev, layers: liveLayers } : prev));
          }
        }
      } catch {
        // Keep bundle snapshot silently
      }
    })();
    return () => {
      active = false;
    };
  }, []);

  // Load ROI detections when ROI selected
  useEffect(() => {
    if (!selectedRoiId) {
      setDetections(null);
      return;
    }
    let active = true;
    loadRoiDetections(selectedRoiId).then((det) => {
      if (active) setDetections(det);
    });
    return () => {
      active = false;
    };
  }, [selectedRoiId]);

  const rois = useMemo(() => bundle?.rois?.rois ?? [], [bundle]);
  const tles = useMemo(() => bundle?.tles?.satellites ?? [], [bundle]);
  const events = useMemo(() => bundle?.surprise?.events ?? [], [bundle]);

  const tVMax = useMemo(
    () =>
      events
        .map((e) => e.acquired_at_utc)
        .sort()
        .at(-1) ||
      bundle?.manifest?.generated_at_utc ||
      "",
    [events, bundle],
  );
  const tKMax = useMemo(
    () => bundle?.manifest?.generated_at_utc || "",
    [bundle],
  );

  // Bitemporal resolution: select latest version with observed_published_at_utc <= tKCutoff
  // BEFORE dropping retractions and BEFORE filtering acquired_at_utc <= tVCutoff.
  const filteredSurpriseByRoi = useMemo(() => {
    const out: Record<string, SurpriseEvent> = {};
    if (!events.length) return out;
    const tkMs = liveMode ? Number.POSITIVE_INFINITY : new Date(tKCutoff).getTime();
    const tvMs = liveMode ? Number.POSITIVE_INFINITY : new Date(tVCutoff).getTime();

    const byEvent = new Map<string, SurpriseEvent>();
    for (const ev of events) {
      const pubMs = new Date(ev.observed_published_at_utc).getTime();
      if (pubMs <= tkMs) {
        const existing = byEvent.get(ev.event_id);
        if (!existing || new Date(ev.observed_published_at_utc).getTime() >= new Date(existing.observed_published_at_utc).getTime()) {
          byEvent.set(ev.event_id, ev);
        }
      }
    }
    const candidates = Array.from(byEvent.values())
      .filter((ev) => !ev.is_retracted)
      .filter((ev) => new Date(ev.acquired_at_utc).getTime() <= tvMs)
      .sort(
        (a, b) =>
          new Date(a.acquired_at_utc).getTime() - new Date(b.acquired_at_utc).getTime(),
      );
    for (const ev of candidates) {
      out[ev.roi_id] = ev;
    }
    return out;
  }, [events, liveMode, tKCutoff, tVCutoff]);

  const effectiveSurprise = useMemo(() => {
    if (!bundle?.surprise) return null;
    return {
      ...bundle.surprise,
      latest_by_roi: filteredSurpriseByRoi,
    };
  }, [bundle, filteredSurpriseByRoi]);

  const selectedRoi = useMemo(
    () => rois.find((r) => r.roi_id === selectedRoiId) ?? null,
    [rois, selectedRoiId],
  );
  const selectedSat = useMemo(
    () => tles.find((s) => s.norad_id === selectedNoradId) ?? null,
    [tles, selectedNoradId],
  );

  const selectedSatPasses: OverpassEvent[] = useMemo(() => {
    if (!selectedSat || !bundle?.passes) return [];
    return bundle.passes.passes
      .filter((p) => p.norad_id === selectedSat.norad_id)
      .slice(0, 12);
  }, [selectedSat, bundle]);

  const selectedSatChips: ChipArtifact[] = useMemo(() => {
    if (!selectedSat || !bundle?.chips) return [];
    const nameKey = selectedSat.name.toLowerCase();
    return Object.values(bundle.chips.chips_by_id)
      .filter((c) => {
        const p = c.platform.toLowerCase();
        return nameKey.includes(p) || p.includes(nameKey.split(" ")[0]);
      })
      .slice(0, 8);
  }, [selectedSat, bundle]);

  const handleSelectRoi = useCallback(
    (roiId: string) => {
      setSelectedRoiId(roiId);
      setSelectedNoradId(null);
      setActiveTab("globe");
      const r = rois.find((x) => x.roi_id === roiId);
      if (r) {
        setFocusTarget({ lat: r.lat, lon: r.lon, altMeters: 420_000, nonce: Date.now() });
      }
    },
    [rois],
  );

  const handleSelectSatellite = useCallback((noradId: number) => {
    setSelectedNoradId(noradId);
    setSelectedRoiId(null);
    setActiveTab("globe");
  }, []);

  const handleRunWhatIf = useCallback(
    (nodeId: string, magnitude: number) => {
      if (!bundle?.graph) return;
      const res = simulateClientWhatIf(bundle.graph, nodeId, magnitude);
      setWhatIfResult(res);
    },
    [bundle],
  );

  const handleInjectShockFromRoi = useCallback(
    (nodeId: string) => {
      if (!bundle?.graph) return;
      const res = simulateClientWhatIf(bundle.graph, nodeId, -0.5);
      setWhatIfResult(res);
      setActiveTab("graph");
    },
    [bundle],
  );

  const toggleLayer = (key: string) => {
    setEnabledLayers((prev) => ({ ...prev, [key]: !prev[key] }));
  };

  const chipCount = bundle?.chips?.total_chips ?? 0;
  const occludedCount = bundle?.chips?.optical_occluded_count ?? 0;

  return (
    <div className="flex h-screen w-screen flex-col overflow-hidden bg-obsidian text-slate-100">
      {/* Top Mission-Control Header */}
      <header className="flex h-11 shrink-0 items-center justify-between border-b border-hairline bg-panel px-3">
        <div className="flex items-center gap-3">
          <div className="flex items-center gap-2">
            <span className="inline-flex h-2 w-2 rounded-full bg-signalCyan shadow-[0_0_8px_#38BDF8]" />
            <span className="font-mono text-xs font-bold tracking-[0.18em] text-slate-100">
              NETON <span className="text-signalCyan">v7</span>
            </span>
            <span className="hidden rounded border border-hairline bg-obsidian px-1.5 py-0.5 font-mono text-[10px] text-textMuted sm:inline">
              ORBITAL WORLD MODEL
            </span>
          </div>

          <nav className="ml-2 flex items-center gap-1">
            {(
              [
                { id: "globe", label: "Orbital Globe", icon: Globe2 },
                { id: "graph", label: "Causal Graph", icon: Network },
                { id: "health", label: "Sensor Health", icon: Activity },
                { id: "market", label: "Market Shadow", icon: TrendingUp },
              ] as const
            ).map((tab) => {
              const Icon = tab.icon;
              const isMarket = tab.id === "market";
              const active = activeTab === tab.id;
              return (
                <button
                  key={tab.id}
                  type="button"
                  onClick={() => setActiveTab(tab.id)}
                  className={`flex items-center gap-1.5 rounded px-2.5 py-1 font-mono text-[11px] transition-colors ${
                    isMarket ? "ml-2 border border-hairline/80" : ""
                  } ${
                    active
                      ? isMarket
                        ? "bg-amber-500/15 text-amber-300 border border-amber-500/40"
                        : "bg-signalCyan/15 text-signalCyan border border-signalCyan/40"
                      : "text-textMuted hover:bg-panelAlt hover:text-slate-200 border border-transparent"
                  }`}
                >
                  <Icon className="h-3.5 w-3.5" />
                  <span>{tab.label}</span>
                  {isMarket && (
                    <span className="rounded bg-obsidian px-1 text-[9px] text-amber-400/90">
                      RO
                    </span>
                  )}
                </button>
              );
            })}
          </nav>
        </div>

        <div className="hidden items-center gap-3 font-mono text-[10px] text-textMuted lg:flex">
          <span className="flex items-center gap-1">
            <Satellite className="h-3 w-3 text-signalCyan" />
            {tles.length} SATS
          </span>
          <span>{rois.length} ROIs</span>
          <span>{chipCount} CHIPS</span>
          {occludedCount > 0 && (
            <span className="flex items-center gap-1 text-signalAmber">
              <ShieldAlert className="h-3 w-3" />
              {occludedCount} CLOUD FB
            </span>
          )}
          <span className="flex items-center gap-1 border-l border-hairline pl-3">
            <Clock className="h-3 w-3" />
            {bundle?.manifest
              ? `BUNDLE ${formatRelativeAge(bundle.manifest.generated_at_utc)} AGO`
              : "LOADING"}
          </span>
        </div>
      </header>

      {/* Main Workspace */}
      <div className="relative flex flex-1 overflow-hidden">
        {loading && (
          <div className="flex h-full w-full items-center justify-center font-mono text-xs text-textMuted">
            Loading Neton v7 orbital bundle…
          </div>
        )}

        {!loading && activeTab === "globe" && (
          <>
            {/* Compact Left Intelligence Rail */}
            <aside className="z-10 flex w-60 shrink-0 flex-col border-r border-hairline bg-panel/95 backdrop-blur-sm">
              <div className="border-b border-hairline px-3 py-2">
                <div className="mb-1.5 flex items-center justify-between">
                  <span className="flex items-center gap-1.5 font-mono text-[10px] font-semibold tracking-wider text-textMuted">
                    <Layers className="h-3 w-3" /> LIVE LAYERS
                  </span>
                  <button
                    type="button"
                    onClick={() =>
                      setRoiColorMode((m) => (m === "surprise" ? "countdown" : "surprise"))
                    }
                    className="rounded border border-hairline bg-obsidian px-1.5 py-0.5 font-mono text-[9px] text-signalCyan hover:border-signalCyan/50"
                  >
                    COLOR: {roiColorMode.toUpperCase()}
                  </button>
                </div>
                <div className="space-y-1">
                  {LAYER_META.map((layer) => {
                    const snap = bundle?.layers?.layers?.[layer.key];
                    const on = !!enabledLayers[layer.key];
                    return (
                      <button
                        key={layer.key}
                        type="button"
                        onClick={() => toggleLayer(layer.key)}
                        className={`flex w-full items-center justify-between rounded px-2 py-1 text-left font-mono text-[10px] transition ${
                          on
                            ? "bg-panelAlt text-slate-100 border border-hairline"
                            : "text-textMuted/60 hover:bg-panelAlt/50 border border-transparent"
                        }`}
                      >
                        <span className="flex items-center gap-1.5 truncate">
                          <span
                            className={`h-1.5 w-1.5 rounded-full ${
                              on ? layer.color : "bg-slate-600"
                            }`}
                          />
                          {layer.label}
                        </span>
                        {snap ? (
                          <span
                            className={`ml-1 shrink-0 text-[9px] ${
                              snap.status === "OK"
                                ? "text-signalEmerald"
                                : snap.status === "AUTH_REQUIRED"
                                  ? "text-signalAmber"
                                  : "text-signalCrimson"
                            }`}
                          >
                            {snap.status === "OK" ? snap.item_count : snap.status.slice(0, 4)}
                          </span>
                        ) : null}
                      </button>
                    );
                  })}
                </div>
              </div>

              {/* Ranked ROIs by Surprise |ν| */}
              <div className="flex flex-1 flex-col overflow-hidden">
                <div className="flex items-center justify-between border-b border-hairline px-3 py-1.5 font-mono text-[10px] text-textMuted">
                  <span className="flex items-center gap-1">
                    <Radio className="h-3 w-3 text-signalAmber" /> ROI WATCHLIST
                  </span>
                  <span>{rois.length}</span>
                </div>
                <div className="flex-1 overflow-y-auto px-1.5 py-1">
                  {[...rois]
                    .sort((a, b) => {
                      const sa = filteredSurpriseByRoi[a.roi_id]?.max_abs_surprise ?? -1;
                      const sb = filteredSurpriseByRoi[b.roi_id]?.max_abs_surprise ?? -1;
                      if (sb !== sa) return sb - sa;
                      return a.name.localeCompare(b.name);
                    })
                    .map((roi) => {
                      const ev = filteredSurpriseByRoi[roi.roi_id];
                      const hasChip = Boolean(bundle?.chips?.pairs_by_roi?.[roi.roi_id]?.length);
                      const isSel = selectedRoiId === roi.roi_id;
                      const nu = ev?.max_abs_surprise ?? null;
                      return (
                        <button
                          key={roi.roi_id}
                          type="button"
                          onClick={() => handleSelectRoi(roi.roi_id)}
                          className={`mb-0.5 flex w-full items-center justify-between rounded px-2 py-1.5 text-left transition ${
                            isSel
                              ? "bg-signalCyan/15 border border-signalCyan/40"
                              : "hover:bg-panelAlt border border-transparent"
                          }`}
                        >
                          <div className="min-w-0 pr-1.5">
                            <div className="truncate text-[11px] font-medium text-slate-100">
                              {roi.name}
                            </div>
                            <div className="flex items-center gap-1.5 font-mono text-[9px] text-textMuted">
                              <span className="uppercase">{roi.category.slice(0, 5)}</span>
                              {hasChip && <span className="text-signalEmerald">CHIP</span>}
                            </div>
                          </div>
                          <span
                            className={`shrink-0 rounded px-1.5 py-0.5 font-mono text-[9px] ${
                              nu !== null && nu >= 2
                                ? "bg-signalCrimson/20 text-signalCrimson"
                                : nu !== null && nu >= 1
                                  ? "bg-signalAmber/20 text-signalAmber"
                                  : nu !== null
                                    ? "bg-signalCyan/15 text-signalCyan"
                                    : "bg-obsidian text-textMuted"
                            }`}
                          >
                            {nu !== null ? `ν${nu.toFixed(1)}` : "—"}
                          </span>
                        </button>
                      );
                    })}
                </div>
              </div>

              {whatIfResult && (
                <div className="border-t border-signalCrimson/40 bg-signalCrimson/10 px-3 py-2 font-mono text-[10px]">
                  <div className="flex items-center justify-between text-signalCrimson">
                    <span>WHAT-IF ACTIVE</span>
                    <button
                      type="button"
                      onClick={() => setWhatIfResult(null)}
                      className="underline hover:text-white"
                    >
                      CLEAR
                    </button>
                  </div>
                  <div className="mt-0.5 truncate text-slate-200">
                    {whatIfResult.shockNodeId} ({Math.round(whatIfResult.shockMagnitude * 100)}%)
                  </div>
                </div>
              )}
            </aside>

            {/* Full-Bleed 3D Orbital Globe */}
            <main className="relative flex-1 overflow-hidden">
              <OrbitalGlobe
                rois={rois}
                tles={tles}
                passes={bundle?.passes ?? null}
                surprise={effectiveSurprise}
                graph={bundle?.graph ?? null}
                layers={bundle?.layers ?? null}
                enabledLayers={enabledLayers}
                roiColorMode={roiColorMode}
                selectedRoiId={selectedRoiId}
                selectedNoradId={selectedNoradId}
                whatIfResult={whatIfResult}
                simTimeIso={liveMode ? null : tVCutoff}
                focusTarget={focusTarget}
                onSelectRoi={handleSelectRoi}
                onSelectSatellite={handleSelectSatellite}
              />

              {/* Right Contextual Drawer */}
              {selectedRoi && (
                <div className="absolute right-0 top-0 z-20 h-full w-full max-w-[490px] border-l border-hairline bg-panel/95 shadow-2xl backdrop-blur-md">
                  <RoiDrawer
                    roi={selectedRoi}
                    chipPairs={bundle?.chips?.pairs_by_roi?.[selectedRoi.roi_id] ?? []}
                    detections={detections}
                    surpriseEvent={filteredSurpriseByRoi[selectedRoi.roi_id] ?? null}
                    nextPass={bundle?.passes?.next_pass_by_roi?.[selectedRoi.roi_id] ?? null}
                    onSelectSatellite={handleSelectSatellite}
                    onInjectShock={handleInjectShockFromRoi}
                    onClose={() => setSelectedRoiId(null)}
                  />
                </div>
              )}

              {selectedSat && (
                <div className="absolute right-0 top-0 z-20 h-full w-full max-w-[390px] border-l border-hairline bg-panel/95 shadow-2xl backdrop-blur-md">
                  <SatellitePanel
                    satellite={selectedSat}
                    passes={selectedSatPasses}
                    chips={selectedSatChips}
                    onSelectRoi={handleSelectRoi}
                    onClose={() => setSelectedNoradId(null)}
                  />
                </div>
              )}
            </main>
          </>
        )}

        {!loading && activeTab === "graph" && bundle?.graph && (
          <div className="h-full w-full overflow-hidden">
            <CausalGraphPanel
              graph={bundle.graph}
              passes={bundle.passes}
              rois={rois}
              whatIfResult={whatIfResult}
              onRunWhatIf={handleRunWhatIf}
              onClearWhatIf={() => setWhatIfResult(null)}
              onSelectRoi={handleSelectRoi}
            />
          </div>
        )}

        {!loading && activeTab === "graph" && !bundle?.graph && (
          <div className="flex h-full w-full items-center justify-center font-mono text-xs text-textMuted">
            Causal graph payload not available in active bundle ({formatUtcShort(bundle?.manifest?.generated_at_utc)}).
          </div>
        )}

        {!loading && activeTab === "health" && (
          <div className="h-full w-full overflow-y-auto">
            <SensorHealthPanel
              health={bundle?.health ?? null}
              surprise={bundle?.surprise ?? null}
              manifest={bundle?.manifest ?? null}
            />
          </div>
        )}

        {!loading && activeTab === "market" && (
          <div className="h-full w-full overflow-y-auto">
            <MarketShadowTab market={bundle?.market ?? null} />
          </div>
        )}
      </div>

      {/* Bottom Bitemporal Time-Travel Bar */}
      <TimeTravelBar
        events={events}
        tVMax={tVMax}
        tKMax={tKMax}
        tVCutoff={tVCutoff || tVMax}
        tKCutoff={tKCutoff || tKMax}
        liveMode={liveMode}
        onChangeTV={(iso) => {
          setLiveMode(false);
          setTVCutoff(iso);
        }}
        onChangeTK={(iso) => {
          setLiveMode(false);
          setTKCutoff(iso);
        }}
        onToggleLive={() => {
          setLiveMode((prev) => {
            const next = !prev;
            if (next) {
              setTVCutoff(tVMax);
              setTKCutoff(tKMax);
            }
            return next;
          });
        }}
      />
    </div>
  );
}
