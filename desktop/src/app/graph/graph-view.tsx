'use client';

/**
 * 云团图谱视图（三维）：SVG 渲染 + 物理循环 + 旋转/缩放/平移/拖拽。
 *
 * 链首层在上、链尾层在下，两层之间是 H→T 边，像莲藕一样。
 * 物理位置不经过 React state（每帧 set 会卡），而是直接写进 <g> 的 transform。
 * 三维投影每帧重算，节点按深度排序后绘制，远的先画。
 */

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  Crosshair,
  Maximize,
  Minus,
  Pin,
  PinOff,
  Plus,
  RotateCcw,
  Rotate3d,
  ZoomIn,
} from 'lucide-react';
import type { ChainData } from '@/lib/chain-types';
import {
  cloudNodeColor,
  type CloudBox,
  type CloudLayout,
  type CloudNode,
} from './graph-cloud';
import {
  GraphPhysics,
  type EdgeInput,
  type PhysicsParams,
  type SimNode,
} from './graph-physics';
import { CROSS_GRAVITY_COLOR, GRAVITY_COLOR, TAIL_COLOR } from './graph-layout';
import { DEFAULT_CAMERA, project, unprojectAtDepth, type Camera } from './graph-camera';

const HT_COLOR = '#4a5568';
const PULSE_COLOR = '#ff5ea8';

export interface CloudViewProps {
  data: ChainData;
  layout: CloudLayout;
  layers: EdgeInput;
  params: PhysicsParams;
  showLabels: boolean;
  selected: string | null;
  hovered: string | null;
  onSelect: (id: string | null) => void;
  onHover: (id: string | null) => void;
  onFocusCloud?: (cloud: string) => void;
  running: boolean;
  onRunningChange: (running: boolean) => void;
  /** 是否显示链首层 */
  showHeads: boolean;
  /** 是否显示链尾层 */
  showTails: boolean;
}

const MIN_ZOOM = 0.15;
const MAX_ZOOM = 8;
/** 视野内节点数不超过这个值时自动显示名称 */
const LABEL_VISIBLE_LIMIT = 100;
/**
 * 节点半径随缩放的指数：1 = 纯物理视差（半径 ∝ zoom）。
 * 取 0.6 让拉近时明显变大、拉远时温和变小，极端缩放下也不会消失或糊屏。
 */
const RADIUS_ZOOM_EXP = 0.6;

export function CloudGraphView({
  data,
  layout,
  layers,
  params,
  showLabels,
  selected,
  hovered,
  onSelect,
  onHover,
  onFocusCloud,
  running,
  onRunningChange,
  showHeads,
  showTails,
}: CloudViewProps) {
  const svgRef = useRef<SVGSVGElement | null>(null);
  const physicsRef = useRef<GraphPhysics | null>(null);
  const camRef = useRef<Camera>({ ...DEFAULT_CAMERA });
  const dragRef = useRef<{
    id: string;
    z: number;
    /** 按下时鼠标位置与节点中心的差：拖拽时保持这个偏移，节点不会跳到鼠标下 */
    offsetX: number;
    offsetY: number;
    lastX: number;
    lastY: number;
    moved: boolean;
  } | null>(null);
  /** 拖拽中：物理循环暂停，由指针事件直接驱动位置，避免和物理积分打架 */
  const draggingRef = useRef(false);
  const panRef = useRef<{ x: number; y: number; panX: number; panY: number } | null>(null);
  const rotateRef = useRef<{ x: number; y: number; yaw: number; pitch: number } | null>(null);

  const [cam, setCam] = useState<Camera>({ ...DEFAULT_CAMERA });
  const [zoomPct, setZoomPct] = useState(100);
  /** 视野内节点数：放大到只剩少量节点时显示名称 */
  const [visibleCount, setVisibleCount] = useState(Infinity);
  const labelsOn = showLabels || visibleCount <= LABEL_VISIBLE_LIMIT;
  const [settled, setSettled] = useState(false);
  const [pinnedIds, setPinnedIds] = useState<Set<string>>(new Set());
  const [engineVersion, setEngineVersion] = useState(0);

  const nodeEls = useRef(new Map<string, SVGGElement>());
  const circleEls = useRef(new Map<string, SVGCircleElement>());
  const labelEls = useRef(new Map<string, SVGTextElement>());
  const labelCheckRef = useRef(0);
  const edgeEls = useRef(new Map<string, SVGLineElement>());
  const boxEls = useRef(new Map<string, SVGGElement>());

  /** 视图中心：世界坐标原点投影到画布中心 */
  const cx = layout.width / 2;
  const cy = layout.height / 2;

  const nodeColor = useMemo(() => {
    const map = new Map<string, string>();
    for (const n of layout.nodes) map.set(n.id, cloudNodeColor(n, layout.boxes));
    return map;
  }, [layout]);

  // 邻接表：悬停时只查一次索引，不遍历全部边（7000+ 条）
  const adjacency = useMemo(() => {
    const map = new Map<string, Set<string>>();
    const link = (a: string, b: string) => {
      let set = map.get(a);
      if (!set) {
        set = new Set();
        map.set(a, set);
      }
      set.add(b);
    };
    for (const e of data.edges) {
      link(e.headId, e.tailId);
      link(e.tailId, e.headId);
    }
    for (const g of data.gravity) {
      link(g.aId, g.bId);
      link(g.bId, g.aId);
    }
    for (const g of data.crossGravity) {
      link(g.aId, g.bId);
      link(g.bId, g.aId);
    }
    for (const p of data.pulseLines) {
      link(p.aId, p.bId);
      link(p.bId, p.aId);
    }
    return map;
  }, [data]);

  const focus = useMemo(() => {
    const id = hovered ?? selected;
    if (!id) return null;
    const neighbors = new Set<string>([id]);
    for (const n of adjacency.get(id) ?? []) neighbors.add(n);
    return neighbors;
  }, [hovered, selected, adjacency]);

  // ── 物理引擎 ────────────────────────────────────────────────────────
  useEffect(() => {
    const physics = new GraphPhysics(layout, data, layers, params);
    physicsRef.current = physics;
    setSettled(false);
    setEngineVersion((v) => v + 1);
    applyPositions(physics.nodes);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [layout]);

  useEffect(() => {
    physicsRef.current?.setLayers(data, layers);
    setEngineVersion((v) => v + 1);
  }, [data, layers]);

  useEffect(() => {
    physicsRef.current?.setParams(params);
  }, [params]);

  /** 把物理位置投影到屏幕并写进 SVG 属性 */
  const applyPositions = useCallback(
    (simNodes: SimNode[]) => {
      const camNow = camRef.current;
      const physics = physicsRef.current;
      if (!physics) return;

      // 节点：投影 + 深度排序（用 z-index 属性控制层叠）。
      // 半径随缩放变化（视差）：拉近时节点占视图面积变大，拉远时适当变小。
      // 用 zoom^RADIUS_ZOOM_EXP 而不是纯线性，缩小到很远时节点不会消失成点。
      // 深度只影响透明度，不再影响大小，避免近处节点变成大圆盘。
      // 视野范围（世界坐标）：用来数视野内节点，决定是否显示名称。
      // 只做近似（忽略旋转/俯角对包围盒的拉伸），只用来判断阈值，够用。
      const viewHalfW = cx / camNow.zoom;
      const viewHalfH = cy / camNow.zoom;
      const viewCx = cx - camNow.panX / camNow.zoom;
      const viewCy = cy - camNow.panY / camNow.zoom;
      // 屏幕像素 → 世界单位（用于标签字号和间距）
      const radiusScale = Math.pow(camNow.zoom, RADIUS_ZOOM_EXP);
      // 标签字号反着来：拉近时标签不跟着放大，免得糊满屏幕
      const fontScale = 1 / camNow.zoom;
      let inView = 0;
      for (const n of simNodes) {
        const el = nodeEls.current.get(n.id);
        if (!el) continue;
        const p = project(n.x, n.y, n.z, camNow, cx, cy);
        if (
          Math.abs(p.sx - viewCx) < viewHalfW &&
          Math.abs(p.sy - viewCy) < viewHalfH
        ) {
          inView += 1;
        }
        el.setAttribute('transform', `translate(${p.sx.toFixed(1)},${p.sy.toFixed(1)})`);
        // 深度决定透明度：越远越淡
        const depthNorm = Math.max(0, Math.min(1, (p.depth + 600) / 1200));
        el.setAttribute('opacity', (0.45 + depthNorm * 0.55).toFixed(2));
        const circle = circleEls.current.get(n.id);
        if (circle) {
          circle.setAttribute('r', (n.r * radiusScale).toFixed(2));
        }
        const text = labelEls.current.get(n.id);
        if (text) text.setAttribute('font-size', (10 * fontScale).toFixed(2));
      }
      // 只在跨越阈值时更新 state，避免每帧触发 React 重渲染
      const now = performance.now();
      if (now - labelCheckRef.current > 200) {
        labelCheckRef.current = now;
        setVisibleCount((prev) => {
          const crossed =
            (prev > LABEL_VISIBLE_LIMIT) !== (inView > LABEL_VISIBLE_LIMIT);
          return crossed ? inView : prev;
        });
      }

      // 边：两端投影后画直线
      for (const e of physics.edges) {
        const a = physics.nodes[e.a];
        const b = physics.nodes[e.b];
        const key = `${e.a}-${e.b}-${e.kind}`;
        const el = edgeEls.current.get(key);
        if (!el) continue;
        const pa = project(a.x, a.y, a.z, camNow, cx, cy);
        const pb = project(b.x, b.y, b.z, camNow, cx, cy);
        el.setAttribute('x1', pa.sx.toFixed(1));
        el.setAttribute('y1', pa.sy.toFixed(1));
        el.setAttribute('x2', pb.sx.toFixed(1));
        el.setAttribute('y2', pb.sy.toFixed(1));
      }

      // 云团框：两层各一个椭圆，按成员投影包围盒更新
      const bounds = new Map<string, { x1: number; y1: number; x2: number; y2: number }>();
      for (const n of simNodes) {
        const isHead = n.layerZ > 0;
        if (isHead ? !showHeads : !showTails) continue;
        const layerKey = `${n.cloud}::${isHead ? 'head' : 'tail'}`;
        const p = project(n.x, n.y, n.z, camNow, cx, cy);
        const b = bounds.get(layerKey) ?? { x1: Infinity, y1: Infinity, x2: -Infinity, y2: -Infinity };
        const pad = n.r + 16;
        b.x1 = Math.min(b.x1, p.sx - pad);
        b.y1 = Math.min(b.y1, p.sy - pad);
        b.x2 = Math.max(b.x2, p.sx + pad);
        b.y2 = Math.max(b.y2, p.sy + pad);
        bounds.set(layerKey, b);
      }
      // 云团框：两层各一个椭圆，按成员投影包围盒更新。
      // 没有成员的层要把椭圆藏起来，否则会残留上一帧的位置。
      for (const [key, g] of boxEls.current) {
        const b = bounds.get(key);
        const ellipse = g.firstElementChild as SVGElement | null;
        const label = g.lastElementChild as SVGElement | null;
        if (!b) {
          if (ellipse) ellipse.setAttribute('visibility', 'hidden');
          if (label) label.setAttribute('visibility', 'hidden');
          continue;
        }
        if (ellipse) {
          ellipse.setAttribute('visibility', 'visible');
          ellipse.setAttribute('cx', ((b.x1 + b.x2) / 2).toFixed(1));
          ellipse.setAttribute('cy', ((b.y1 + b.y2) / 2).toFixed(1));
          ellipse.setAttribute('rx', ((b.x2 - b.x1) / 2).toFixed(1));
          ellipse.setAttribute('ry', ((b.y2 - b.y1) / 2).toFixed(1));
        }
        if (label) {
          label.setAttribute('visibility', 'visible');
          label.setAttribute('x', (b.x1 + 8).toFixed(1));
          label.setAttribute('y', (b.y1 + 14).toFixed(1));
        }
      }
    },
    [cx, cy, showHeads, showTails]
  );

  // ── 渲染循环：物理步进 + 投影写 DOM 合并到同一个 rAF ────────────────
  // 物理在跑时每帧都投影；物理停下后（收敛 / 暂停 / 拖拽中）只在
  // 相机或节点位置变化时投影一次，空闲时完全不占 CPU。
  const dirtyRef = useRef(true);
  const markDirty = useCallback(() => {
    dirtyRef.current = true;
  }, []);

  useEffect(() => {
    let frame = 0;
    let raf: number | null = null;
    const tick = () => {
      raf = null;
      const physics = physicsRef.current;
      if (!physics) return;
      let moved = false;
      if (running && !draggingRef.current) {
        const speed = physics.step();
        frame += 1;
        moved = true;
        if ((speed < 0.15 && frame > 60) || frame > 1500) {
          setSettled(true);
          onRunningChange(false);
        }
      }
      if (moved || dirtyRef.current) {
        dirtyRef.current = false;
        applyPositions(physics.nodes);
      }
      raf = requestAnimationFrame(tick);
    };
    raf = requestAnimationFrame(tick);
    return () => {
      if (raf !== null) cancelAnimationFrame(raf);
    };
  }, [running, applyPositions, onRunningChange]);

  // 相机变化时重投影（拖拽/滚轮期间每帧一次，不经过 React 渲染）
  useEffect(() => {
    camRef.current = cam;
    // 缩放比例只在缩放变化时更新，平移不触发重渲染
    setZoomPct((prev) => {
      const next = Math.round(cam.zoom * 100);
      return prev === next ? prev : next;
    });
  }, [cam, markDirty]);

  useEffect(() => {
    markDirty();
  }, [showHeads, showTails, markDirty]);

  // ── 相机操作 ────────────────────────────────────────────────────────
  const setCamera = useCallback((next: Partial<Camera>) => {
    camRef.current = { ...camRef.current, ...next };
    markDirty();
    setCam(camRef.current);
  }, [markDirty]);

  const zoomAt = useCallback(
    (factor: number) => {
      const zoom = Math.min(MAX_ZOOM, Math.max(MIN_ZOOM, camRef.current.zoom * factor));
      setCamera({ zoom });
    },
    [setCamera]
  );

  // 滚轮只缩放，不滚动页面。React 的 onWheel 是 passive 的，
  // preventDefault 不生效，所以必须在原生监听里挂 { passive: false }。
  useEffect(() => {
    const svg = svgRef.current;
    if (!svg) return;
    const handler = (event: WheelEvent) => {
      event.preventDefault();
      const factor = Math.exp(-event.deltaY * 0.0015);
      zoomAt(factor);
    };
    svg.addEventListener('wheel', handler, { passive: false });
    return () => svg.removeEventListener('wheel', handler);
  }, [zoomAt]);

  const fitView = useCallback(() => {
    const physics = physicsRef.current;
    if (!physics || physics.nodes.length === 0) return;
    const camNow = camRef.current;
    let x1 = Infinity;
    let y1 = Infinity;
    let x2 = -Infinity;
    let y2 = -Infinity;
    for (const n of physics.nodes) {
      const p = project(n.x, n.y, n.z, { ...camNow, zoom: 1, panX: 0, panY: 0 }, cx, cy);
      x1 = Math.min(x1, p.sx);
      y1 = Math.min(y1, p.sy);
      x2 = Math.max(x2, p.sx);
      y2 = Math.max(y2, p.sy);
    }
    const pad = 70;
    const zoom = Math.min(
      MAX_ZOOM,
      Math.max(MIN_ZOOM, Math.min(layout.width / (x2 - x1 + pad * 2), layout.height / (y2 - y1 + pad * 2)))
    );
    setCamera({
      zoom,
      panX: layout.width / 2 - ((x1 + x2) / 2) * zoom,
      panY: layout.height / 2 - ((y1 + y2) / 2) * zoom,
    });
  }, [cx, cy, layout.width, layout.height, setCamera]);

  const focusCloud = useCallback(
    (cloud: string) => {
      const physics = physicsRef.current;
      if (!physics) return;
      const members = physics.nodes.filter((n) => n.cloud === cloud);
      if (members.length === 0) return;
      const camNow = camRef.current;
      let x1 = Infinity;
      let y1 = Infinity;
      let x2 = -Infinity;
      let y2 = -Infinity;
      for (const n of members) {
        const p = project(n.x, n.y, n.z, { ...camNow, zoom: 1, panX: 0, panY: 0 }, cx, cy);
        x1 = Math.min(x1, p.sx);
        y1 = Math.min(y1, p.sy);
        x2 = Math.max(x2, p.sx);
        y2 = Math.max(y2, p.sy);
      }
      const pad = 50;
      const zoom = Math.min(
        MAX_ZOOM,
        Math.max(MIN_ZOOM, Math.min(layout.width / (x2 - x1 + pad * 2), layout.height / (y2 - y1 + pad * 2)))
      );
      setCamera({
        zoom,
        panX: layout.width / 2 - ((x1 + x2) / 2) * zoom,
        panY: layout.height / 2 - ((y1 + y2) / 2) * zoom,
      });
      onFocusCloud?.(cloud);
    },
    [cx, cy, layout.width, layout.height, setCamera, onFocusCloud]
  );

  useEffect(() => {
    const id = window.setTimeout(fitView, 80);
    return () => window.clearTimeout(id);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [layout]);

  // ── 拖拽 / 旋转 / 平移 ─────────────────────────────────────────────
  const onNodePointerDown = useCallback(
    (event: React.PointerEvent<SVGGElement>, id: string) => {
      if (event.button !== 0) return;
      event.stopPropagation();
      const svg = svgRef.current;
      const node = physicsRef.current?.nodes.find((n) => n.id === id);
      if (!svg || !node) return;
      const rect = svg.getBoundingClientRect();
      const sx = ((event.clientX - rect.left) / rect.width) * layout.width;
      const sy = ((event.clientY - rect.top) / rect.height) * layout.height;
      // 在节点自己那一层（z）的平面上反投影，鼠标和节点才不会错位
      const p = unprojectAtDepth(sx, sy, node.z, camRef.current, cx, cy);
      dragRef.current = {
        id,
        z: node.z,
        offsetX: node.x - p.x,
        offsetY: node.y - p.y,
        lastX: p.x,
        lastY: p.y,
        moved: false,
      };
      draggingRef.current = true;
      svg.setPointerCapture?.(event.pointerId);
    },
    [cx, cy, layout.width, layout.height]
  );

  const onPointerMove = useCallback(
    (event: React.PointerEvent<SVGSVGElement>) => {
      const svg = svgRef.current;
      if (!svg) return;
      const drag = dragRef.current;
      if (drag) {
        const rect = svg.getBoundingClientRect();
        const sx = ((event.clientX - rect.left) / rect.width) * layout.width;
        const sy = ((event.clientY - rect.top) / rect.height) * layout.height;
        const p = unprojectAtDepth(sx, sy, drag.z, camRef.current, cx, cy);
        if (Math.hypot(p.x - drag.lastX, p.y - drag.lastY) > 0.5) drag.moved = true;
        drag.lastX = p.x;
        drag.lastY = p.y;
        physicsRef.current?.drag(drag.id, p.x + drag.offsetX, p.y + drag.offsetY, drag.z);
        markDirty();
        return;
      }
      const rotate = rotateRef.current;
      if (rotate) {
        const dx = event.clientX - rotate.x;
        const dy = event.clientY - rotate.y;
        setCamera({
          yaw: rotate.yaw + dx * 0.008,
          pitch: Math.max(0.05, Math.min(1.5, rotate.pitch + dy * 0.006)),
        });
        return;
      }
      const pan = panRef.current;
      if (pan) {
        const rect = svg.getBoundingClientRect();
        const dx = ((event.clientX - pan.x) / rect.width) * layout.width;
        const dy = ((event.clientY - pan.y) / rect.height) * layout.height;
        setCamera({ panX: pan.panX + dx, panY: pan.panY + dy });
      }
    },
    [cx, cy, layout.width, layout.height, markDirty, setCamera]
  );

  const onPointerUp = useCallback((event: React.PointerEvent<SVGSVGElement>) => {
    const svg = svgRef.current;
    if (svg?.hasPointerCapture?.(event.pointerId)) {
      svg.releasePointerCapture(event.pointerId);
    }
    const drag = dragRef.current;
    if (drag) {
      onHover(null);
      if (drag.moved) {
        setPinnedIds((prev) => new Set(prev).add(drag.id));
        const n = physicsRef.current?.nodes.find((x) => x.id === drag.id);
        if (n) n.pinned = true;
        // 拖完之后让物理重新收敛，邻居跟着让位
        onRunningChange(true);
      } else {
        onSelect(drag.id === selected ? null : drag.id);
      }
      physicsRef.current?.release(drag.id);
    }
    draggingRef.current = false;
    dragRef.current = null;
    panRef.current = null;
    rotateRef.current = null;
  }, [onSelect, selected, onRunningChange, onHover]);

  const onBackgroundPointerDown = useCallback(
    (event: React.PointerEvent<SVGSVGElement>) => {
      if (event.button === 2 || event.shiftKey) {
        // 右键或 Shift+拖拽 = 旋转
        rotateRef.current = {
          x: event.clientX,
          y: event.clientY,
          yaw: camRef.current.yaw,
          pitch: camRef.current.pitch,
        };
      } else if (event.button === 0) {
        panRef.current = {
          x: event.clientX,
          y: event.clientY,
          panX: camRef.current.panX,
          panY: camRef.current.panY,
        };
      }
      svgRef.current?.setPointerCapture?.(event.pointerId);
    },
    []
  );

  const onContextMenu = useCallback((event: React.MouseEvent) => {
    event.preventDefault();
  }, []);

  const unpinAll = useCallback(() => {
    setPinnedIds(new Set());
    for (const n of physicsRef.current?.nodes ?? []) n.pinned = false;
    onRunningChange(true);
  }, [onRunningChange]);

  /** 重新排布：物理参数全部重置后从头收敛 */
  const resetLayout = useCallback(() => {
    setPinnedIds(new Set());
    const physics = physicsRef.current;
    if (physics) {
      for (const n of physics.nodes) n.pinned = false;
      physics.setParams(params);
    }
    setSettled(false);
    onRunningChange(true);
  }, [onRunningChange, params]);

  const resetCamera = useCallback(() => {
    setCamera({ ...DEFAULT_CAMERA });
  }, [setCamera]);

  // ── 渲染 ────────────────────────────────────────────────────────────
  // engineVersion 变化时重新读取引擎的边表
  // eslint-disable-next-line react-hooks/exhaustive-deps
  const physicsEdges = useMemo(() => physicsRef.current?.edges ?? [], [engineVersion]);
  const simNodes = physicsRef.current?.nodes ?? [];

  // 静态渲染时按深度排序：远的先画。
  // 相机在动（平移/缩放/物理运行）时沿用上一次的排序，避免每次滚轮都重排 DOM；
  // 旋转结束后再按新视角重排一次。
  const sortedNodes = useMemo(() => {
    const camNow = camRef.current;
    return layout.nodes
      .map((n) => ({ n, depth: project(n.x, n.y, n.z, camNow, cx, cy).depth }))
      .sort((a, b) => a.depth - b.depth)
      .map((x) => x.n);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [layout, cam.pitch, cam.yaw]);

  return (
    <div className="relative h-full w-full rounded-lg bg-background/40 overflow-hidden">
      <svg
        ref={svgRef}
        viewBox={`0 0 ${layout.width} ${layout.height}`}
        className="block w-full h-full cursor-grab active:cursor-grabbing touch-none select-none"
        onPointerDown={onBackgroundPointerDown}
        onPointerMove={onPointerMove}
        onPointerUp={onPointerUp}
        onPointerCancel={onPointerUp}
        onContextMenu={onContextMenu}
      >
        {/* 云团框：两层各一个椭圆 */}
        <g>
          {layout.boxes
            .filter((box) => (box.key.endsWith('::head') ? showHeads : showTails))
            .map((box) => (
              <g
                key={`box-${box.key}`}
                ref={(el) => {
                  if (el) boxEls.current.set(box.key, el);
                  else boxEls.current.delete(box.key);
                }}
                className="cursor-pointer"
                onDoubleClick={() => focusCloud(box.key.split('::')[0])}
              >
                <ellipse
                  cx={box.cx}
                  cy={box.cy}
                  rx={box.w / 2}
                  ry={box.h / 2}
                  fill={`${box.color}08`}
                  stroke={`${box.color}33`}
                  strokeWidth={1}
                  strokeDasharray={box.key.endsWith('::tail') ? '4 4' : undefined}
                />
                <text x={box.x + 8} y={box.y + 14} fill={box.color} fontSize={11} fontWeight={600}>
                  {box.label}
                </text>
              </g>
            ))}
        </g>

        {/* 边 */}
        <g>
          {physicsEdges.map((e) => {
            const a = simNodes[e.a];
            const b = simNodes[e.b];
            if (!a || !b) return null;
            const key = `${e.a}-${e.b}-${e.kind}`;
            const idA = a.id;
            const idB = b.id;
            const active = focus?.has(idA) && focus?.has(idB);
            const color =
              e.kind === 'ht'
                ? HT_COLOR
                : e.kind === 'gravity'
                  ? GRAVITY_COLOR
                  : e.kind === 'cross'
                    ? CROSS_GRAVITY_COLOR
                    : PULSE_COLOR;
            const width = e.kind === 'ht' ? 0.8 : Math.min(0.8 + e.w * 0.5, 3);
            const pa = project(a.x, a.y, a.z, camRef.current, cx, cy);
            const pb = project(b.x, b.y, b.z, camRef.current, cx, cy);
            return (
              <line
                key={key}
                ref={(el) => {
                  if (el) edgeEls.current.set(key, el);
                  else edgeEls.current.delete(key);
                }}
                x1={pa.sx}
                y1={pa.sy}
                x2={pb.sx}
                y2={pb.sy}
                stroke={color}
                strokeWidth={active ? width + 1 : width}
                strokeDasharray={e.kind === 'ht' ? undefined : e.kind === 'cross' ? '2 4' : '5 5'}
                opacity={focus ? (active ? 0.9 : 0.05) : e.kind === 'ht' ? 0.22 : 0.3}
              />
            );
          })}
        </g>

        {/* 节点 */}
        <g>
          {sortedNodes
            .filter((node) => (node.type === 'head' ? showHeads : showTails))
            .map((node) => {
            const fill = nodeColor.get(node.id) ?? TAIL_COLOR;
            const active = selected === node.id || hovered === node.id;
            const dimmed = focus !== null && !focus.has(node.id);
            const pinned = pinnedIds.has(node.id);
            const p = project(node.x, node.y, node.z, camRef.current, cx, cy);
            const depthNorm = Math.max(0, Math.min(1, (p.depth + 600) / 1200));
            const invZoom = 1 / camRef.current.zoom;
            const zoomNow = camRef.current.zoom;
            const r = node.r * Math.pow(zoomNow, RADIUS_ZOOM_EXP);
            // 描边和标记按屏幕像素保持恒定，不随节点放大变粗
            const strokeK = 1 / zoomNow;
            return (
              <g
                key={node.id}
                ref={(el) => {
                  if (el) nodeEls.current.set(node.id, el);
                  else nodeEls.current.delete(node.id);
                }}
                transform={`translate(${p.sx},${p.sy})`}
                onPointerDown={(e) => onNodePointerDown(e, node.id)}
                onPointerEnter={() => onHover(node.id)}
                onPointerLeave={() => onHover(null)}
                className="cursor-pointer"
                opacity={dimmed ? 0.18 : 0.45 + depthNorm * 0.55}
              >
                <circle
                  ref={(el) => {
                    if (el) circleEls.current.set(node.id, el);
                    else circleEls.current.delete(node.id);
                  }}
                  cx={0}
                  cy={0}
                  r={r}
                  fill={`${fill}${active ? '88' : '44'}`}
                  stroke={fill}
                  strokeWidth={(active ? 2.5 : pinned ? 2 : 1.2) * strokeK}
                  strokeDasharray={node.recallPolicy === 'explicit_only' ? '3 3' : undefined}
                />
                {node.role === 'core' && (
                  <circle
                    cx={0}
                    cy={0}
                    r={r + 4 * strokeK}
                    fill="none"
                    stroke={fill}
                    strokeWidth={0.8 * strokeK}
                    opacity={0.5}
                  />
                )}
                {pinned && (
                  <circle
                    cx={r + 2 * strokeK}
                    cy={-(r + 2 * strokeK)}
                    r={2.5 * strokeK}
                    fill="#ffd166"
                  />
                )}
                {(showLabels || active || labelsOn) && (
                  <text
                    ref={(el) => {
                      if (el) labelEls.current.set(node.id, el);
                      else labelEls.current.delete(node.id);
                    }}
                    x={0}
                    y={-(r + 5 * invZoom)}
                    textAnchor="middle"
                    fill={active ? '#f1f2f6' : '#a4a6b3'}
                    fontSize={10 * invZoom}
                  >
                    {node.label.length > 12 ? `${node.label.slice(0, 12)}…` : node.label}
                  </text>
                )}
              </g>
            );
          })}
        </g>
      </svg>

      {/* 控件 */}
      <div className="absolute top-3 right-3 flex flex-col gap-1.5">
        <ViewButton title="放大" onClick={() => zoomAt(1.25)}>
          <Plus className="w-4 h-4" />
        </ViewButton>
        <ViewButton title="缩小" onClick={() => zoomAt(1 / 1.25)}>
          <Minus className="w-4 h-4" />
        </ViewButton>
        <ViewButton title="适应视图" onClick={fitView}>
          <Maximize className="w-4 h-4" />
        </ViewButton>
        <ViewButton title="重置视角" onClick={resetCamera}>
          <RotateCcw className="w-4 h-4" />
        </ViewButton>
        <ViewButton
          title={running ? '物理运行中，点击暂停' : settled ? '已收敛，点击重新排布' : '启动物理'}
          onClick={() => (settled && !running ? resetLayout() : onRunningChange(!running))}
        >
          {running ? <Crosshair className="w-4 h-4 text-primary" /> : <ZoomIn className="w-4 h-4" />}
        </ViewButton>
        <ViewButton title={pinnedIds.size ? `取消钉住 (${pinnedIds.size})` : '没有钉住的节点'} onClick={unpinAll}>
          {pinnedIds.size ? <PinOff className="w-4 h-4" /> : <Pin className="w-4 h-4 opacity-40" />}
        </ViewButton>
      </div>

      {/* 视角提示 */}
      <div className="absolute top-3 left-3 text-[11px] text-muted-foreground bg-background/70 px-2 py-1 rounded flex items-center gap-1.5 pointer-events-none">
        <Rotate3d className="w-3 h-3" />
        左键拖拽平移 · 拖节点钉住 · 滚轮缩放 · 右键旋转
      </div>

      {/* 缩放比例 */}
      <div className="absolute bottom-3 right-3 text-[11px] text-muted-foreground bg-background/70 px-2 py-1 rounded pointer-events-none">
        {zoomPct}%
      </div>

      {/* 云团快捷跳转 */}
      <div className="absolute bottom-3 left-3 max-w-[60%] flex flex-wrap gap-1.5">
        {layout.boxes
          .filter((b) => b.key.endsWith('::tail'))
          .slice()
          .sort((a, b) => b.tails - a.tails)
          .slice(0, 12)
          .map((box) => (
            <button
              key={box.key}
              type="button"
              onClick={() => focusCloud(box.key.split('::')[0])}
              className="px-2 py-0.5 rounded text-[11px] border transition-colors hover:bg-white/5"
              style={{ borderColor: `${box.color}55`, color: box.color }}
            >
              {box.label}
            </button>
          ))}
      </div>
    </div>
  );
}

function ViewButton({
  title,
  onClick,
  children,
}: {
  title: string;
  onClick: () => void;
  children: React.ReactNode;
}) {
  return (
    <button
      type="button"
      title={title}
      onClick={onClick}
      className="w-8 h-8 flex items-center justify-center rounded-lg border border-border bg-background/80 text-muted-foreground hover:text-foreground hover:border-primary transition-colors"
    >
      {children}
    </button>
  );
}

export type { CloudBox, CloudNode };
