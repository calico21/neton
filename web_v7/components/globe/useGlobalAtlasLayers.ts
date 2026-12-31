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
import { compactRoiMapLabel, GLOBE_THEME } from "./globe_theme";
import { buildGreatCircleArc, buildWaypointArc } from "./orbital_math";

interface RoiPointMeta {
  p: CesiumTypes.PointPrimitive;
  l: CesiumTypes.Label;
  pos: CesiumTypes.Cartesian3;
  priority: number;
  text: string;
  labelAccepted: boolean;
}

interface LabelBox {
  left: number;
  right: number;
  top: number;
  bottom: number;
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
  const pointMetaRef = useRef<RoiPointMeta[]>([]);
  const declutterFnRef = useRef<(() => void) | null>(null);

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

    const catBaseOutline = Cesium.Color.fromCssColorString(GLOBE_THEME.roi.activeChip.outlineColor);
    const atlasOutline = Cesium.Color.fromCssColorString(GLOBE_THEME.roi.atlas.outlineColor);
    const selectedOutline = Cesium.Color.fromCssColorString(GLOBE_THEME.roi.selected.outlineColor);
    const alertedOutline = Cesium.Color.fromCssColorString(GLOBE_THEME.roi.alerted.outlineColor);
    const labelOutline = Cesium.Color.fromCssColorString(GLOBE_THEME.labels.outlineColor);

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
        ? catColor
        : catColor.withAlpha(GLOBE_THEME.roi.atlas.alpha);
      let outlineColor = isActiveChip ? catBaseOutline : atlasOutline;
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
        pixelSize = 10.5;
      } else if (isShocked) {
        const sev = Math.min(1, Math.abs(shockDelta) / 40);
        color = Cesium.Color.fromCssColorString(
          sev > 0.45 ? GLOBE_THEME.roi.shockHighColor : GLOBE_THEME.roi.shockMedColor,
        );
        outlineColor = catBaseOutline;
        outlineWidth = 1.6;
        pixelSize = 6.2 + sev * 3.8;
      } else if (shockActive) {
        color = catColor.withAlpha(GLOBE_THEME.roi.dimmedAlpha);
        outlineWidth = 0.6;
        pixelSize = 3.4;
      } else if (isAlerted) {
        outlineColor = alertedOutline;
        outlineWidth = GLOBE_THEME.roi.alerted.outlineWidth;
        pixelSize = GLOBE_THEME.roi.alerted.pixelSize;
      } else if (focusActive && !inFocusChain && !isSelected && !isHovered) {
        color = catColor.withAlpha(GLOBE_THEME.roi.dimmedAlpha);
        outlineWidth = 0.6;
      }

      if (isSelected || isHovered) {
        outlineColor = selectedOutline;
        outlineWidth = GLOBE_THEME.roi.selected.outlineWidth;
        pixelSize = Math.max(pixelSize, GLOBE_THEME.roi.selected.minPixelSize);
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

      const baseName = isSelected ? r.name : compactRoiMapLabel(r.name);
      const labelText = isShocked
        ? `${baseName} ${shockDelta > 0 ? "+" : ""}${shockDelta}%`
        : baseName;

      // Priority: selected > hovered > shockSeed > shocked > alerted > ACTIVE_CHIP > importance desc
      const priority = isSelected
        ? 1000
        : isHovered
          ? 900
          : isShockSeed
            ? 800
            : isShocked
              ? 700 + Math.min(50, Math.abs(shockDelta))
              : isAlerted
                ? 600
                : isActiveChip
                  ? 400 + r.importance * 10
                  : (focusActive && inFocusChain ? 250 : 100) + r.importance * 10;

      const l = labels.add({
        position: pos,
        text: labelText,
        font:
          isSelected || isHovered || isShockSeed
            ? GLOBE_THEME.labels.fontSelected
            : isActiveChip
              ? GLOBE_THEME.labels.fontActive
              : GLOBE_THEME.labels.fontAtlas,
        fillColor:
          isSelected || isHovered || isShockSeed
            ? Cesium.Color.fromCssColorString(GLOBE_THEME.labels.fillPrimary)
            : isShocked
              ? Cesium.Color.fromCssColorString(GLOBE_THEME.labels.fillShock)
              : Cesium.Color.fromCssColorString(GLOBE_THEME.labels.fillDefault).withAlpha(
                  focusActive && !inFocusChain ? 0.18 : 0.94,
                ),
        outlineColor: labelOutline,
        outlineWidth: GLOBE_THEME.labels.outlineWidth,
        style: Cesium.LabelStyle.FILL_AND_OUTLINE,
        pixelOffset: new Cesium.Cartesian2(0, GLOBE_THEME.labels.pixelOffsetY),
        horizontalOrigin: Cesium.HorizontalOrigin.CENTER,
        verticalOrigin: Cesium.VerticalOrigin.BOTTOM,
        id: `roi:${r.roi_id}`,
        disableDepthTestDistance: depthDist,
        show: false,
      });

      pointMetaRef.current.push({ p, l, pos, priority, text: labelText, labelAccepted: false });

      // Selected or hovered bbox frame ONLY (keeps global view ultra crisp)
      if ((isSelected || isHovered) && r.bbox?.length === 4) {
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
              ).withAlpha(0.85),
              dashLength: 10,
            }),
            clampToGround: true,
          },
        });
      }
    }

    declutterFnRef.current?.();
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

  // 2b. Fast EllipsoidalOccluder sync on camera drag + greedy AABB label declutter on moveEnd / morphComplete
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
          item.l.show = item.labelAccepted;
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
        item.l.show = vis && item.labelAccepted;
        item.p.disableDepthTestDistance = depthDist;
        item.l.disableDepthTestDistance = depthDist;
      }
    };

    const declutterLabels = () => {
      if (viewer.isDestroyed()) return;
      const items = pointMetaRef.current;
      if (!items.length) return;

      const is3d = viewer.scene.mode === Cesium.SceneMode.SCENE3D;
      const camAlt = viewer.camera.positionCartographic?.height ?? 15_000_000;
      const depthDist = camAlt < 5_000 ? Number.POSITIVE_INFINITY : 0;
      const occluder = is3d
        ? new Cesium.EllipsoidalOccluder(viewer.scene.globe.ellipsoid, viewer.camera.positionWC)
        : null;

      const budget =
        camAlt > 10_000_000
          ? GLOBE_THEME.labels.maxGlobal
          : camAlt > 3_000_000
            ? GLOBE_THEME.labels.maxRegional
            : GLOBE_THEME.labels.maxLocal;

      const canvasW = viewer.scene.canvas.clientWidth || 1280;
      const canvasH = viewer.scene.canvas.clientHeight || 720;

      const candidates: Array<{ item: RoiPointMeta; box: LabelBox }> = [];
      for (const item of items) {
        item.labelAccepted = false;
        const vis = occluder ? occluder.isPointVisible(item.pos) : true;
        item.p.show = vis;
        item.p.disableDepthTestDistance = depthDist;
        item.l.disableDepthTestDistance = depthDist;
        item.l.show = false;
        if (!vis) continue;

        const winPos = Cesium.SceneTransforms.worldToWindowCoordinates(viewer.scene, item.pos);
        if (!winPos || !Number.isFinite(winPos.x) || !Number.isFinite(winPos.y)) continue;

        const w = item.text.length * 7.2 + GLOBE_THEME.labels.padX * 2;
        const h = 16 + GLOBE_THEME.labels.padY * 2;
        const left = winPos.x - w / 2;
        const right = winPos.x + w / 2;
        const bottom = winPos.y + GLOBE_THEME.labels.pixelOffsetY;
        const top = bottom - h;

        // Avoid floating toolbar (top < 54), attribution/readout (bottom > canvasH - 76), and side edges
        if (left < 8 || right > canvasW - 8 || top < 54 || bottom > canvasH - 76) continue;

        candidates.push({ item, box: { left, right, top, bottom } });
      }

      candidates.sort((a, b) => b.item.priority - a.item.priority);

      const accepted: LabelBox[] = [];
      for (const cand of candidates) {
        if (accepted.length >= budget) break;
        const b = cand.box;
        let overlaps = false;
        for (let i = 0; i < accepted.length; i++) {
          const a = accepted[i];
          if (!(b.right <= a.left || b.left >= a.right || b.bottom <= a.top || b.top >= a.bottom)) {
            overlaps = true;
            break;
          }
        }
        if (overlaps) continue;
        accepted.push(b);
        cand.item.labelAccepted = true;
        cand.item.l.show = true;
      }

      viewer.scene.requestRender();
    };

    declutterFnRef.current = declutterLabels;
    declutterLabels();

    viewer.camera.changed.addEventListener(updateOcclusion);
    viewer.camera.moveEnd.addEventListener(declutterLabels);
    viewer.scene.morphComplete.addEventListener(declutterLabels);
    return () => {
      declutterFnRef.current = null;
      if (!viewer.isDestroyed()) {
        viewer.camera.changed.removeEventListener(updateOcclusion);
        viewer.camera.moveEnd.removeEventListener(declutterLabels);
        viewer.scene.morphComplete.removeEventListener(declutterLabels);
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
        let hex: string = GLOBE_THEME.channels[edge.channel] ?? chMeta.color;
        let alpha: number = GLOBE_THEME.arcs.restAlpha;
        let width: number = GLOBE_THEME.arcs.restWidthBase + edge.weight * GLOBE_THEME.arcs.restWidthScale;

        if (shockActive) {
          if (shockFlow > 0.01) {
            hex =
              shockFlow > 0.25
                ? GLOBE_THEME.arcs.shockHighColor
                : GLOBE_THEME.arcs.shockMedColor;
            alpha = Math.min(0.95, 0.55 + shockFlow * 0.45);
            width = GLOBE_THEME.arcs.shockWidthBase + shockFlow * GLOBE_THEME.arcs.shockWidthScale;
          } else {
            alpha = GLOBE_THEME.arcs.dimmedAlpha;
            width = GLOBE_THEME.arcs.dimmedWidth;
          }
        } else if (hasFilterFocus) {
          if (isUp) {
            hex = GLOBE_THEME.arcs.upstreamColor;
            alpha = GLOBE_THEME.arcs.focusAlpha;
            width = GLOBE_THEME.arcs.focusWidthBase + edge.weight * GLOBE_THEME.arcs.focusWidthScale;
          } else if (isDn) {
            hex = GLOBE_THEME.arcs.downstreamColor;
            alpha = GLOBE_THEME.arcs.focusAlpha;
            width = GLOBE_THEME.arcs.focusWidthBase + edge.weight * GLOBE_THEME.arcs.focusWidthScale;
          } else {
            alpha = GLOBE_THEME.arcs.dimmedAlpha;
            width = GLOBE_THEME.arcs.dimmedWidth;
          }
        }

        const segments =
          edge.mode === "maritime" && Array.isArray(edge.waypoints) && edge.waypoints.length >= 2
            ? buildWaypointArc(edge.waypoints, 18_000)
            : buildGreatCircleArc(src.lat, src.lon, dst.lat, dst.lon, 28);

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

  // 5. TeleGeography Submarine Fiber Optic Cables (735 real cables, key `K`)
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
          // Break at antimeridian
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
          // NASA EONET natural event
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
