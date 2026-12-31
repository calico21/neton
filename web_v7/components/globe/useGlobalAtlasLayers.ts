"use client";

import { useEffect, useMemo, useRef } from "react";
import type * as CesiumTypes from "cesium";
import { ATLAS_CATEGORY_META, ATLAS_CHANNEL_META } from "@/lib/corridors";
import { computeTerminatorGeometry } from "@/lib/solar_math";
import type {
  AtlasCategory,
  AtlasChannel,
  AtlasRoi,
  GlobalAtlasPayload,
  GlobeProjectionMode,
  HazardRoiAlert,
  HazardsPayload,
  SubseaCablesPayload,
} from "@/lib/types";
import type { AtlasShockResult } from "@/lib/whatif_math";
import { buildGreatCircleArc, buildWaypointArc } from "./orbital_math";

export interface UseGlobalAtlasLayersParams {
  Cesium: typeof CesiumTypes | null;
  viewer: CesiumTypes.Viewer | null;
  viewerReadyTick: number;
  atlas: GlobalAtlasPayload | null;
  activeCategories: AtlasCategory[] | "all";
  activeChannel: AtlasChannel | "all";
  arcMode: "global" | "focused";
  animateFlow: boolean;
  showAtlas: boolean;
  showArcs: boolean;
  showSubsea: boolean;
  showTerminator: boolean;
  showHazards: boolean;
  subsea: SubseaCablesPayload | null;
  hazards: HazardsPayload | null;
  hazardAlerts: HazardRoiAlert[];
  atlasShock: AtlasShockResult | null;
  selectedRoiId: string | null;
  hoveredRoiId: string | null;
  simTimeMs: number;
  projectionMode: GlobeProjectionMode;
}

/**
 * Modular high-performance Cesium layer engine for:
 *  - 320+ Global Atlas ROIs (PointPrimitiveCollection + LabelCollection LOD)
 *  - 290+ Typed Physically-Routed Arcs (oceanic waypoints + geodesic air curves + 1/2-hop focus)
 *  - 735 TeleGeography Submarine Fiber Optic Cables
 *  - Live USGS Earthquakes (M>=4.0) + NASA EONET natural events with concentric rings
 *  - Real Astronomical Solar Terminator synced to T_v
 *  - Active What-If Shock wave propagation rings & stressed arcs
 *  - 3D / 2.5D Columbus / 2D Flat projection morphing
 */
export function useGlobalAtlasLayers(params: UseGlobalAtlasLayersParams) {
  const {
    Cesium,
    viewer,
    viewerReadyTick,
    atlas,
    activeCategories,
    activeChannel,
    arcMode,
    animateFlow,
    showAtlas,
    showArcs,
    showSubsea,
    showTerminator,
    showHazards,
    subsea,
    hazards,
    hazardAlerts,
    atlasShock,
    selectedRoiId,
    hoveredRoiId,
    simTimeMs,
    projectionMode,
  } = params;

  const pointsRef = useRef<CesiumTypes.PointPrimitiveCollection | null>(null);
  const labelsRef = useRef<CesiumTypes.LabelCollection | null>(null);
  const atlasArcDsRef = useRef<CesiumTypes.CustomDataSource | null>(null);
  const atlasBboxDsRef = useRef<CesiumTypes.CustomDataSource | null>(null);
  const shockDsRef = useRef<CesiumTypes.CustomDataSource | null>(null);
  const subseaDsRef = useRef<CesiumTypes.CustomDataSource | null>(null);
  const hazardDsRef = useRef<CesiumTypes.CustomDataSource | null>(null);
  const termDsRef = useRef<CesiumTypes.CustomDataSource | null>(null);

  const visibleRoiSet = useMemo(() => {
    if (!atlas) return new Set<string>();
    const set = new Set<string>();
    for (const r of atlas.rois) {
      if (activeCategories === "all" || activeCategories.includes(r.category)) {
        set.add(r.roi_id);
      }
    }
    return set;
  }, [atlas, activeCategories]);

  const roiById = useMemo(() => {
    const m = new Map<string, AtlasRoi>();
    if (!atlas) return m;
    for (const r of atlas.rois) m.set(r.roi_id, r);
    return m;
  }, [atlas]);

  const alertedRoiSet = useMemo(() => {
    const s = new Set<string>();
    for (const a of hazardAlerts) s.add(a.roi.roi_id);
    return s;
  }, [hazardAlerts]);

  // 1-hop & 2-hop upstream/downstream sets around focused ROI
  const focusGraph = useMemo(() => {
    const focusId = hoveredRoiId ?? selectedRoiId;
    const up1 = new Set<string>();
    const up2 = new Set<string>();
    const dn1 = new Set<string>();
    const dn2 = new Set<string>();
    const upEdges = new Set<string>();
    const dnEdges = new Set<string>();
    if (!focusId || !atlas) {
      return { focusId: null, up1, up2, dn1, dn2, upEdges, dnEdges };
    }

    // 1-hop
    for (const e of atlas.edges) {
      if (e.dst === focusId) {
        up1.add(e.src);
        upEdges.add(e.edge_id);
      }
      if (e.src === focusId) {
        dn1.add(e.dst);
        dnEdges.add(e.edge_id);
      }
    }
    // 2-hop
    for (const e of atlas.edges) {
      if (up1.has(e.dst) && e.src !== focusId && !up1.has(e.src)) {
        up2.add(e.src);
        upEdges.add(e.edge_id);
      }
      if (dn1.has(e.src) && e.dst !== focusId && !dn1.has(e.dst)) {
        dn2.add(e.dst);
        dnEdges.add(e.edge_id);
      }
    }

    return { focusId, up1, up2, dn1, dn2, upEdges, dnEdges };
  }, [atlas, hoveredRoiId, selectedRoiId]);

  // 1. Initialize dedicated GPU collections & data sources once when viewer is ready
  useEffect(() => {
    if (!Cesium || !viewer || viewer.isDestroyed()) return;

    const points = new Cesium.PointPrimitiveCollection();
    const labels = new Cesium.LabelCollection({ scene: viewer.scene });
    const atlasArcDs = new Cesium.CustomDataSource("neton-atlas-arcs");
    const atlasBboxDs = new Cesium.CustomDataSource("neton-atlas-bbox");
    const shockDs = new Cesium.CustomDataSource("neton-atlas-shock");
    const subseaDs = new Cesium.CustomDataSource("neton-subsea");
    const hazardDs = new Cesium.CustomDataSource("neton-hazards");
    const termDs = new Cesium.CustomDataSource("neton-terminator");

    viewer.scene.primitives.add(points);
    viewer.scene.primitives.add(labels);
    void viewer.dataSources.add(termDs);
    void viewer.dataSources.add(subseaDs);
    void viewer.dataSources.add(atlasArcDs);
    void viewer.dataSources.add(atlasBboxDs);
    void viewer.dataSources.add(shockDs);
    void viewer.dataSources.add(hazardDs);

    pointsRef.current = points;
    labelsRef.current = labels;
    atlasArcDsRef.current = atlasArcDs;
    atlasBboxDsRef.current = atlasBboxDs;
    shockDsRef.current = shockDs;
    subseaDsRef.current = subseaDs;
    hazardDsRef.current = hazardDs;
    termDsRef.current = termDs;

    return () => {
      if (!viewer.isDestroyed()) {
        viewer.scene.primitives.remove(points);
        viewer.scene.primitives.remove(labels);
        viewer.dataSources.remove(termDs, true);
        viewer.dataSources.remove(subseaDs, true);
        viewer.dataSources.remove(atlasArcDs, true);
        viewer.dataSources.remove(atlasBboxDs, true);
        viewer.dataSources.remove(shockDs, true);
        viewer.dataSources.remove(hazardDs, true);
      }
      pointsRef.current = null;
      labelsRef.current = null;
      atlasArcDsRef.current = null;
      atlasBboxDsRef.current = null;
      shockDsRef.current = null;
      subseaDsRef.current = null;
      hazardDsRef.current = null;
      termDsRef.current = null;
    };
  }, [Cesium, viewer, viewerReadyTick]);

  // 2. Render 337 Global Atlas ROIs using GPU PointPrimitiveCollection + decluttered LabelCollection
  useEffect(() => {
    const points = pointsRef.current;
    const labels = labelsRef.current;
    const bboxDs = atlasBboxDsRef.current;
    if (!Cesium || !viewer || viewer.isDestroyed() || !points || !labels || !bboxDs) return;

    points.removeAll();
    labels.removeAll();
    bboxDs.entities.removeAll();

    if (!showAtlas || !atlas) {
      viewer.scene.requestRender();
      return;
    }

    const shockActive = Boolean(atlasShock);
    const focusActive = Boolean(focusGraph.focusId);

    for (const r of atlas.rois) {
      if (!visibleRoiSet.has(r.roi_id)) continue;
      const isSelected = r.roi_id === selectedRoiId;
      const isHovered = r.roi_id === hoveredRoiId;
      const isActiveChip = r.monitoring_tier === "ACTIVE_CHIP";
      const isAlerted = alertedRoiSet.has(r.roi_id);
      const shockDelta = atlasShock?.deltaSupplyPctByRoi[r.roi_id];
      const isShocked = shockDelta !== undefined;
      const isShockSeed = atlasShock?.shockRoiId === r.roi_id;
      const inFocusChain =
        !focusActive ||
        r.roi_id === focusGraph.focusId ||
        focusGraph.up1.has(r.roi_id) ||
        focusGraph.up2.has(r.roi_id) ||
        focusGraph.dn1.has(r.roi_id) ||
        focusGraph.dn2.has(r.roi_id);

      const catColor = Cesium.Color.fromCssColorString(ATLAS_CATEGORY_META[r.category].color);
      let color = catColor;
      let outlineColor = Cesium.Color.fromCssColorString("#0B0E12");
      let outlineWidth = 1.4;
      let pixelSize = isActiveChip ? 7.8 : r.importance >= 5 ? 6.2 : r.importance >= 4 ? 5.0 : 4.2;

      if (isShockSeed) {
        color = Cesium.Color.fromCssColorString("#FF4D4F");
        outlineColor = Cesium.Color.WHITE;
        outlineWidth = 2.4;
        pixelSize = 11.5;
      } else if (isShocked) {
        const sev = Math.min(1, Math.abs(shockDelta) / 40);
        color = Cesium.Color.fromCssColorString(sev > 0.45 ? "#E06C75" : "#E5A04B");
        outlineColor = Cesium.Color.WHITE.withAlpha(0.7);
        outlineWidth = 1.6;
        pixelSize = 6.5 + sev * 4.5;
      } else if (shockActive) {
        color = catColor.withAlpha(0.22);
        pixelSize = 3.5;
      } else if (isAlerted) {
        outlineColor = Cesium.Color.fromCssColorString("#FF7B72");
        outlineWidth = 2.2;
        pixelSize = 8.2;
      } else if (isActiveChip) {
        outlineColor = Cesium.Color.fromCssColorString("#E6F1FF").withAlpha(0.85);
        outlineWidth = 1.8;
      } else if (focusActive && !inFocusChain && !isSelected && !isHovered) {
        color = catColor.withAlpha(0.26);
        outlineWidth = 0.8;
      }

      if (isSelected || isHovered) {
        outlineColor = Cesium.Color.WHITE;
        outlineWidth = 2.3;
        pixelSize = Math.max(pixelSize, 9.2);
      }

      const pos = Cesium.Cartesian3.fromDegrees(r.lon, r.lat, 800);
      points.add({
        position: pos,
        pixelSize,
        color,
        outlineColor,
        outlineWidth,
        id: `roi:${r.roi_id}`,
        disableDepthTestDistance: Number.POSITIVE_INFINITY,
      });

      // Decluttered distance-conditioned labels: selected/hovered/shocked always visible
      const maxLabelDist =
        isSelected || isHovered || isShockSeed
          ? 45_000_000
          : isShocked || isAlerted
            ? 20_000_000
            : focusActive && inFocusChain
              ? 18_000_000
              : isActiveChip
                ? 11_000_000
                : r.importance >= 5
                  ? 7_500_000
                  : r.importance >= 4
                    ? 3_200_000
                    : 1_500_000;

      const labelText = isSelected
        ? `${r.name}${isShocked ? ` (${shockDelta > 0 ? "+" : ""}${shockDelta}%)` : ""}`
        : isShocked
          ? `${r.name.split(" (")[0]} ${shockDelta > 0 ? "+" : ""}${shockDelta}%`
          : r.name.split(" (")[0];

      labels.add({
        position: pos,
        text: labelText,
        font:
          isSelected || isHovered || isShockSeed
            ? "600 11px 'IBM Plex Sans', ui-sans-serif, sans-serif"
            : isActiveChip
              ? "500 10px 'IBM Plex Sans', ui-sans-serif, sans-serif"
              : "400 9.5px 'IBM Plex Sans', ui-sans-serif, sans-serif",
        fillColor:
          isSelected || isHovered || isShockSeed
            ? Cesium.Color.WHITE
            : isShocked
              ? Cesium.Color.fromCssColorString("#FFD8A8")
              : Cesium.Color.fromCssColorString("#C9D4E2").withAlpha(
                  focusActive && !inFocusChain ? 0.18 : 0.9,
                ),
        outlineColor: Cesium.Color.fromCssColorString("#090C10"),
        outlineWidth: 3,
        style: Cesium.LabelStyle.FILL_AND_OUTLINE,
        pixelOffset: new Cesium.Cartesian2(0, -10),
        horizontalOrigin: Cesium.HorizontalOrigin.CENTER,
        verticalOrigin: Cesium.VerticalOrigin.BOTTOM,
        distanceDisplayCondition: new Cesium.DistanceDisplayCondition(0, maxLabelDist),
        id: `roi:${r.roi_id}`,
        disableDepthTestDistance: Number.POSITIVE_INFINITY,
      });

      // Selected or hovered bbox frame ONLY (keeps global view ultra crisp)
      if ((isSelected || isHovered) && r.bbox?.length === 4) {
        const [w, s, e, n] = r.bbox;
        bboxDs.entities.add({
          id: `atlas_bbox:${r.roi_id}`,
          polyline: {
            positions: Cesium.Cartesian3.fromDegreesArray([w, s, e, s, e, n, w, n, w, s]),
            width: isSelected ? 1.6 : 1.1,
            material: new Cesium.PolylineDashMaterialProperty({
              color: Cesium.Color.fromCssColorString(isSelected ? "#FFFFFF" : "#A0B0C4").withAlpha(0.85),
              dashLength: 10,
            }),
            clampToGround: true,
          },
        });
      }
    }

    viewer.scene.requestRender();
  }, [
    Cesium,
    viewer,
    atlas,
    showAtlas,
    visibleRoiSet,
    selectedRoiId,
    hoveredRoiId,
    alertedRoiSet,
    atlasShock,
    focusGraph,
    viewerReadyTick,
  ]);

  // 3. Render 290+ Typed Physically-Routed Arcs (oceanic waypoints + geodesic curves + 1/2-hop focus)
  useEffect(() => {
    const arcDs = atlasArcDsRef.current;
    if (!Cesium || !viewer || viewer.isDestroyed() || !arcDs) return;

    arcDs.entities.removeAll();
    if (!showArcs || !atlas) {
      viewer.scene.requestRender();
      return;
    }

    const focusId = focusGraph.focusId;
    const shockActive = Boolean(atlasShock);
    const hasFilterFocus = Boolean(focusId) && (arcMode === "focused" || Boolean(hoveredRoiId) || Boolean(selectedRoiId));

    arcDs.entities.suspendEvents();
    try {
      for (const edge of atlas.edges) {
        if (activeChannel !== "all" && edge.channel !== activeChannel) continue;
        if (!visibleRoiSet.has(edge.src) && !visibleRoiSet.has(edge.dst)) continue;

        const src = roiById.get(edge.src);
        const dst = roiById.get(edge.dst);
        if (!src || !dst) continue;

        const isUp = focusGraph.upEdges.has(edge.edge_id);
        const isDn = focusGraph.dnEdges.has(edge.edge_id);
        const inFocusedChain = isUp || isDn;
        const shockFlow = atlasShock?.edgeStressById[edge.edge_id] ?? 0;

        if (arcMode === "focused" && focusId && !inFocusedChain && !shockActive) {
          continue;
        }

        const chMeta = ATLAS_CHANNEL_META[edge.channel];
        let hex = chMeta.color;
        let alpha = 0.42;
        let width = 1.15 + edge.weight * 1.4;

        if (shockActive) {
          if (shockFlow > 0.01) {
            hex = shockFlow > 0.25 ? "#FF5D5D" : "#F5A623";
            alpha = Math.min(0.95, 0.55 + shockFlow * 0.45);
            width = 1.8 + shockFlow * 2.8;
          } else {
            alpha = 0.06;
            width = 0.8;
          }
        } else if (hasFilterFocus) {
          if (isUp) {
            hex = "#E5A04B"; // upstream suppliers = warm amber
            alpha = 0.92;
            width = 1.8 + edge.weight * 1.9;
          } else if (isDn) {
            hex = "#5BB98C"; // downstream customers = vivid emerald
            alpha = 0.92;
            width = 1.8 + edge.weight * 1.9;
          } else {
            alpha = 0.07;
            width = 0.75;
          }
        }

        const segments =
          edge.mode === "maritime" && Array.isArray(edge.waypoints) && edge.waypoints.length >= 2
            ? buildWaypointArc(edge.waypoints, 18_000)
            : buildGreatCircleArc(src.lat, src.lon, dst.lat, dst.lon, 28);

        if (segments.length === 0) continue;
        const baseColor = Cesium.Color.fromCssColorString(hex).withAlpha(alpha);

        const useDash = (animateFlow || shockFlow > 0.05) && (alpha > 0.2);
        const material = useDash
          ? new Cesium.PolylineDashMaterialProperty({
              color: baseColor,
              gapColor: baseColor.withAlpha(alpha * 0.22),
              dashLength: edge.mode === "maritime" ? 18 : 22,
              dashPattern: 255,
            })
          : new Cesium.PolylineGlowMaterialProperty({
              glowPower: shockFlow > 0.05 || isUp || isDn ? 0.16 : 0.06,
              taperPower: 1.0,
              color: baseColor,
            });

        segments.forEach((seg, si) => {
          const flat: number[] = [];
          for (const p of seg) flat.push(p.lon, p.lat, p.altMeters);
          arcDs.entities.add({
            id: `atlas_arc:${edge.edge_id}:${si}`,
            polyline: {
              positions: Cesium.Cartesian3.fromDegreesArrayHeights(flat),
              width,
              material,
              arcType: Cesium.ArcType.NONE,
            },
          });
        });
      }
    } finally {
      arcDs.entities.resumeEvents();
    }
    viewer.scene.requestRender();
  }, [
    Cesium,
    viewer,
    atlas,
    showArcs,
    activeChannel,
    arcMode,
    animateFlow,
    visibleRoiSet,
    roiById,
    focusGraph,
    selectedRoiId,
    hoveredRoiId,
    atlasShock,
    viewerReadyTick,
  ]);

  // 4. What-If Shock wave concentric rings (Hop 1 -> Hop 2 -> Hop 3)
  useEffect(() => {
    const shockDs = shockDsRef.current;
    if (!Cesium || !viewer || viewer.isDestroyed() || !shockDs) return;

    shockDs.entities.removeAll();
    if (!atlasShock || !atlas) {
      viewer.scene.requestRender();
      return;
    }

    shockDs.entities.suspendEvents();
    try {
      const seed = roiById.get(atlasShock.shockRoiId);
      if (seed) {
        // Multi-ring epicenter wave
        for (const [mult, alpha] of [
          [1, 0.9],
          [2.1, 0.52],
          [3.4, 0.25],
        ] as const) {
          shockDs.entities.add({
            id: `atlas_shock_wave:${seed.roi_id}:${mult}`,
            position: Cesium.Cartesian3.fromDegrees(seed.lon, seed.lat, 1200),
            ellipse: {
              semiMajorAxis: 220_000 * mult,
              semiMinorAxis: 220_000 * mult,
              height: 1200,
              fill: mult === 1,
              material: Cesium.Color.fromCssColorString("#FF4D4F").withAlpha(0.14),
              outline: true,
              outlineColor: Cesium.Color.fromCssColorString("#FF4D4F").withAlpha(alpha),
              outlineWidth: mult === 1 ? 2.2 : 1.3,
            },
          });
        }
      }

      for (const hit of atlasShock.affectedRois.slice(0, 48)) {
        if (hit.roiId === atlasShock.shockRoiId) continue;
        const r = roiById.get(hit.roiId);
        if (!r) continue;
        const mag = Math.min(1, Math.abs(hit.deltaSupplyPct) / 40);
        const radius = 90_000 + mag * 260_000;
        const ringHex = hit.hop === 1 ? "#FF6B6B" : hit.hop === 2 ? "#F5A623" : "#D19A66";
        shockDs.entities.add({
          id: `atlas_shock_hit:${hit.roiId}`,
          position: Cesium.Cartesian3.fromDegrees(r.lon, r.lat, 1100),
          ellipse: {
            semiMajorAxis: radius,
            semiMinorAxis: radius,
            height: 1100,
            material: Cesium.Color.fromCssColorString(ringHex).withAlpha(0.08 + mag * 0.14),
            outline: true,
            outlineColor: Cesium.Color.fromCssColorString(ringHex).withAlpha(0.82),
            outlineWidth: hit.hop === 1 ? 1.8 : 1.1,
          },
        });
      }
    } finally {
      shockDs.entities.resumeEvents();
    }
    viewer.scene.requestRender();
  }, [Cesium, viewer, atlasShock, atlas, roiById, viewerReadyTick]);

  // 5. TeleGeography Submarine Fiber Optic Cables (735 real cables, key `K`)
  useEffect(() => {
    const subseaDs = subseaDsRef.current;
    if (!Cesium || !viewer || viewer.isDestroyed() || !subseaDs) return;

    subseaDs.entities.removeAll();
    if (!showSubsea || !subsea?.features?.length) {
      viewer.scene.requestRender();
      return;
    }

    const cableColor = Cesium.Color.fromCssColorString("#3EC6DE").withAlpha(0.42);
    let segCounter = 0;
    subseaDs.entities.suspendEvents();
    try {
      const addLine = (coords: unknown, id: string) => {
        if (!Array.isArray(coords) || coords.length < 2) return;
        const flat: number[] = [];
        let prevLon: number | null = null;
        for (const pt of coords) {
          if (!Array.isArray(pt) || pt.length < 2) continue;
          const lon = Number(pt[0]);
          const lat = Number(pt[1]);
          if (!Number.isFinite(lon) || !Number.isFinite(lat)) continue;
          // Break at antimeridian
          if (prevLon !== null && Math.abs(lon - prevLon) > 180) {
            if (flat.length >= 4) {
              const segId = `${id}:am_${segCounter++}`;
              if (!subseaDs.entities.getById(segId)) {
                subseaDs.entities.add({
                  id: segId,
                  polyline: {
                    positions: Cesium.Cartesian3.fromDegreesArray(flat),
                    width: 1.0,
                    material: cableColor,
                    clampToGround: true,
                  },
                });
              }
            }
            flat.length = 0;
          }
          flat.push(lon, lat);
          prevLon = lon;
        }
        if (flat.length >= 4 && !subseaDs.entities.getById(id)) {
          subseaDs.entities.add({
            id,
            polyline: {
              positions: Cesium.Cartesian3.fromDegreesArray(flat),
              width: 1.0,
              material: cableColor,
              clampToGround: true,
            },
          });
        }
      };

      subsea.features.forEach((f, fi) => {
        const cid = f.properties?.id || f.properties?.name || "cable";
        const g = f.geometry;
        if (!g) return;
        if (g.type === "LineString") {
          addLine(g.coordinates, `subsea:${fi}:${cid}`);
        } else if (g.type === "MultiLineString" && Array.isArray(g.coordinates)) {
          g.coordinates.forEach((seg, si) => addLine(seg, `subsea:${fi}:${cid}:${si}`));
        }
      });
    } finally {
      subseaDs.entities.resumeEvents();
    }
    viewer.scene.requestRender();
  }, [Cesium, viewer, showSubsea, subsea, viewerReadyTick]);

  // 6. Live Hazards (USGS M>=4.0 Earthquakes + NASA EONET natural events)
  useEffect(() => {
    const hazardDs = hazardDsRef.current;
    if (!Cesium || !viewer || viewer.isDestroyed() || !hazardDs) return;

    hazardDs.entities.removeAll();
    if (!showHazards || !hazards?.events?.length) {
      viewer.scene.requestRender();
      return;
    }

    hazardDs.entities.suspendEvents();
    try {
      for (const ev of hazards.events) {
        if (ev.source === "usgs") {
          const mag = ev.magnitude ?? 4.0;
          const isMajor = mag >= 5.5;
          const colorHex = isMajor ? "#FF4D4F" : mag >= 4.8 ? "#FA8C16" : "#F5C451";
          const c = Cesium.Color.fromCssColorString(colorHex);
          const radiusM = Math.max(45_000, Math.pow(1.85, mag - 3.0) * 58_000);

          hazardDs.entities.add({
            id: `hazard:${ev.event_id}`,
            position: Cesium.Cartesian3.fromDegrees(ev.lon, ev.lat, 700),
            point: {
              pixelSize: isMajor ? 7.5 : 5,
              color: c,
              outlineColor: Cesium.Color.fromCssColorString("#0B0E12"),
              outlineWidth: 1.2,
            },
            ellipse: {
              semiMajorAxis: radiusM,
              semiMinorAxis: radiusM,
              height: 700,
              material: c.withAlpha(isMajor ? 0.14 : 0.08),
              outline: true,
              outlineColor: c.withAlpha(isMajor ? 0.8 : 0.55),
              outlineWidth: isMajor ? 1.6 : 1.0,
            },
          });
          if (isMajor) {
            hazardDs.entities.add({
              id: `hazard_outer:${ev.event_id}`,
              position: Cesium.Cartesian3.fromDegrees(ev.lon, ev.lat, 700),
              ellipse: {
                semiMajorAxis: radiusM * 1.9,
                semiMinorAxis: radiusM * 1.9,
                height: 700,
                fill: false,
                outline: true,
                outlineColor: c.withAlpha(0.35),
                outlineWidth: 1.0,
              },
            });
          }
        } else {
          // NASA EONET natural event
          const isFire = ev.kind === "wildfires";
          const isVolc = ev.kind === "volcanoes";
          const colorHex = isVolc ? "#FF6B6B" : isFire ? "#FF9F43" : "#64B5F6";
          const c = Cesium.Color.fromCssColorString(colorHex);
          hazardDs.entities.add({
            id: `hazard:${ev.event_id}`,
            position: Cesium.Cartesian3.fromDegrees(ev.lon, ev.lat, 700),
            point: {
              pixelSize: 6.2,
              color: c,
              outlineColor: Cesium.Color.fromCssColorString("#0B0E12"),
              outlineWidth: 1.4,
            },
          });
        }
      }
    } finally {
      hazardDs.entities.resumeEvents();
    }
    viewer.scene.requestRender();
  }, [Cesium, viewer, showHazards, hazards, viewerReadyTick]);

  // 7. Real Astronomical Solar Terminator synced to T_v (key `T`)
  useEffect(() => {
    const termDs = termDsRef.current;
    if (!Cesium || !viewer || viewer.isDestroyed() || !termDs) return;

    termDs.entities.removeAll();
    if (!showTerminator) {
      viewer.scene.requestRender();
      return;
    }

    const { terminatorLine, nightPolygon, subsolar } = computeTerminatorGeometry(
      new Date(simTimeMs),
      4,
    );
    const nightFlat: number[] = [];
    for (const [lon, lat] of nightPolygon) nightFlat.push(lon, lat);
    const lineFlat: number[] = [];
    for (const [lon, lat] of terminatorLine) lineFlat.push(lon, lat);

    termDs.entities.suspendEvents();
    try {
      termDs.entities.add({
        id: "solar_night_shade",
        polygon: {
          hierarchy: new Cesium.PolygonHierarchy(Cesium.Cartesian3.fromDegreesArray(nightFlat)),
          material: Cesium.Color.fromCssColorString("#02050B").withAlpha(0.38),
          height: 300,
          outline: false,
        },
      });
      termDs.entities.add({
        id: "solar_terminator_line",
        polyline: {
          positions: Cesium.Cartesian3.fromDegreesArray(lineFlat),
          width: 1.6,
          material: Cesium.Color.fromCssColorString("#F4C46B").withAlpha(0.68),
          clampToGround: true,
        },
      });
      termDs.entities.add({
        id: "solar_subsolar_pt",
        position: Cesium.Cartesian3.fromDegrees(subsolar.lon, subsolar.lat, 5_000),
        point: {
          pixelSize: 6.5,
          color: Cesium.Color.fromCssColorString("#FFD97D"),
          outlineColor: Cesium.Color.fromCssColorString("#F4A236").withAlpha(0.65),
          outlineWidth: 3,
        },
      });
    } finally {
      termDs.entities.resumeEvents();
    }
    viewer.scene.requestRender();
  }, [Cesium, viewer, showTerminator, simTimeMs, viewerReadyTick]);

  // 8. Projection mode switcher: 3D / 2.5D Columbus / 2D Flat
  useEffect(() => {
    if (!Cesium || !viewer || viewer.isDestroyed()) return;
    const targetMode =
      projectionMode === "2d"
        ? Cesium.SceneMode.SCENE2D
        : projectionMode === "columbus"
          ? Cesium.SceneMode.COLUMBUS_VIEW
          : Cesium.SceneMode.SCENE3D;
    if (viewer.scene.mode === targetMode) return;
    if (targetMode === Cesium.SceneMode.SCENE2D) {
      viewer.scene.morphTo2D(0.9);
    } else if (targetMode === Cesium.SceneMode.COLUMBUS_VIEW) {
      viewer.scene.morphToColumbusView(0.9);
    } else {
      viewer.scene.morphTo3D(0.9);
    }
    viewer.scene.requestRender();
  }, [Cesium, viewer, projectionMode, viewerReadyTick]);
}
