'use client';

/**
 * Canvas 2D 渲染器：把云团图谱画到一块 <canvas> 上。
 *
 * 为什么改用 Canvas：SVG 每个节点/边都是一个 DOM 元素，4000 个节点 + 7000 条边
 * 每帧写属性会把主线程拖死，所以图谱只能截断到 420 个节点。Canvas 逐帧重画，
 * 节点数只受绘制耗时限制，实测 4000 点流畅。
 *
 * 投影沿用 graph-camera 的"倾斜视角"（绕 Y 轴 yaw + 俯角 pitch），
 * 透视除法参考 memory-sea：f = focal / max(near, dist + depth)，
 * 近大远小、近亮远淡，按深度从远到近绘制，后画的压住先画的。
 *
 * 布局与物理不在这里：位置由 GraphPhysics 算好，这里只读 SimNode。
 */

import type { CloudBox, CloudLayout, CloudNode } from './graph-cloud';
import type { SimEdge, SimNode } from './graph-physics';
import { CROSS_GRAVITY_COLOR, GRAVITY_COLOR, TAIL_COLOR } from './graph-layout';
import type { Camera } from './graph-camera';

// ---------------------------------------------------------------------------
// 常量
// ---------------------------------------------------------------------------

/** 焦距：越大越平（透视越弱），越小越"广角" */
export const FOCAL = 1400;
/** 相机到世界原点的距离；深度为负（远离观察者）时会被推远 */
export const CAM_DIST = 1500;
/** 透视除法的最小分母：防止节点跑到相机后面时坐标炸开 */
const NEAR = 180;

const HT_COLOR = '#4a5568';
const PULSE_COLOR = '#ff5ea8';

/** 标签避让的屏幕格子：同格只画一个标签 */
const LABEL_CELL_W = 104;
const LABEL_CELL_H = 14;
/** 标签预算：拉远时少画，拉近时多画 */
const LABEL_BUDGET_MIN = 24;
const LABEL_BUDGET_MAX = 280;

/** 悬停拾取的屏幕半径（像素） */
const PICK_RADIUS = 14;

/** 簇重心标签：成员少于这个数不标（太小的团标了反而乱） */
const CLUSTER_MIN_MEMBERS = 6;
/** 簇重心标签的屏幕格子（比节点标签大，避免和节点标签挤在一起） */
const CLUSTER_CELL_W = 120;
const CLUSTER_CELL_H = 22;

export interface CanvasViewOptions {
  showHeads: boolean;
  showTails: boolean;
  showLabels: boolean;
  /** 是否画云团框 */
  showBoxes: boolean;
  /** 是否画簇重心标签（云团名 + 成员数） */
  showClusters: boolean;
  /** 悬停/选中的节点及其邻居：非空时其余节点变暗 */
  focus: Set<string> | null;
  hovered: string | null;
  selected: string | null;
  /** 钉住的节点 id */
  pinned: Set<string>;
  /** 动画时间（毫秒）：让点轻微呼吸 */
  time: number;
}

export interface ProjectedPoint {
  sx: number;
  sy: number;
  /** 透视缩放系数：越大越近 */
  f: number;
  /** 相机空间深度：越大越远 */
  depth: number;
}

// ---------------------------------------------------------------------------
// 投影
// ---------------------------------------------------------------------------

/**
 * 世界坐标 → 屏幕坐标（透视）。
 *
 * 先按 graph-camera 的公式旋转出相机空间 (rx, sy, depth)，
 * 再套透视除法。zoom 在这里是"推拉相机"：zoom 越大越近。
 */
export function projectPerspective(
  x: number,
  y: number,
  z: number,
  cam: Camera,
  width: number,
  height: number
): ProjectedPoint {
  const cosY = Math.cos(cam.yaw);
  const sinY = Math.sin(cam.yaw);
  const cosP = Math.cos(cam.pitch);
  const sinP = Math.sin(cam.pitch);

  const rx = x * cosY + z * sinY;
  const rz = -x * sinY + z * cosY;
  const ry = y * cosP - rz * sinP;
  const depth = rz * cosP + y * sinP;

  // 相机距离随 zoom 缩短：zoom=1 时等于 CAM_DIST
  const dist = CAM_DIST / Math.max(cam.zoom, 0.01);
  const denom = Math.max(NEAR, dist + depth);
  const f = (FOCAL / denom) * cam.zoom;

  return {
    sx: width / 2 + rx * f + cam.panX,
    sy: height / 2 + ry * f + cam.panY,
    f,
    depth,
  };
}

/** 屏幕坐标 → 指定深度平面上的世界坐标（拖拽节点用） */
export function unprojectPerspective(
  sx: number,
  sy: number,
  depth: number,
  cam: Camera,
  width: number,
  height: number
): { x: number; y: number } {
  const dist = CAM_DIST / Math.max(cam.zoom, 0.01);
  const denom = Math.max(NEAR, dist + depth);
  const f = (FOCAL / denom) * cam.zoom || 1e-6;

  const rx = (sx - width / 2 - cam.panX) / f;
  const ry = (sy - height / 2 - cam.panY) / f;

  const cosY = Math.cos(cam.yaw);
  const sinY = Math.sin(cam.yaw);
  const cosP = Math.cos(cam.pitch);
  const sinP = Math.sin(cam.pitch);

  // 已知 depth：depth = rz·cosP + y·sinP，ry = y·cosP - rz·sinP
  // 联立解出 y 与 rz
  const y = ry * cosP + depth * sinP;
  const rz = depth * cosP - ry * sinP;
  // rx = x·cosY + z·sinY，rz = -x·sinY + z·cosY → 解 x（z 由调用方保持）
  const x = (rx * cosY - rz * sinY) / (cosY * cosY + sinY * sinY || 1);
  return { x, y };
}

// ---------------------------------------------------------------------------
// 颜色
// ---------------------------------------------------------------------------

function hexToRgb(hex: string): [number, number, number] {
  const h = hex.replace('#', '');
  const full = h.length === 3 ? h.split('').map((c) => c + c).join('') : h;
  return [
    parseInt(full.slice(0, 2), 16) || 0,
    parseInt(full.slice(2, 4), 16) || 0,
    parseInt(full.slice(4, 6), 16) || 0,
  ];
}

function rgba(hex: string, alpha: number): string {
  const [r, g, b] = hexToRgb(hex);
  return `rgba(${r},${g},${b},${alpha.toFixed(3)})`;
}

// ---------------------------------------------------------------------------
// 渲染器
// ---------------------------------------------------------------------------

/** 一帧需要的全部输入；由 React 组件在每次重绘前组装 */
export interface FrameInput {
  nodes: SimNode[];
  edges: SimEdge[];
  /** 节点 id → 颜色 */
  colorOf: Map<string, string>;
  /** 节点 id → 是否核心链首 */
  coreOf: Set<string>;
  /** 节点 id → 是否 explicit_only 召回策略 */
  explicitOf: Set<string>;
  /** 节点 id → 显示名 */
  labelOf: Map<string, string>;
  /** 节点 id → 是否链首（决定属于哪一层） */
  isHeadOf: Set<string>;
  boxes: CloudBox[];
  cam: Camera;
  view: CanvasViewOptions;
}

export class GraphCanvasRenderer {
  private ctx: CanvasRenderingContext2D;
  private width = 0;
  private height = 0;
  private dpr = 1;
  /** 上一帧的屏幕位置：拾取用，避免重新投影 */
  private lastPos = new Map<string, ProjectedPoint>();

  constructor(private canvas: HTMLCanvasElement) {
    const ctx = canvas.getContext('2d');
    if (!ctx) throw new Error('Canvas 2D 不可用');
    this.ctx = ctx;
  }

  /** 按 CSS 尺寸 × dpr 调整画布，返回是否需要重画 */
  resize(cssWidth: number, cssHeight: number): boolean {
    const dpr = Math.min(2, window.devicePixelRatio || 1);
    const w = Math.max(1, Math.floor(cssWidth));
    const h = Math.max(1, Math.floor(cssHeight));
    if (w === this.width && h === this.height && dpr === this.dpr) return false;
    this.width = w;
    this.height = h;
    this.dpr = dpr;
    this.canvas.width = Math.floor(w * dpr);
    this.canvas.height = Math.floor(h * dpr);
    this.canvas.style.width = `${w}px`;
    this.canvas.style.height = `${h}px`;
    this.ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    return true;
  }

  get size() {
    return { width: this.width, height: this.height };
  }

  /** 屏幕坐标（CSS 像素，相对画布左上角）→ 最近的节点 id */
  pick(mx: number, my: number, nodes: SimNode[]): string | null {
    let best: string | null = null;
    let bestDist = PICK_RADIUS;
    for (const n of nodes) {
      const p = this.lastPos.get(n.id);
      if (!p) continue;
      const d = Math.hypot(p.sx - mx, p.sy - my);
      if (d < bestDist) {
        bestDist = d;
        best = n.id;
      }
    }
    return best;
  }

  /** 画一帧 */
  draw(input: FrameInput) {
    const { ctx, width, height } = this;
    const { nodes, cam, view } = input;
    if (width === 0 || height === 0) return;

    ctx.clearRect(0, 0, width, height);
    this.drawStarfield(view.time);

    // 1. 投影全部节点（两层都投，边需要两端坐标）
    const pos = new Map<string, ProjectedPoint>();
    for (const n of nodes) {
      pos.set(n.id, projectPerspective(n.x, n.y, n.z, cam, width, height));
    }
    this.lastPos = pos;

    const visible = (id: string) => {
      const isHead = input.isHeadOf.has(id);
      return isHead ? view.showHeads : view.showTails;
    };

    // 2. 云团框：按成员投影包围盒画椭圆
    if (view.showBoxes) this.drawBoxes(input, pos, visible);

    // 3. 边：先画所有边，再画点，点压在线上
    this.drawEdges(input, pos, visible);

    // 4. 点：按深度从远到近排序
    const order = nodes
      .filter((n) => visible(n.id))
      .sort((a, b) => (pos.get(b.id)?.depth ?? 0) - (pos.get(a.id)?.depth ?? 0));

    for (const n of order) {
      const p = pos.get(n.id);
      if (!p) continue;
      this.drawNode(n, p, input);
    }

    // 5. 簇重心标签：每个云团取成员投影重心，打一个淡标签。
    //    先于节点标签画，节点标签优先占格子。
    const occupied = new Set<string>();
    if (view.showClusters) this.drawClusterLabels(input, pos, order, occupied);

    // 6. 节点标签：按权重挑、按屏幕格子避让（和簇标签共用占位表）
    if (view.showLabels) this.drawLabels(input, pos, order, occupied);

    // 7. 悬停气泡
    if (view.hovered) {
      const p = pos.get(view.hovered);
      const label = input.labelOf.get(view.hovered);
      if (p && label) this.drawTooltip(p, label);
    }
  }

  // ── 背景星尘 ──────────────────────────────────────────────────────
  private drawStarfield(t: number) {
    const { ctx, width, height } = this;
    ctx.save();
    for (let i = 0; i < 140; i += 1) {
      const x = ((hashInt(`bg${i}`) % 1000) / 1000) * width;
      const y = ((hashInt(`bgy${i}`) % 1000) / 1000) * height;
      const a = 0.04 + ((Math.sin(t / 2600 + i) + 1) / 2) * 0.1;
      ctx.fillStyle = `rgba(150,180,255,${a.toFixed(3)})`;
      ctx.fillRect(x, y, 1, 1);
    }
    ctx.restore();
  }

  // ── 云团框 ────────────────────────────────────────────────────────
  private drawBoxes(
    input: FrameInput,
    pos: Map<string, ProjectedPoint>,
    visible: (id: string) => boolean
  ) {
    const { ctx } = this;
    const bounds = new Map<string, { x1: number; y1: number; x2: number; y2: number }>();
    for (const n of input.nodes) {
      if (!visible(n.id)) continue;
      const p = pos.get(n.id);
      if (!p) continue;
      const isHead = input.isHeadOf.has(n.id);
      const key = `${n.cloud}::${isHead ? 'head' : 'tail'}`;
      const pad = n.r * p.f + 14;
      const b = bounds.get(key) ?? { x1: Infinity, y1: Infinity, x2: -Infinity, y2: -Infinity };
      b.x1 = Math.min(b.x1, p.sx - pad);
      b.y1 = Math.min(b.y1, p.sy - pad);
      b.x2 = Math.max(b.x2, p.sx + pad);
      b.y2 = Math.max(b.y2, p.sy + pad);
      bounds.set(key, b);
    }

    ctx.save();
    ctx.lineWidth = 1;
    for (const box of input.boxes) {
      const isHead = box.key.endsWith('::head');
      if (isHead ? !input.view.showHeads : !input.view.showTails) continue;
      const b = bounds.get(box.key);
      if (!b) continue;
      const cx = (b.x1 + b.x2) / 2;
      const cy = (b.y1 + b.y2) / 2;
      const rx = (b.x2 - b.x1) / 2;
      const ry = (b.y2 - b.y1) / 2;
      ctx.beginPath();
      ctx.ellipse(cx, cy, Math.max(1, rx), Math.max(1, ry), 0, 0, Math.PI * 2);
      ctx.fillStyle = rgba(box.color, 0.03);
      ctx.fill();
      ctx.strokeStyle = rgba(box.color, 0.2);
      if (!isHead) ctx.setLineDash([4, 4]);
      else ctx.setLineDash([]);
      ctx.stroke();
      ctx.setLineDash([]);
      ctx.fillStyle = rgba(box.color, 0.85);
      ctx.font = '600 11px system-ui, -apple-system, "PingFang SC", "Microsoft YaHei", sans-serif';
      ctx.textAlign = 'left';
      ctx.textBaseline = 'top';
      ctx.fillText(box.label, b.x1 + 6, b.y1 + 4);
    }
    ctx.restore();
  }

  // ── 边 ────────────────────────────────────────────────────────────
  private drawEdges(
    input: FrameInput,
    pos: Map<string, ProjectedPoint>,
    visible: (id: string) => boolean
  ) {
    const { ctx } = this;
    const { focus } = input.view;
    const nodes = input.nodes;

    // 按类型分组，减少 strokeStyle 切换
    const groups: Record<SimEdge['kind'], SimEdge[]> = { ht: [], gravity: [], cross: [], pulse: [] };
    for (const e of input.edges) {
      const a = nodes[e.a];
      const b = nodes[e.b];
      if (!a || !b) continue;
      if (!visible(a.id) || !visible(b.id)) continue;
      groups[e.kind].push(e);
    }

    const styleOf = (kind: SimEdge['kind']) => {
      switch (kind) {
        case 'ht':
          return { color: HT_COLOR, dash: [] as number[], base: 0.22 };
        case 'gravity':
          return { color: GRAVITY_COLOR, dash: [5, 5], base: 0.3 };
        case 'cross':
          return { color: CROSS_GRAVITY_COLOR, dash: [2, 4], base: 0.35 };
        default:
          return { color: PULSE_COLOR, dash: [5, 5], base: 0.4 };
      }
    };

    ctx.save();
    for (const kind of ['ht', 'gravity', 'cross', 'pulse'] as const) {
      const list = groups[kind];
      if (list.length === 0) continue;
      const style = styleOf(kind);
      ctx.strokeStyle = style.color;
      ctx.setLineDash(style.dash);
      ctx.lineWidth = kind === 'ht' ? 0.8 : 1;
      ctx.beginPath();
      for (const e of list) {
        const a = nodes[e.a];
        const b = nodes[e.b];
        const pa = pos.get(a.id);
        const pb = pos.get(b.id);
        if (!pa || !pb) continue;
        const active = focus ? focus.has(a.id) && focus.has(b.id) : false;
        if (focus && !active) continue;
        ctx.moveTo(pa.sx, pa.sy);
        ctx.lineTo(pb.sx, pb.sy);
      }
      ctx.globalAlpha = focus ? 0.9 : style.base;
      ctx.stroke();
    }
    ctx.globalAlpha = 1;
    ctx.setLineDash([]);
    ctx.restore();
  }

  // ── 单个节点 ──────────────────────────────────────────────────────
  private drawNode(n: SimNode, p: ProjectedPoint, input: FrameInput) {
    const { ctx } = this;
    const { view } = input;
    const color = input.colorOf.get(n.id) ?? TAIL_COLOR;
    const isFocus = view.focus ? view.focus.has(n.id) : true;
    const isActive = view.hovered === n.id || view.selected === n.id;
    const isCore = input.coreOf.has(n.id);

    // 半径：物理半径 × 透视系数，核心链首略大
    const base = Math.max(1, n.r * p.f * (isCore ? 1.35 : 1) * (isActive ? 1.6 : 1));
    // 深度决定透明度：越远越淡
    const depthNorm = Math.max(0, Math.min(1, 1 - (p.depth + 600) / 1200));
    const alpha = view.focus && !isFocus ? 0.08 : 0.35 + depthNorm * 0.65;

    // 焦点/悬停/选中：外发光 + 脉冲圈
    if (isActive || (view.focus && isFocus && view.focus.size > 1)) {
      const glowR = base * (isActive ? 6 : 3.5);
      const grad = ctx.createRadialGradient(p.sx, p.sy, 0, p.sx, p.sy, glowR);
      grad.addColorStop(0, rgba(color, isActive ? 0.45 : 0.22));
      grad.addColorStop(1, rgba(color, 0));
      ctx.fillStyle = grad;
      ctx.beginPath();
      ctx.arc(p.sx, p.sy, glowR, 0, Math.PI * 2);
      ctx.fill();
      if (isActive) {
        ctx.strokeStyle = rgba(color, 0.5 + 0.3 * Math.sin(view.time / 600));
        ctx.lineWidth = 1.2;
        ctx.beginPath();
        ctx.arc(p.sx, p.sy, base * 3, 0, Math.PI * 2);
        ctx.stroke();
      }
    }

    // 主体：半透明填充 + 实色描边
    ctx.globalAlpha = alpha;
    ctx.fillStyle = rgba(color, isActive ? 0.55 : 0.28);
    ctx.beginPath();
    ctx.arc(p.sx, p.sy, base, 0, Math.PI * 2);
    ctx.fill();

    ctx.strokeStyle = color;
    ctx.lineWidth = isActive ? 2.2 : isCore ? 1.6 : 1.1;
    if (input.explicitOf.has(n.id)) ctx.setLineDash([3, 3]);
    ctx.stroke();
    ctx.setLineDash([]);

    // 核心链首：外圈
    if (isCore) {
      ctx.globalAlpha = alpha * 0.5;
      ctx.strokeStyle = color;
      ctx.lineWidth = 0.8;
      ctx.beginPath();
      ctx.arc(p.sx, p.sy, base + 4, 0, Math.PI * 2);
      ctx.stroke();
    }

    // 钉住标记：右上角小黄点
    if (view.pinned.has(n.id)) {
      ctx.globalAlpha = 1;
      ctx.fillStyle = '#ffd166';
      ctx.beginPath();
      ctx.arc(p.sx + base + 2, p.sy - base - 2, 2.5, 0, Math.PI * 2);
      ctx.fill();
    }
    ctx.globalAlpha = 1;
  }

  // ── 簇重心标签 ────────────────────────────────────────────────────
  /**
   * 每个云团取成员投影重心，打一个「云团名 · 成员数」的淡标签。
   *
   * 为什么按重心而不是按云团框中心：透视下云团框是椭圆，框中心可能落在
   * 一团空白里；成员重心永远落在点最密的地方，读起来更稳。
   *
   * 链首层和链尾层分开算：同一个云团在两层各有一个标签，链尾层的
   * 标「N 笔记」，链首层的标「N 链首」，避免两个「N」分不清。
   */
  private drawClusterLabels(
    input: FrameInput,
    pos: Map<string, ProjectedPoint>,
    order: SimNode[],
    occupied: Set<string>
  ) {
    const { ctx, width, height } = this;
    const { view } = input;

    const groups = new Map<
      string,
      { x: number; y: number; n: number; near: number; isHead: boolean; cloud: string }
    >();
    for (const n of order) {
      const p = pos.get(n.id);
      if (!p) continue;
      const isHead = input.isHeadOf.has(n.id);
      const key = `${n.cloud}::${isHead ? 'head' : 'tail'}`;
      const acc = groups.get(key) ?? {
        x: 0,
        y: 0,
        n: 0,
        near: 0,
        isHead,
        cloud: n.cloud,
      };
      acc.x += p.sx;
      acc.y += p.sy;
      acc.n += 1;
      acc.near = Math.max(acc.near, p.f);
      groups.set(key, acc);
    }

    // 成员多的簇优先占位，小簇让位
    const list = [...groups.values()]
      .filter((g) => g.n >= CLUSTER_MIN_MEMBERS)
      .sort((a, b) => b.n - a.n);

    ctx.save();
    ctx.font = '600 12px system-ui, -apple-system, "PingFang SC", "Microsoft YaHei", sans-serif';
    ctx.textAlign = 'center';
    ctx.textBaseline = 'middle';

    for (const g of list) {
      const cx = g.x / g.n;
      const cy = g.y / g.n;
      if (cx < 0 || cx > width || cy < 0 || cy > height) continue;

      const text = g.isHead ? `${g.cloud} · ${g.n} 链首` : `${g.cloud} · ${g.n} 笔记`;
      const w = ctx.measureText(text).width;
      // 簇标签横跨的格子：按实际文字宽度算，不能固定 3 格——
      // "物理光学 · 127 笔记" 比 "Git · 50 笔记" 宽一倍多，固定 3 格会让长名字
      // 溢出到没占位的格子里，和节点标签重叠。
      const cells = clusterCells(cx, cy, w);
      if (cells.some((c) => occupied.has(c))) continue;
      for (const c of cells) occupied.add(c);

      // 焦点模式下簇标签淡出，避免和焦点节点抢注意力
      const alpha = (view.focus ? 0.18 : 0.55) * Math.min(1, g.near * 1.5);
      // 先描一圈深色底，压在密集的点和线上也能读清
      ctx.globalAlpha = alpha * 0.9;
      ctx.lineWidth = 3;
      ctx.strokeStyle = 'rgba(8, 11, 20, 0.85)';
      ctx.strokeText(text, cx, cy);
      ctx.globalAlpha = alpha;
      ctx.fillStyle = '#a9c0e6';
      ctx.fillText(text, cx, cy);
    }
    ctx.globalAlpha = 1;
    ctx.restore();
  }

  // ── 标签：按权重挑、按屏幕格子避让 ────────────────────────────────
  private drawLabels(
    input: FrameInput,
    pos: Map<string, ProjectedPoint>,
    order: SimNode[],
    occupied: Set<string>
  ) {
    const { ctx, width } = this;
    const { view } = input;
    // 拉远时少画，拉近时多画
    const budget = Math.max(
      LABEL_BUDGET_MIN,
      Math.min(LABEL_BUDGET_MAX, Math.round(72 * input.cam.zoom))
    );

    const rank = (n: SimNode) =>
      (view.hovered === n.id ? 8 : 0) +
      (view.selected === n.id ? 8 : 0) +
      (view.focus?.has(n.id) ? 4 : 0) +
      n.charge;

    const candidates = order
      .filter((n) => {
        const p = pos.get(n.id);
        if (!p || p.f < 0.25) return false;
        if (view.focus && !view.focus.has(n.id)) return false;
        return true;
      })
      .sort((a, b) => rank(b) - rank(a))
      .slice(0, budget);

    ctx.save();
    ctx.font = '11px system-ui, -apple-system, "PingFang SC", "Microsoft YaHei", sans-serif';
    ctx.textAlign = 'left';
    ctx.textBaseline = 'middle';
    for (const n of candidates) {
      const p = pos.get(n.id);
      const label = input.labelOf.get(n.id);
      if (!p || !label) continue;
      const text = label.length > 14 ? `${label.slice(0, 14)}…` : label;
      const w = ctx.measureText(text).width;
      const x = Math.round(p.sx + 7);
      const y = Math.round(p.sy - 5);
      if (x + w > width - 4 || x < -2) continue;
      const cell = `${Math.floor(x / LABEL_CELL_W)}:${Math.floor(y / LABEL_CELL_H)}`;
      if (occupied.has(cell)) continue;
      occupied.add(cell);

      const hot = view.hovered === n.id || view.selected === n.id || Boolean(view.focus?.has(n.id));
      ctx.globalAlpha = hot ? 0.95 : 0.42;
      ctx.fillStyle = hot ? '#e6efff' : '#93a3c4';
      ctx.fillText(text, x, y);
      if (hot) {
        ctx.globalAlpha = 0.4;
        ctx.fillStyle = '#78aaff';
        ctx.fillRect(x - 3, y - 6, 1.2, 12);
      }
    }
    ctx.globalAlpha = 1;
    ctx.restore();
  }

  // ── 悬停气泡 ──────────────────────────────────────────────────────
  private drawTooltip(p: ProjectedPoint, label: string) {
    const { ctx, width } = this;
    const text = label.length > 24 ? `${label.slice(0, 24)}…` : label;
    ctx.save();
    ctx.font = '12px "Microsoft YaHei", system-ui, sans-serif';
    const w = ctx.measureText(text).width + 14;
    const x = Math.min(p.sx + 10, width - w - 4);
    const y = p.sy - 26;
    ctx.fillStyle = 'rgba(8,11,20,.88)';
    ctx.strokeStyle = 'rgba(120,160,255,.28)';
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.roundRect(x, y, w, 22, 6);
    ctx.fill();
    ctx.stroke();
    ctx.fillStyle = '#dfe8ff';
    ctx.textAlign = 'left';
    ctx.textBaseline = 'middle';
    ctx.fillText(text, x + 7, y + 11);
    ctx.restore();
  }
}

// ---------------------------------------------------------------------------
// 工具
// ---------------------------------------------------------------------------

/** 簇标签在屏幕格子上占的格子集合：按文字宽度横跨，至少 1 格 */
function clusterCells(cx: number, cy: number, textWidth: number): string[] {
  const row = Math.floor(cy / CLUSTER_CELL_H);
  const left = Math.floor((cx - textWidth / 2) / CLUSTER_CELL_W);
  const right = Math.floor((cx + textWidth / 2) / CLUSTER_CELL_W);
  const cells: string[] = [];
  for (let col = left; col <= right; col += 1) cells.push(`${col}:${row}`);
  return cells;
}

function hashInt(str: string): number {
  let h = 2166136261;
  for (let i = 0; i < str.length; i += 1) {
    h ^= str.charCodeAt(i);
    h = Math.imul(h, 16777619) >>> 0;
  }
  return h >>> 0;
}

/** 供组件使用：从 CloudLayout 组装渲染所需的映射 */
export function buildFrameMaps(layout: CloudLayout): {
  coreOf: Set<string>;
  explicitOf: Set<string>;
  labelOf: Map<string, string>;
  isHeadOf: Set<string>;
} {
  const coreOf = new Set<string>();
  const explicitOf = new Set<string>();
  const labelOf = new Map<string, string>();
  const isHeadOf = new Set<string>();
  for (const n of layout.nodes as CloudNode[]) {
    if (n.type === 'head') isHeadOf.add(n.id);
    if (n.role === 'core') coreOf.add(n.id);
    if (n.recallPolicy === 'explicit_only') explicitOf.add(n.id);
    labelOf.set(n.id, n.label);
  }
  return { coreOf, explicitOf, labelOf, isHeadOf };
}

export type { CloudLayout, CloudBox, CloudNode, SimNode, SimEdge };
