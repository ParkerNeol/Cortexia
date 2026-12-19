'use client';

/**
 * 云团图谱的 Canvas 视图：物理引擎 + Canvas 2D 渲染 + 旋转/缩放/平移/拖拽。
 *
 * 与 graph-view.tsx（SVG 版）共用 GraphPhysics 和交互语义，区别只在渲染：
 * SVG 版每个节点一个 DOM 元素，节点数一多就卡，所以图谱只能截断到 420 个；
 * 这里每帧重画整块画布，节点数上限由绘制耗时决定，可以放开到几千个。
 *
 * 投影用透视（近大远小），标签按屏幕格子避让，悬停/选中时邻居高亮、其余变暗。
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
import { cloudNodeColor, type CloudBox, type CloudLayout, type CloudNode } from './graph-cloud';
import {
  GraphPhysics,
  type EdgeInput,
  type PhysicsParams,
  type SimNode,
} from './graph-physics';
import { DEFAULT_CAMERA, type Camera } from './graph-camera';
import {
  buildFrameMaps,
  GraphCanvasRenderer,
  projectPerspective,
  unprojectPerspective,
} from './graph-canvas';

const MIN_ZOOM = 0.15;
const MAX_ZOOM = 8;

export interface CanvasViewProps {
  data: ChainData;
  layout: CloudLayout;
  layers: EdgeInput;
  params: PhysicsParams;
  showLabels: boolean;
  /** 是否显示簇重心标签（云团名 + 成员数） */
  showClusters: boolean;
  selected: string | null;
  hovered: string | null;
  onSelect: (id: string | null) => void;
  onHover: (id: string | null) => void;
  onFocusCloud?: (cloud: string) => void;
  running: boolean;
  onRunningChange: (running: boolean) => void;
  showHeads: boolean;
  showTails: boolean;
}

export function CloudCanvasView({
  data,
  layout,
  layers,
  params,
  showLabels,
  showClusters,
  selected,
  hovered,
  onSelect,
  onHover,
  onFocusCloud,
  running,
  onRunningChange,
  showHeads,
  showTails,
}: CanvasViewProps) {
  const wrapRef = useRef<HTMLDivElement | null>(null);
  const canvasRef = useRef<HTMLCanvasElement | null>(null);
  const rendererRef = useRef<GraphCanvasRenderer | null>(null);
  const physicsRef = useRef<GraphPhysics | null>(null);
  const camRef = useRef<Camera>({ ...DEFAULT_CAMERA });
  const dragRef = useRef<{
    id: string;
    depth: number;
    offsetX: number;
    offsetY: number;
    lastX: number;
    lastY: number;
    moved: boolean;
  } | null>(null);
  const draggingRef = useRef(false);
  const panRef = useRef<{ x: number; y: number; panX: number; panY: number } | null>(null);
  const rotateRef = useRef<{ x: number; y: number; yaw: number; pitch: number } | null>(null);
  /** 视图状态：渲染循环直接读 ref，不经过 React state，避免每帧重渲染 */
  const viewRef = useRef({
    showHeads,
    showTails,
    showLabels,
    showClusters,
    hovered,
    selected,
    focus: null as Set<string> | null,
  });
  const pinnedRef = useRef<Set<string>>(new Set());

  /** 脏标记：渲染循环每帧检查，有变化才重画 */
  const dirtyRef = useRef(true);
  const markDirty = useCallback(() => {
    dirtyRef.current = true;
  }, []);

  const [cam, setCam] = useState<Camera>({ ...DEFAULT_CAMERA });
  const [zoomPct, setZoomPct] = useState(100);
  const [settled, setSettled] = useState(false);
  const [pinnedIds, setPinnedIds] = useState<Set<string>>(new Set());

  // ── 静态映射：颜色、标签、核心标记 ─────────────────────────────────
  const nodeColor = useMemo(() => {
    const map = new Map<string, string>();
    for (const n of layout.nodes) map.set(n.id, cloudNodeColor(n, layout.boxes));
    return map;
  }, [layout]);

  const frameMaps = useMemo(() => buildFrameMaps(layout), [layout]);

  // 邻接表：悬停时只查一次索引，不遍历全部边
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

  // 视图状态同步到 ref
  useEffect(() => {
    viewRef.current = {
      showHeads,
      showTails,
      showLabels,
      showClusters,
      hovered,
      selected,
      focus,
    };
    markDirty();
  }, [showHeads, showTails, showLabels, showClusters, hovered, selected, focus, markDirty]);

  useEffect(() => {
    pinnedRef.current = pinnedIds;
    markDirty();
  }, [pinnedIds, markDirty]);

  // ── 渲染器初始化 ────────────────────────────────────────────────────
  useEffect(() => {
    if (!canvasRef.current) return;
    rendererRef.current = new GraphCanvasRenderer(canvasRef.current);
    const wrap = wrapRef.current;
    if (!wrap) return;
    const ro = new ResizeObserver(() => {
      const rect = wrap.getBoundingClientRect();
      rendererRef.current?.resize(rect.width, rect.height);
      markDirty();
    });
    ro.observe(wrap);
    const rect = wrap.getBoundingClientRect();
    rendererRef.current.resize(rect.width, rect.height);
    markDirty();
    return () => ro.disconnect();
  }, [markDirty]);

  // ── 物理引擎 ────────────────────────────────────────────────────────
  useEffect(() => {
    const physics = new GraphPhysics(layout, data, layers, params);
    physicsRef.current = physics;
    setSettled(false);
    markDirty();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [layout, markDirty]);

  useEffect(() => {
    physicsRef.current?.setLayers(data, layers);
    markDirty();
  }, [data, layers, markDirty]);

  useEffect(() => {
    physicsRef.current?.setParams(params);
    markDirty();
  }, [params, markDirty]);

  // ── 渲染循环 ────────────────────────────────────────────────────────

  const drawFrame = useCallback(() => {
    const renderer = rendererRef.current;
    const physics = physicsRef.current;
    if (!renderer || !physics) return;
    const view = viewRef.current;
    renderer.draw({
      nodes: physics.nodes,
      edges: physics.edges,
      colorOf: nodeColor,
      coreOf: frameMaps.coreOf,
      explicitOf: frameMaps.explicitOf,
      labelOf: frameMaps.labelOf,
      isHeadOf: frameMaps.isHeadOf,
      boxes: layout.boxes,
      cam: camRef.current,
      view: {
        showHeads: view.showHeads,
        showTails: view.showTails,
        showLabels: view.showLabels,
        showClusters: view.showClusters,
        showBoxes: true,
        focus: view.focus,
        hovered: view.hovered,
        selected: view.selected,
        pinned: pinnedRef.current,
        time: performance.now(),
      },
    });
  }, [nodeColor, frameMaps, layout.boxes]);

  useEffect(() => {
    let frame = 0;
    let raf: number | null = null;
    const tick = () => {
      raf = null;
      const physics = physicsRef.current;
      if (!physics) {
        raf = requestAnimationFrame(tick);
        return;
      }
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
        drawFrame();
      }
      raf = requestAnimationFrame(tick);
    };
    raf = requestAnimationFrame(tick);
    return () => {
      if (raf !== null) cancelAnimationFrame(raf);
    };
  }, [running, drawFrame, onRunningChange]);

  // 相机变化时重投影
  useEffect(() => {
    camRef.current = cam;
    setZoomPct((prev) => {
      const next = Math.round(cam.zoom * 100);
      return prev === next ? prev : next;
    });
    markDirty();
  }, [cam, markDirty]);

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

  const fitView = useCallback(() => {
    const physics = physicsRef.current;
    const renderer = rendererRef.current;
    if (!physics || !renderer || physics.nodes.length === 0) return;
    const { width, height } = renderer.size;
    if (width === 0 || height === 0) return;
    const camNow = { ...camRef.current, zoom: 1, panX: 0, panY: 0 };
    let x1 = Infinity;
    let y1 = Infinity;
    let x2 = -Infinity;
    let y2 = -Infinity;
    for (const n of physics.nodes) {
      const p = projectPerspective(n.x, n.y, n.z, camNow, width, height);
      x1 = Math.min(x1, p.sx);
      y1 = Math.min(y1, p.sy);
      x2 = Math.max(x2, p.sx);
      y2 = Math.max(y2, p.sy);
    }
    const pad = 70;
    const zoom = Math.min(
      MAX_ZOOM,
      Math.max(
        MIN_ZOOM,
        Math.min(width / Math.max(1, x2 - x1 + pad * 2), height / Math.max(1, y2 - y1 + pad * 2))
      )
    );
    setCamera({
      zoom,
      panX: width / 2 - ((x1 + x2) / 2) * zoom,
      panY: height / 2 - ((y1 + y2) / 2) * zoom,
    });
  }, [setCamera]);

  const focusCloud = useCallback(
    (cloud: string) => {
      const physics = physicsRef.current;
      const renderer = rendererRef.current;
      if (!physics || !renderer) return;
      const members = physics.nodes.filter((n) => n.cloud === cloud);
      if (members.length === 0) return;
      const { width, height } = renderer.size;
      const camNow = { ...camRef.current, zoom: 1, panX: 0, panY: 0 };
      let x1 = Infinity;
      let y1 = Infinity;
      let x2 = -Infinity;
      let y2 = -Infinity;
      for (const n of members) {
        const p = projectPerspective(n.x, n.y, n.z, camNow, width, height);
        x1 = Math.min(x1, p.sx);
        y1 = Math.min(y1, p.sy);
        x2 = Math.max(x2, p.sx);
        y2 = Math.max(y2, p.sy);
      }
      const pad = 50;
      const zoom = Math.min(
        MAX_ZOOM,
        Math.max(
          MIN_ZOOM,
          Math.min(width / Math.max(1, x2 - x1 + pad * 2), height / Math.max(1, y2 - y1 + pad * 2))
        )
      );
      setCamera({
        zoom,
        panX: width / 2 - ((x1 + x2) / 2) * zoom,
        panY: height / 2 - ((y1 + y2) / 2) * zoom,
      });
      onFocusCloud?.(cloud);
    },
    [setCamera, onFocusCloud]
  );

  useEffect(() => {
    const id = window.setTimeout(fitView, 80);
    return () => window.clearTimeout(id);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [layout]);

  // ── 指针交互 ────────────────────────────────────────────────────────
  const localPoint = (event: React.PointerEvent) => {
    const canvas = canvasRef.current;
    if (!canvas) return { x: 0, y: 0 };
    const rect = canvas.getBoundingClientRect();
    return { x: event.clientX - rect.left, y: event.clientY - rect.top };
  };

  const onPointerDown = useCallback(
    (event: React.PointerEvent<HTMLCanvasElement>) => {
      const canvas = canvasRef.current;
      if (!canvas) return;
      const { x, y } = localPoint(event);
      const physics = physicsRef.current;
      const renderer = rendererRef.current;
      if (!physics || !renderer) return;

      if (event.button === 0) {
        const hit = renderer.pick(x, y, physics.nodes);
        if (hit) {
          const node = physics.nodes.find((n) => n.id === hit);
          if (node) {
            const p = unprojectPerspective(x, y, node.z, camRef.current, renderer.size.width, renderer.size.height);
            dragRef.current = {
              id: hit,
              depth: node.z,
              offsetX: node.x - p.x,
              offsetY: node.y - p.y,
              lastX: p.x,
              lastY: p.y,
              moved: false,
            };
            draggingRef.current = true;
            canvas.setPointerCapture?.(event.pointerId);
            return;
          }
        }
        panRef.current = {
          x: event.clientX,
          y: event.clientY,
          panX: camRef.current.panX,
          panY: camRef.current.panY,
        };
      } else if (event.button === 2 || event.shiftKey) {
        rotateRef.current = {
          x: event.clientX,
          y: event.clientY,
          yaw: camRef.current.yaw,
          pitch: camRef.current.pitch,
        };
      }
      canvas.setPointerCapture?.(event.pointerId);
    },
    []
  );

  const onPointerMove = useCallback(
    (event: React.PointerEvent<HTMLCanvasElement>) => {
      const renderer = rendererRef.current;
      const physics = physicsRef.current;
      if (!renderer || !physics) return;

      const drag = dragRef.current;
      if (drag) {
        const { x, y } = localPoint(event);
        const p = unprojectPerspective(x, y, drag.depth, camRef.current, renderer.size.width, renderer.size.height);
        if (Math.hypot(p.x - drag.lastX, p.y - drag.lastY) > 0.5) drag.moved = true;
        drag.lastX = p.x;
        drag.lastY = p.y;
        physics.drag(drag.id, p.x + drag.offsetX, p.y + drag.offsetY, drag.depth);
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
        setCamera({
          panX: pan.panX + (event.clientX - pan.x),
          panY: pan.panY + (event.clientY - pan.y),
        });
        return;
      }
      // 悬停：只在 id 变化时通知 React
      const { x, y } = localPoint(event);
      const hit = renderer.pick(x, y, physics.nodes);
      if (hit !== viewRef.current.hovered) onHover(hit);
    },
    [setCamera, onHover, markDirty]
  );

  const onPointerUp = useCallback(
    (event: React.PointerEvent<HTMLCanvasElement>) => {
      const canvas = canvasRef.current;
      if (canvas?.hasPointerCapture?.(event.pointerId)) {
        canvas.releasePointerCapture(event.pointerId);
      }
      // 背景拖拽（平移/旋转）结束时，位移很小就当作点击空白：取消选中
      const wasPanning = panRef.current !== null;
      const wasRotating = rotateRef.current !== null;
      const drag = dragRef.current;
      if (drag) {
        onHover(null);
        if (drag.moved) {
          setPinnedIds((prev) => new Set(prev).add(drag.id));
          const n = physicsRef.current?.nodes.find((x) => x.id === drag.id);
          if (n) n.pinned = true;
          onRunningChange(true);
        } else {
          onSelect(drag.id === selected ? null : drag.id);
        }
        physicsRef.current?.release(drag.id);
      } else if (wasPanning && !wasRotating) {
        const pan = panRef.current;
        if (pan && Math.hypot(event.clientX - pan.x, event.clientY - pan.y) < 4) {
          onSelect(null);
        }
      }
      draggingRef.current = false;
      dragRef.current = null;
      panRef.current = null;
      rotateRef.current = null;
    },
    [onSelect, selected, onRunningChange, onHover]
  );

  const onDoubleClick = useCallback(
    (event: React.MouseEvent<HTMLCanvasElement>) => {
      const renderer = rendererRef.current;
      const physics = physicsRef.current;
      if (!renderer || !physics) return;
      const rect = event.currentTarget.getBoundingClientRect();
      const hit = renderer.pick(event.clientX - rect.left, event.clientY - rect.top, physics.nodes);
      if (!hit) return;
      const node = physics.nodes.find((n) => n.id === hit);
      if (node) focusCloud(node.cloud);
    },
    [focusCloud]
  );

  // 滚轮：原生监听才能 preventDefault
  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    const handler = (event: WheelEvent) => {
      event.preventDefault();
      zoomAt(Math.exp(-event.deltaY * 0.0015));
    };
    canvas.addEventListener('wheel', handler, { passive: false });
    return () => canvas.removeEventListener('wheel', handler);
  }, [zoomAt]);

  const unpinAll = useCallback(() => {
    setPinnedIds(new Set());
    for (const n of physicsRef.current?.nodes ?? []) n.pinned = false;
    onRunningChange(true);
  }, [onRunningChange]);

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

  return (
    <div ref={wrapRef} className="relative h-full w-full rounded-lg bg-background/40 overflow-hidden">
      <canvas
        ref={canvasRef}
        className="block cursor-grab active:cursor-grabbing touch-none select-none"
        onPointerDown={onPointerDown}
        onPointerMove={onPointerMove}
        onPointerUp={onPointerUp}
        onPointerCancel={onPointerUp}
        onPointerLeave={() => onHover(null)}
        onDoubleClick={onDoubleClick}
        onContextMenu={(e) => e.preventDefault()}
      />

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
        左键拖拽平移 · 拖节点钉住 · 滚轮缩放 · 右键旋转 · 双击聚焦云团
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

export type { CloudBox, CloudNode, SimNode };
