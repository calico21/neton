"use client";

import { useEffect, useMemo, useRef } from "react";
import type * as CesiumTypes from "cesium";
import { ATLAS_CATEGORY_META } from "@/lib/corridors";
import { computeSubsolarPoint, computeTerminatorAlpha } from "@/lib/solar_math";
import type {
  AtlasCategory,
  AtlasChannel,
  AtlasEdge,
  AtlasRoi,
  GlobalAtlasPayload,
  GlobeProjectionMode,
  HazardRoiAlert,
  HazardsPayload,
  SubseaCablesPayload,
} from "@/lib/types";
import type { AtlasShockResult } from "@/lib/whatif_math";
import { GLOBE_THEME } from "./globe_theme";
import { buildGreatCircleArc, buildWaypointArc, haversineKm } from "./orbital_math";

interface RoiPointMeta {
  p: CesiumTypes.PointPrimitive;
  pos: CesiumTypes.Cartesian3;
}

const STRATEGIC_CHOKEPOINT_RE =
  /(hormuz|suez|gibraltar|bab[\s_-]*el[\s_-]*mandeb|malacca|singapore|ras[\s_-]*tanura)/i;

const CRITICAL_CORRIDOR_RE =
  /(bab[\s_-]*el[\s_-]*mandeb|suez|red[\s_-]*sea|kharg|abqaiq|ras[\s_-]*laffan|fujairah|yanbu|basra)/i;

function isStrategicChokepoint(roi: AtlasRoi): boolean {
  return STRATEGIC_CHOKEPOINT_RE.test(roi.roi_id) || STRATEGIC_CHOKEPOINT_RE.test(roi.name);
}

function isCriticalCorridor(roi: AtlasRoi): boolean {
  return CRITICAL_CORRIDOR_RE.test(roi.roi_id) || CRITICAL_CORRIDOR_RE.test(roi.name);
}

function resolveHarmonicArcColor(
  edge: AtlasEdge,
  src: AtlasRoi,
  dst: AtlasRoi,
  isTrunk: boolean,
  distKm: number,
): string {
  const palette = GLOBE_THEME.arcPalette;
  // Coral-red: regulatory access OR high-risk Red Sea / Bab el-Mandeb / Gulf corridor links
  if (
    edge.channel === "regulatory_access" ||
    (edge.mode === "maritime" && isCriticalCorridor(src) && isCriticalCorridor(dst)) ||
    (isTrunk && (src.category === "chokepoint" && dst.category === "energy"))
  ) {
    return palette.criticalDisruption;
  }
  // Amber-gold: strategic intercontinental chokepoint trunks & input_cost
  if (
    edge.channel === "input_cost" ||
    (isTrunk && (isStrategicChokepoint(src) || isStrategicChokepoint(dst)))
  ) {
    return palette.strategicTrunk;
  }
  // Discreet violet: revenue/demand, funding, OR long transoceanic crossings
  if (
    edge.channel === "revenue_demand" ||
    edge.channel === "liquidity_funding" ||
    distKm > 6_800
  ) {
    return palette.demandFunding;
  }
  // Emerald-teal: coastal / regional feeders & regional energy/LNG
  if (
    !isTrunk &&
    (edge.mode === "maritime" ||
      src.category === "energy" ||
      dst.category === "energy" ||
      src.category === "minerals" ||
      dst.category === "minerals")
  ) {
    return palette.coastalRegional;
  }
  // Contained slate-blue: Europe / Atlantic / Mediterranean / Indian Ocean clusters
  return palette.europeMed;
}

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
  showCorridorMesh?: boolean;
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
 * High-performance Cesium layer engine for:
 *  - 337 Global Atlas ROIs (crisp GPU PointPrimitiveCollection, ZERO permanent labels)
 *  - 294 Typed Physically-Routed Arcs (oceanic trunk hierarchy + harmonic palette + hover/shock cascade)
 *  - Optional visual-only Corridor Mesh (proximity links, NEVER mutates atlas.edges)
 *  - 735 TeleGeography Submarine Fiber Optic Cables
 *  - Live USGS Earthquakes (M>=4.0) + NASA EONET natural events
 *  - Real Astronomical Solar Terminator synced to T_v (bucketed >= 60s, double-buffered)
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
    showCorridorMesh = false,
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
  const atlasArcDsRef = useRef<CesiumTypes.CustomDataSource | null>(null);
  const corridorMeshDsRef = useRef<CesiumTypes.CustomDataSource | null>(null);
  const atlasBboxDsRef = useRef<CesiumTypes.CustomDataSource | null>(null);
  const shockDsRef = useRef<CesiumTypes.CustomDataSource | null>(null);
  const subseaDsRef = useRef<CesiumTypes.CustomDataSource | null>(null);
  const hazardDsRef = useRef<CesiumTypes.CustomDataSource | null>(null);
  const localTermLayerRef = useRef<CesiumTypes.ImageryLayer | null>(null);
  const termBucketRef = useRef<number | null>(null);
  const pointMetaRef = useRef<RoiPointMeta[]>([]);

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

  // 1-hop & 2-hop upstream/downstream sets around hovered or focused ROI
  const focusGraph = useMemo(() => {
    const focusId = hoveredRoiId ?? (arcMode === "focused" ? selectedRoiId : null);
    const up1 = new Set<string>();
    const up2 = new Set<string>();
    const dn1 = new Set<string>();
    const dn2 = new Set<string>();
    const upEdges = new Set<string>();
    const dnEdges = new Set<string>();
    if (!focusId || !atlas) {
      return { focusId: null, up1, up2, dn1, dn2, upEdges, dnEdges };
    }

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
  }, [atlas, hoveredRoiId, selectedRoiId, arcMode]);

  // 1. Initialize dedicated GPU collections & data sources once when viewer is ready
  useEffect(() => {
    if (!Cesium || !viewer || viewer.isDestroyed()) return;

    const points = new Cesium.PointPrimitiveCollection();
    const corridorMeshDs = new Cesium.CustomDataSource("neton-corridor-mesh");
    const atlasArcDs = new Cesium.CustomDataSource("neton-atlas-arcs");
    const atlasBboxDs = new Cesium.CustomDataSource("neton-atlas-bbox");
    const shockDs = new Cesium.CustomDataSource("neton-atlas-shock");
    const subseaDs = new Cesium.CustomDataSource("neton-subsea");
    const hazardDs = new Cesium.CustomDataSource("neton-hazards");

    viewer.scene.primitives.add(points);
    void viewer.dataSources.add(subseaDs);
    void viewer.dataSources.add(corridorMeshDs);
    void viewer.dataSources.add(atlasArcDs);
    void viewer.dataSources.add(atlasBboxDs);
    void viewer.dataSources.add(shockDs);
    void viewer.dataSources.add(hazardDs);

    pointsRef.current = points;
    corridorMeshDsRef.current = corridorMeshDs;
    atlasArcDsRef.current = atlasArcDs;
    atlasBboxDsRef.current = atlasBboxDs;
    shockDsRef.current = shockDs;
    subseaDsRef.current = subseaDs;
    hazardDsRef.current = hazardDs;

    return () => {
      if (!viewer.isDestroyed()) {
        viewer.scene.primitives.remove(points);
        viewer.dataSources.remove(subseaDs, true);
        viewer.dataSources.remove(corridorMeshDs, true);
        viewer.dataSources.remove(atlasArcDs, true);
        viewer.dataSources.remove(atlasBboxDs, true);
        viewer.dataSources.remove(shockDs, true);
        viewer.dataSources.remove(hazardDs, true);
        if (localTermLayerRef.current && viewer.imageryLayers.contains(localTermLayerRef.current)) {
          viewer.imageryLayers.remove(localTermLayerRef.current, true);
        }
      }
      pointsRef.current = null;
      corridorMeshDsRef.current = null;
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

  // 2. Render 337 Global Atlas ROIs as crisp small luminous dots (ZERO permanent labels)
  useEffect(() => {
    const points = pointsRef.current;
    const bboxDs = atlasBboxDsRef.current;
    if (!Cesium || !viewer || viewer.isDestroyed() || !points || !bboxDs) return;

    points.removeAll();
    bboxDs.entities.removeAll();
    pointMetaRef.current = [];

    if (!showAtlas || !atlas) {
      viewer.scene.requestRender();
      return;
    }

    const shockActive = Boolean(atlasShock);
    // Only dim unrelated dots when actively hovering, in Focused arc mode, or running a Shock simulation
    const focusActive = Boolean(focusGraph.focusId);
    const is3d = viewer.scene.mode === Cesium.SceneMode.SCENE3D;
    const camPos = viewer.camera.positionWC;
    const camAlt = viewer.camera.positionCartographic?.height ?? 16_200_000;
    const occluder = is3d
      ? new Cesium.EllipsoidalOccluder(viewer.scene.globe.ellipsoid, camPos)
      : null;
    const depthDist = camAlt < 5_000 ? Number.POSITIVE_INFINITY : 0;

    const catBaseOutline = Cesium.Color.fromCssColorString(GLOBE_THEME.roi.activeChip.outlineColor);
    const atlasOutline = Cesium.Color.fromCssColorString(GLOBE_THEME.roi.atlas.outlineColor).withAlpha(0.55);
    const selectedOutline = Cesium.Color.fromCssColorString(GLOBE_THEME.roi.selected.outlineColor);
    const alertedOutline = Cesium.Color.fromCssColorString(GLOBE_THEME.roi.alerted.outlineColor);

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

      const catColor = Cesium.Color.fromCssColorString(
        GLOBE_THEME.categories[r.category] ?? ATLAS_CATEGORY_META[r.category].color,
      );
      let color = isActiveChip
        ? catColor.withAlpha(0.95)
        : catColor.withAlpha(GLOBE_THEME.roi.atlas.alpha);
      let outlineColor = isActiveChip ? catBaseOutline.withAlpha(0.85) : atlasOutline;
      let outlineWidth: number = isActiveChip
        ? GLOBE_THEME.roi.activeChip.outlineWidth
        : GLOBE_THEME.roi.atlas.outlineWidth;
      let pixelSize: number = isActiveChip
        ? GLOBE_THEME.roi.activeChip.pixelSize
        : r.importance >= 5
          ? GLOBE_THEME.roi.atlas.sizeImp5
          : r.importance >= 4
            ? GLOBE_THEME.roi.atlas.sizeImp4
            : GLOBE_THEME.roi.atlas.sizeDefault;

      if (isShockSeed) {
        color = Cesium.Color.fromCssColorString(GLOBE_THEME.roi.shockSeedColor);
        outlineColor = selectedOutline;
        outlineWidth = GLOBE_THEME.roi.selected.outlineWidth;
        pixelSize = 9.5;
      } else if (isShocked) {
        const sev = Math.min(1, Math.abs(shockDelta) / 40);
        color = Cesium.Color.fromCssColorString(
          sev > 0.45 ? GLOBE_THEME.roi.shockHighColor : GLOBE_THEME.roi.shockMedColor,
        );
        outlineColor = catBaseOutline;
        outlineWidth = 1.2;
        pixelSize = 5.5 + sev * 3.2;
      } else if (shockActive) {
        color = catColor.withAlpha(GLOBE_THEME.roi.dimmedAlpha);
        outlineWidth = 0.4;
        pixelSize = 2.6;
      } else if (isAlerted) {
        outlineColor = alertedOutline;
        outlineWidth = GLOBE_THEME.roi.alerted.outlineWidth;
        pixelSize = GLOBE_THEME.roi.alerted.pixelSize;
      } else if (focusActive && !inFocusChain && !isSelected && !isHovered) {
        color = catColor.withAlpha(GLOBE_THEME.roi.dimmedAlpha);
        outlineWidth = 0.4;
      }

      if (isHovered || (focusActive && isSelected)) {
        outlineColor = selectedOutline;
        outlineWidth = GLOBE_THEME.roi.selected.outlineWidth;
        pixelSize = Math.max(pixelSize, GLOBE_THEME.roi.selected.minPixelSize);
      } else if (isSelected) {
        outlineColor = selectedOutline.withAlpha(0.95);
        outlineWidth = 1.4;
        pixelSize = Math.max(pixelSize, 6.2);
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

      pointMetaRef.current.push({ p, pos });

      // Crisp dashed bbox frame ONLY when hovered or actively zoomed close onto selected ROI
      if ((isHovered || (isSelected && camAlt < 4_500_000)) && r.bbox?.length === 4) {
        const [w, s, e, n] = r.bbox;
        bboxDs.entities.add({
          id: `atlas_bbox:${r.roi_id}`,
          polyline: {
            positions: Cesium.Cartesian3.fromDegreesArray([w, s, e, s, e, n, w, n, w, s]),
            width: isSelected
              ? GLOBE_THEME.roi.bboxSelectedWidth
              : GLOBE_THEME.roi.bboxHoverWidth,
            material: new Cesium.PolylineDashMaterialProperty({
              color: Cesium.Color.fromCssColorString(
                isSelected ? GLOBE_THEME.roi.bboxSelectedColor : GLOBE_THEME.roi.bboxHoverColor,
              ).withAlpha(0.82),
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

  // 2b. Fast EllipsoidalOccluder sync on camera drag / moveEnd / morphComplete
  useEffect(() => {
    if (!Cesium || !viewer || viewer.isDestroyed()) return;

    const updateOcclusion = () => {
      if (viewer.isDestroyed()) return;
      const items = pointMetaRef.current;
      if (!items.length) return;
      const is3d = viewer.scene.mode === Cesium.SceneMode.SCENE3D;
      const camAlt = viewer.camera.positionCartographic?.height ?? 16_200_000;
      const depthDist = camAlt < 5_000 ? Number.POSITIVE_INFINITY : 0;
      if (!is3d) {
        for (const item of items) {
          item.p.show = true;
          item.p.disableDepthTestDistance = depthDist;
        }
        return;
      }
      const occluder = new Cesium.EllipsoidalOccluder(
        viewer.scene.globe.ellipsoid,
        viewer.camera.positionWC,
      );
      for (const item of items) {
        item.p.show = occluder.isPointVisible(item.pos);
        item.p.disableDepthTestDistance = depthDist;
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

  // 3. Render all 294 typed physically-routed arcs with trunk hierarchy & hover/shock cascade
  useEffect(() => {
    const arcDs = atlasArcDsRef.current;
    if (!Cesium || !viewer || viewer.isDestroyed() || !arcDs) return;

    arcDs.entities.removeAll();
    if (!showArcs || !atlas) {
      viewer.scene.requestRender();
      return;
    }

    const shockActive = Boolean(atlasShock);
    // Keep ALL 294 arcs glowing harmoniously on initial load (even with selectedRoiId populated for right card);
    // dim unrelated arcs ONLY when hovering a node, selecting Focused mode, or running a Shock wave.
    const isFocusDimmingActive =
      Boolean(hoveredRoiId) || (arcMode === "focused" && Boolean(focusGraph.focusId));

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

        if (arcMode === "focused" && focusGraph.focusId && !inFocusedChain && !shockActive) {
          continue;
        }

        const hasMaritimeWaypoints =
          edge.mode === "maritime" && Array.isArray(edge.waypoints) && edge.waypoints.length >= 2;
        const distKm = haversineKm(src.lat, src.lon, dst.lat, dst.lon);
        const isTrunk = hasMaritimeWaypoints || distKm > 3000;
        const wNorm = Math.max(0, Math.min(1, Number.isFinite(edge.weight) ? edge.weight : 0.5));

        let hex = resolveHarmonicArcColor(edge, src, dst, isTrunk, distKm);
        let alpha = isTrunk
          ? GLOBE_THEME.arcs.trunkAlphaMin +
            wNorm * (GLOBE_THEME.arcs.trunkAlphaMax - GLOBE_THEME.arcs.trunkAlphaMin)
          : GLOBE_THEME.arcs.regionalAlphaMin +
            wNorm * (GLOBE_THEME.arcs.regionalAlphaMax - GLOBE_THEME.arcs.regionalAlphaMin);
        let width = isTrunk
          ? GLOBE_THEME.arcs.trunkWidthBase + wNorm * GLOBE_THEME.arcs.trunkWidthScale
          : GLOBE_THEME.arcs.regionalWidthBase + wNorm * GLOBE_THEME.arcs.regionalWidthScale;

        if (shockActive) {
          if (shockFlow > 0.01) {
            hex =
              shockFlow > 0.25
                ? GLOBE_THEME.arcs.shockHighColor
                : GLOBE_THEME.arcs.shockMedColor;
            alpha = Math.min(0.96, 0.55 + shockFlow * 0.45);
            width = GLOBE_THEME.arcs.shockWidthBase + shockFlow * GLOBE_THEME.arcs.shockWidthScale;
          } else {
            alpha = alpha * GLOBE_THEME.arcs.dimmedMultiplier;
            width = GLOBE_THEME.arcs.dimmedWidth;
          }
        } else if (isFocusDimmingActive) {
          if (isUp) {
            hex = GLOBE_THEME.arcs.upstreamColor;
            alpha = GLOBE_THEME.arcs.focusAlpha;
            width = GLOBE_THEME.arcs.focusWidthBase + wNorm * GLOBE_THEME.arcs.focusWidthScale;
          } else if (isDn) {
            hex = GLOBE_THEME.arcs.downstreamColor;
            alpha = GLOBE_THEME.arcs.focusAlpha;
            width = GLOBE_THEME.arcs.focusWidthBase + wNorm * GLOBE_THEME.arcs.focusWidthScale;
          } else {
            alpha = alpha * GLOBE_THEME.arcs.dimmedMultiplier;
            width = GLOBE_THEME.arcs.dimmedWidth;
          }
        }

        const segments = hasMaritimeWaypoints
          ? buildWaypointArc(edge.waypoints!, 12_000)
          : buildGreatCircleArc(src.lat, src.lon, dst.lat, dst.lon, isTrunk ? 48 : 32);

        if (segments.length === 0) continue;
        const baseColor = Cesium.Color.fromCssColorString(hex).withAlpha(alpha);

        const useDash = (animateFlow || shockFlow > 0.05) && alpha > 0.15;
        const material = useDash
          ? new Cesium.PolylineDashMaterialProperty({
              color: baseColor,
              gapColor: baseColor.withAlpha(alpha * 0.2),
              dashLength:
                edge.mode === "maritime"
                  ? GLOBE_THEME.arcs.dashLengthMaritime
                  : GLOBE_THEME.arcs.dashLengthAir,
              dashPattern: 255,
            })
          : baseColor;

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
    hoveredRoiId,
    atlasShock,
    viewerReadyTick,
  ]);

  // 3b. Optional visual-only Corridor Mesh (nearest same-sector ROIs < 1,600 km, max 2 links per ROI)
  // Strictly isolated inside neton-corridor-mesh; NEVER added to atlas.edges or Leontief math.
  useEffect(() => {
    const meshDs = corridorMeshDsRef.current;
    if (!Cesium || !viewer || viewer.isDestroyed() || !meshDs) return;

    meshDs.entities.removeAll();
    if (!showCorridorMesh || !showAtlas || !atlas) {
      viewer.scene.requestRender();
      return;
    }

    const visibleRois = atlas.rois.filter((r) => visibleRoiSet.has(r.roi_id));
    const byCategory = new Map<AtlasCategory, AtlasRoi[]>();
    for (const r of visibleRois) {
      const list = byCategory.get(r.category) ?? [];
      list.push(r);
      byCategory.set(r.category, list);
    }

    const meshColor = Cesium.Color.fromCssColorString(GLOBE_THEME.arcs.meshColor).withAlpha(
      GLOBE_THEME.arcs.meshAlpha,
    );
    const addedPairs = new Set<string>();

    meshDs.entities.suspendEvents();
    try {
      for (const group of byCategory.values()) {
        for (let i = 0; i < group.length; i++) {
          const a = group[i];
          const candidates: Array<{ b: AtlasRoi; d: number }> = [];
          for (let j = 0; j < group.length; j++) {
            if (i === j) continue;
            const b = group[j];
            if (Math.abs(a.lat - b.lat) > 16) continue;
            const d = haversineKm(a.lat, a.lon, b.lat, b.lon);
            if (d > 0 && d < 1_600) {
              candidates.push({ b, d });
            }
          }
          candidates.sort((x, y) => x.d - y.d);
          for (const { b } of candidates.slice(0, 2)) {
            const pairKey = a.roi_id < b.roi_id ? `${a.roi_id}|${b.roi_id}` : `${b.roi_id}|${a.roi_id}`;
            if (addedPairs.has(pairKey)) continue;
            addedPairs.add(pairKey);

            const segments = buildGreatCircleArc(a.lat, a.lon, b.lat, b.lon, 14);
            segments.forEach((seg, si) => {
              const flat: number[] = [];
              for (const p of seg) flat.push(p.lon, p.lat, p.altMeters * 0.6);
              meshDs.entities.add({
                id: `mesh:${pairKey}:${si}`,
                polyline: {
                  positions: Cesium.Cartesian3.fromDegreesArrayHeights(flat),
                  width: GLOBE_THEME.arcs.meshWidth,
                  material: meshColor,
                  arcType: Cesium.ArcType.NONE,
                },
              });
            });
          }
        }
      }
    } finally {
      meshDs.entities.resumeEvents();
    }
    viewer.scene.requestRender();
  }, [Cesium, viewer, atlas, showAtlas, showCorridorMesh, visibleRoiSet, viewerReadyTick]);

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
        const seedColor = Cesium.Color.fromCssColorString(GLOBE_THEME.roi.shockSeedColor);
        for (const [mult, alpha] of [
          [1, 0.82],
          [2.1, 0.45],
          [3.4, 0.22],
        ] as const) {
          shockDs.entities.add({
            id: `atlas_shock_wave:${seed.roi_id}:${mult}`,
            position: Cesium.Cartesian3.fromDegrees(seed.lon, seed.lat, 1200),
            ellipse: {
              semiMajorAxis: 220_000 * mult,
              semiMinorAxis: 220_000 * mult,
              height: 1200,
              fill: mult === 1,
              material: seedColor.withAlpha(0.11),
              outline: true,
              outlineColor: seedColor.withAlpha(alpha),
              outlineWidth: mult === 1 ? 1.9 : 1.1,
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
        const ringHex =
          hit.hop === 1
            ? GLOBE_THEME.roi.shockHighColor
            : GLOBE_THEME.roi.shockMedColor;
        shockDs.entities.add({
          id: `atlas_shock_hit:${hit.roiId}`,
          position: Cesium.Cartesian3.fromDegrees(r.lon, r.lat, 1100),
          ellipse: {
            semiMajorAxis: radius,
            semiMinorAxis: radius,
            height: 1100,
            material: Cesium.Color.fromCssColorString(ringHex).withAlpha(0.06 + mag * 0.1),
            outline: true,
            outlineColor: Cesium.Color.fromCssColorString(ringHex).withAlpha(0.72),
            outlineWidth: hit.hop === 1 ? 1.5 : 1.0,
          },
        });
      }
    } finally {
      shockDs.entities.resumeEvents();
    }
    viewer.scene.requestRender();
  }, [Cesium, viewer, atlasShock, atlas, roiById, viewerReadyTick]);

  // 5. TeleGeography Submarine Fiber Optic Cables (735 real cables)
  useEffect(() => {
    const subseaDs = subseaDsRef.current;
    if (!Cesium || !viewer || viewer.isDestroyed() || !subseaDs) return;

    subseaDs.entities.removeAll();
    if (!showSubsea || !subsea?.features?.length) {
      viewer.scene.requestRender();
      return;
    }

    const cableColor = Cesium.Color.fromCssColorString(GLOBE_THEME.subsea.color).withAlpha(
      GLOBE_THEME.subsea.alpha,
    );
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
          if (prevLon !== null && Math.abs(lon - prevLon) > 180) {
            if (flat.length >= 4) {
              const segId = `${id}:am_${segCounter++}`;
              if (!subseaDs.entities.getById(segId)) {
                subseaDs.entities.add({
                  id: segId,
                  polyline: {
                    positions: Cesium.Cartesian3.fromDegreesArray(flat),
                    width: GLOBE_THEME.subsea.width,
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
              width: GLOBE_THEME.subsea.width,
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

    const hazardOutline = Cesium.Color.fromCssColorString(GLOBE_THEME.hazards.outlineColor);
    hazardDs.entities.suspendEvents();
    try {
      for (const ev of hazards.events) {
        if (ev.source === "usgs") {
          const mag = ev.magnitude ?? 4.0;
          const isMajor = mag >= 5.5;
          const colorHex = isMajor
            ? GLOBE_THEME.hazards.usgsMajor
            : mag >= 4.8
              ? GLOBE_THEME.hazards.usgsMid
              : GLOBE_THEME.hazards.usgsMinor;
          const c = Cesium.Color.fromCssColorString(colorHex);
          const radiusM = Math.max(45_000, Math.pow(1.85, mag - 3.0) * 58_000);

          hazardDs.entities.add({
            id: `hazard:${ev.event_id}`,
            position: Cesium.Cartesian3.fromDegrees(ev.lon, ev.lat, 0),
            point: {
              pixelSize: isMajor
                ? GLOBE_THEME.hazards.majorPixelSize
                : GLOBE_THEME.hazards.minorPixelSize,
              color: c,
              outlineColor: hazardOutline,
              outlineWidth: 1.0,
              disableDepthTestDistance: 0,
            },
            ellipse: {
              semiMajorAxis: radiusM,
              semiMinorAxis: radiusM,
              height: 0,
              material: c.withAlpha(
                isMajor ? GLOBE_THEME.hazards.majorFillAlpha : GLOBE_THEME.hazards.minorFillAlpha,
              ),
              outline: true,
              outlineColor: c.withAlpha(
                isMajor
                  ? GLOBE_THEME.hazards.majorOutlineAlpha
                  : GLOBE_THEME.hazards.minorOutlineAlpha,
              ),
              outlineWidth: isMajor ? 1.2 : 0.85,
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
                outlineColor: c.withAlpha(GLOBE_THEME.hazards.outerRingAlpha),
                outlineWidth: 0.85,
              },
            });
          }
        } else {
          const isFire = ev.kind === "wildfires";
          const isVolc = ev.kind === "volcanoes";
          const colorHex = isVolc
            ? GLOBE_THEME.hazards.eonetVolcano
            : isFire
              ? GLOBE_THEME.hazards.eonetFire
              : GLOBE_THEME.hazards.eonetOther;
          const c = Cesium.Color.fromCssColorString(colorHex);
          hazardDs.entities.add({
            id: `hazard:${ev.event_id}`,
            position: Cesium.Cartesian3.fromDegrees(ev.lon, ev.lat, 0),
            point: {
              pixelSize: GLOBE_THEME.hazards.minorPixelSize + 0.6,
              color: c,
              outlineColor: hazardOutline,
              outlineWidth: 1.0,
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
        data[idx] = 5;
        data[idx + 1] = 9;
        data[idx + 2] = 17;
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
