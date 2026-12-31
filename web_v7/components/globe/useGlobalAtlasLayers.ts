"use client";

import { useEffect, useMemo, useRef } from "react";
import type * as CesiumTypes from "cesium";
import { ATLAS_CATEGORY_META, ATLAS_CHANNEL_META } from "@/lib/corridors";
import { computeSubsolarPoint, computeTerminatorAlpha } from "@/lib/solar_math";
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
  labelLayerRef?: React.MutableRefObject<CesiumTypes.ImageryLayer | null>;
  terminatorLayerRef?: React.MutableRefObject<CesiumTypes.ImageryLayer | null>;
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
    labelLayerRef,
    terminatorLayerRef,
  } = params;

  const pointsRef = useRef<CesiumTypes.PointPrimitiveCollection | null>(null);
  const labelsRef = useRef<CesiumTypes.LabelCollection | null>(null);
  const atlasArcDsRef = useRef<CesiumTypes.CustomDataSource | null>(null);
  const atlasBboxDsRef = useRef<CesiumTypes.CustomDataSource | null>(null);
  const shockDsRef = useRef<CesiumTypes.CustomDataSource | null>(null);
  const subseaDsRef = useRef<CesiumTypes.CustomDataSource | null>(null);
  const hazardDsRef = useRef<CesiumTypes.CustomDataSource | null>(null);
  const localTermLayerRef = useRef<CesiumTypes.ImageryLayer | null>(null);
  const termBucketRef = useRef<number | null>(null);
  const pointMetaRef = useRef<Array<{ p: CesiumTypes.PointPrimitive; l: CesiumTypes.Label; pos: CesiumTypes.Cartesian3 }>>([]);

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

    viewer.scene.primitives.add(points);
    viewer.scene.primitives.add(labels);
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

    return () => {
      if (!viewer.isDestroyed()) {
        viewer.scene.primitives.remove(points);
        viewer.scene.primitives.remove(labels);
        viewer.dataSources.remove(subseaDs, true);
        viewer.dataSources.remove(atlasArcDs, true);
        viewer.dataSources.remove(atlasBboxDs, true);
        viewer.dataSources.remove(shockDs, true);
        viewer.dataSources.remove(hazardDs, true);
        if (localTermLayerRef.current && viewer.imageryLayers.contains(localTermLayerRef.current)) {
          viewer.imageryLayers.remove(localTermLayerRef.current, true);
        }
      }
      pointsRef.current = null;
      labelsRef.current = null;
      atlasArcDsRef.current = null;
      atlasBboxDsRef.current = null;
      shockDsRef.current = null;
      subseaDsRef.current = null;
      hazardDsRef.current = null;
      localTermLayerRef.current = null;
      termBucketRef.current = null;
      if (terminatorLayerRef) terminatorLayerRef.current = null;
    };
  }, [Cesium, viewer, viewerReadyTick, terminatorLayerRef]);

  // 2. Render 337 Global Atlas ROIs using GPU PointPrimitiveCollection + decluttered LabelCollection
  useEffect(() => {
    const points = pointsRef.current;
    const labels = labelsRef.current;
    const bboxDs = atlasBboxDsRef.current;
    if (!Cesium || !viewer || viewer.isDestroyed() || !points || !labels || !bboxDs) return;

    points.removeAll();
    labels.removeAll();
    bboxDs.entities.removeAll();
    pointMetaRef.current = [];

    if (!showAtlas || !atlas) {
      viewer.scene.requestRender();
      return;
    }

    const shockActive = Boolean(atlasShock);
    const focusActive = Boolean(focusGraph.focusId);
    const is3d = viewer.scene.mode === Cesium.SceneMode.SCENE3D;
    const camPos = viewer.camera.positionWC;
    const camAlt = viewer.camera.positionCartographic?.height ?? 15_000_000;
    const occluder = is3d
      ? new Cesium.EllipsoidalOccluder(viewer.scene.globe.ellipsoid, camPos)
      : null;
    // Allow tiny relief tolerance only when zoomed very close (< 5 km); enforce real occlusion at orbital altitudes
    const depthDist = camAlt < 5_000 ? Number.POSITIVE_INFINITY : 0;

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
      let outlineColor = Cesium.Color.fromCssColorString("#06090F").withAlpha(0.95);
      let outlineWidth = 1.9;
      let pixelSize = isActiveChip ? 8.2 : r.importance >= 5 ? 6.6 : r.importance >= 4 ? 5.4 : 4.6;

      if (isShockSeed) {
        color = Cesium.Color.fromCssColorString("#FF4D4F");
        outlineColor = Cesium.Color.WHITE;
        outlineWidth = 2.4;
        pixelSize = 11.5;
      } else if (isShocked) {
        const sev = Math.min(1, Math.abs(shockDelta) / 40);
        color = Cesium.Color.fromCssColorString(sev > 0.45 ? "#E06C75" : "#E5A04B");
        outlineColor = Cesium.Color.fromCssColorString("#06090F");
        outlineWidth = 2.0;
        pixelSize = 6.8 + sev * 4.5;
      } else if (shockActive) {
        color = catColor.withAlpha(0.24);
        pixelSize = 3.8;
      } else if (isAlerted) {
        outlineColor = Cesium.Color.fromCssColorString("#FF7B72");
        outlineWidth = 2.2;
        pixelSize = 8.4;
      } else if (isActiveChip) {
        outlineColor = Cesium.Color.fromCssColorString("#06090F");
        outlineWidth = 2.2;
      } else if (focusActive && !inFocusChain && !isSelected && !isHovered) {
        color = catColor.withAlpha(0.26);
        outlineWidth = 1.0;
      }

      if (isSelected || isHovered) {
        outlineColor = Cesium.Color.WHITE;
        outlineWidth = 2.4;
        pixelSize = Math.max(pixelSize, 9.5);
      }

      const pos = Cesium.Cartesian3.fromDegrees(r.lon, r.lat, 0);
      const visible = occluder ? occluder.isPointVisible(pos) : true;
      const p = points.add({
        position: pos,
        pixelSize,
        color,
        outlineColor,
        outlineWidth,
        id: `roi:${r.roi_id}`,
        disableDepthTestDistance: depthDist,
        show: visible,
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

      const l = labels.add({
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
              : Cesium.Color.fromCssColorString("#DCE5F2").withAlpha(
                  focusActive && !inFocusChain ? 0.18 : 0.94,
                ),
        outlineColor: Cesium.Color.fromCssColorString("#06090F"),
        outlineWidth: 3.2,
        style: Cesium.LabelStyle.FILL_AND_OUTLINE,
        pixelOffset: new Cesium.Cartesian2(0, -10),
        horizontalOrigin: Cesium.HorizontalOrigin.CENTER,
        verticalOrigin: Cesium.VerticalOrigin.BOTTOM,
        distanceDisplayCondition: new Cesium.DistanceDisplayCondition(0, maxLabelDist),
        id: `roi:${r.roi_id}`,
        disableDepthTestDistance: depthDist,
        show: visible,
      });

      pointMetaRef.current.push({ p, l, pos });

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

  // 2b. EllipsoidalOccluder visibility sync on camera rotation/zoom & scene morph (3D only)
  useEffect(() => {
    if (!Cesium || !viewer || viewer.isDestroyed()) return;
    const updateOcclusion = () => {
      if (viewer.isDestroyed()) return;
      const items = pointMetaRef.current;
      if (!items.length) return;
      const is3d = viewer.scene.mode === Cesium.SceneMode.SCENE3D;
      const camAlt = viewer.camera.positionCartographic?.height ?? 15_000_000;
      const depthDist = camAlt < 5_000 ? Number.POSITIVE_INFINITY : 0;
      if (!is3d) {
        for (const item of items) {
          item.p.show = true;
          item.l.show = true;
          item.p.disableDepthTestDistance = depthDist;
          item.l.disableDepthTestDistance = depthDist;
        }
        return;
      }
      const occluder = new Cesium.EllipsoidalOccluder(
        viewer.scene.globe.ellipsoid,
        viewer.camera.positionWC,
      );
      for (const item of items) {
        const vis = occluder.isPointVisible(item.pos);
        item.p.show = vis;
        item.l.show = vis;
        item.p.disableDepthTestDistance = depthDist;
        item.l.disableDepthTestDistance = depthDist;
      }
    };
    updateOcclusion();
    viewer.camera.changed.addEventListener(updateOcclusion);
    viewer.camera.moveEnd.addEventListener(updateOcclusion);
    viewer.scene.morphComplete.addEventListener(updateOcclusion);
    return () => {
      if (!viewer.isDestroyed()) {
        viewer.camera.changed.removeEventListener(updateOcclusion);
        viewer.camera.moveEnd.removeEventListener(updateOcclusion);
        viewer.scene.morphComplete.removeEventListener(updateOcclusion);
      }
    };
  }, [Cesium, viewer, viewerReadyTick]);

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
            position: Cesium.Cartesian3.fromDegrees(ev.lon, ev.lat, 0),
            point: {
              pixelSize: isMajor ? 7.5 : 5,
              color: c,
              outlineColor: Cesium.Color.fromCssColorString("#06090F"),
              outlineWidth: 1.5,
              disableDepthTestDistance: 0,
            },
            ellipse: {
              semiMajorAxis: radiusM,
              semiMinorAxis: radiusM,
              height: 0,
              material: c.withAlpha(isMajor ? 0.14 : 0.08),
              outline: true,
              outlineColor: c.withAlpha(isMajor ? 0.8 : 0.55),
              outlineWidth: isMajor ? 1.6 : 1.0,
            },
          });
          if (isMajor) {
            hazardDs.entities.add({
              id: `hazard_outer:${ev.event_id}`,
              position: Cesium.Cartesian3.fromDegrees(ev.lon, ev.lat, 0),
              ellipse: {
                semiMajorAxis: radiusM * 1.9,
                semiMinorAxis: radiusM * 1.9,
                height: 0,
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
            position: Cesium.Cartesian3.fromDegrees(ev.lon, ev.lat, 0),
            point: {
              pixelSize: 6.2,
              color: c,
              outlineColor: Cesium.Color.fromCssColorString("#06090F"),
              outlineWidth: 1.6,
              disableDepthTestDistance: 0,
            },
          });
        }
      }
    } finally {
      hazardDs.entities.resumeEvents();
    }
    viewer.scene.requestRender();
  }, [Cesium, viewer, showHazards, hazards, viewerReadyTick]);

  // 7. Real Astronomical Solar Terminator as equirectangular SingleTileImageryProvider (ZERO Z-fighting / flicker)
  useEffect(() => {
    if (!Cesium || !viewer || viewer.isDestroyed()) return;

    const existing = localTermLayerRef.current;
    if (!showTerminator) {
      if (existing && viewer.imageryLayers.contains(existing)) {
        existing.show = false;
      }
      viewer.scene.requestRender();
      return;
    }

    // Regenerate strictly in >= 60 s buckets (never per second, never on camera.changed)
    const bucket = Math.floor(simTimeMs / 60_000);
    if (existing && viewer.imageryLayers.contains(existing) && termBucketRef.current === bucket) {
      if (!existing.show) {
        existing.show = true;
        viewer.scene.requestRender();
      }
      return;
    }

    const width = 512;
    const height = 256;
    const canvas = document.createElement("canvas");
    canvas.width = width;
    canvas.height = height;
    const ctx = canvas.getContext("2d");
    if (!ctx) return;

    const sub = computeSubsolarPoint(new Date(bucket * 60_000));
    const DEG2RAD = Math.PI / 180;
    const RAD2DEG = 180 / Math.PI;
    const sinSubLat = Math.sin(sub.lat * DEG2RAD);
    const cosSubLat = Math.cos(sub.lat * DEG2RAD);

    const img = ctx.createImageData(width, height);
    const data = img.data;
    for (let y = 0; y < height; y++) {
      // Top row = +90°N, bottom row = -90°S
      const latDeg = 90 - ((y + 0.5) / height) * 180;
      const latRad = latDeg * DEG2RAD;
      const sinLat = Math.sin(latRad);
      const cosLat = Math.cos(latRad);
      for (let x = 0; x < width; x++) {
        const lonDeg = -180 + ((x + 0.5) / width) * 360;
        const dLam = (lonDeg - sub.lon) * DEG2RAD;
        const cosZ = Math.max(
          -1,
          Math.min(1, sinLat * sinSubLat + cosLat * cosSubLat * Math.cos(dLam)),
        );
        const elevDeg = 90 - Math.acos(cosZ) * RAD2DEG;
        const alpha = computeTerminatorAlpha(elevDeg);
        const idx = (y * width + x) * 4;
        data[idx] = 4;
        data[idx + 1] = 8;
        data[idx + 2] = 16;
        data[idx + 3] = Math.round(alpha * 255);
      }
    }
    ctx.putImageData(img, 0, 0);

    const provider = new Cesium.SingleTileImageryProvider({
      url: canvas.toDataURL("image/png"),
      rectangle: Cesium.Rectangle.MAX_VALUE,
      tileWidth: width,
      tileHeight: height,
    });
    const nextLayer = new Cesium.ImageryLayer(provider, { alpha: 1.0 });
    nextLayer.show = true;

    // Atomic double-buffered swap: add new layer BEFORE removing previous one (zero blank frames)
    viewer.imageryLayers.add(nextLayer);
    if (labelLayerRef?.current && viewer.imageryLayers.contains(labelLayerRef.current)) {
      viewer.imageryLayers.raiseToTop(labelLayerRef.current);
    }
    if (existing && viewer.imageryLayers.contains(existing)) {
      viewer.imageryLayers.remove(existing, true);
    }
    localTermLayerRef.current = nextLayer;
    termBucketRef.current = bucket;
    if (terminatorLayerRef) terminatorLayerRef.current = nextLayer;

    viewer.scene.requestRender();
  }, [Cesium, viewer, showTerminator, simTimeMs, viewerReadyTick, labelLayerRef, terminatorLayerRef]);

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
