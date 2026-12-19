'use client';

/**
 * 图谱物理引擎：云团内部的三力模型。
 *
 * 云团的位置和半径由 graph-cloud 的布局算好，引擎不再移动云团本身。
 * 引擎只负责云团内部的节点：
 *
 * 引力（基于边）：H→T 边、引力边、跨维度引力边、脉线各有一个目标距离，
 *   目标距离 = d0 / (1 + log(1 + w))，权重越高越近。
 * 电荷斥力（全局）：近距离 1/d²，远距离切 1/d 衰减，超出作用半径后归零；
 *   核心链首电荷更大，周围留白更宽。
 * 向心力（全局兜底）：节点被拉向自己云团的锚点，超出云团半径后拉力变硬，
 *   防止节点被引力拽出云团。
 *
 * 稳定性：半隐式欧拉 + 速度上限 + 阻尼 + 锚点固定，不会出现快速碰撞和震动。
 */

import type { ChainData } from '@/lib/chain-types';
import type { CloudLayout, CloudNode } from './graph-cloud';

export interface PhysicsParams {
  /** 引力强度：边弹簧系数 */
  gravity: number;
  /** 斥力强度：库仑系数 */
  repulsion: number;
  /** 核心链首斥力加成 */
  coreBoost: number;
  /** 向心强度：节点拉向云团锚点 */
  centripetal: number;
  /** 阻尼：速度每帧衰减的比例，越大越稳、越慢 */
  damping: number;
}

export const DEFAULT_PHYSICS: PhysicsParams = {
  gravity: 0.15,
  repulsion: 1.2,
  coreBoost: 1.8,
  centripetal: 0.35,
  damping: 0.82,
};

/** 引擎内部节点：位置 + 速度 */
export interface SimNode {
  id: string;
  x: number;
  y: number;
  z: number;
  vx: number;
  vy: number;
  vz: number;
  r: number;
  charge: number;
  cloud: string;
  /** 节点所在层的高度：链首层为正，链尾层为负 */
  layerZ: number;
  pinned: boolean;
  fixed: boolean;
}

export interface SimEdge {
  a: number;
  b: number;
  /** 边权重 */
  w: number;
  /** 边类型：决定目标距离的基准 */
  kind: 'ht' | 'gravity' | 'cross' | 'pulse';
}

export interface EdgeInput {
  headTail: boolean;
  gravity: boolean;
  crossGravity: boolean;
  pulse: boolean;
}

/** 各边类型的目标距离基准 */
const BASE_DISTANCE: Record<SimEdge['kind'], number> = {
  ht: 34,
  gravity: 52,
  cross: 84,
  pulse: 44,
};

/** 斥力作用半径：超出后线性衰减到 0 */
const REPULSION_RANGE = 220;
const REPULSION_CUTOFF = 320;

/** 速度上限：固定值，配合阻尼避免快速碰撞 */
const MAX_SPEED = 5;

/** 节点最小间距（世界坐标）：约 4 倍直径，硬约束，防止节点叠在一起 */
const MIN_SEPARATION = 60;

export class GraphPhysics {
  nodes: SimNode[] = [];
  edges: SimEdge[] = [];
  /** 云团锚点：固定不动 */
  anchors: { cloud: string; x: number; y: number; radius: number }[] = [];
  params: PhysicsParams = { ...DEFAULT_PHYSICS };
  /** 当前能量，低于阈值视为收敛 */
  energy = Infinity;

  private index = new Map<string, number>();
  private anchorIndex = new Map<string, number>();

  // ── 空间网格：斥力和最小间距只查邻近格子，避免每帧 O(n²) ──────────
  private grid = new Map<number, number[]>();
  private pairsA: number[] = [];
  private pairsB: number[] = [];
  private fxBuf = new Float64Array(0);
  private fyBuf = new Float64Array(0);
  private fzBuf = new Float64Array(0);

  private rebuildGrid(cell: number) {
    for (const list of this.grid.values()) list.length = 0;
    this.grid.clear();
    const nodes = this.nodes;
    let minX = Infinity;
    let minY = Infinity;
    let maxX = -Infinity;
    let maxY = -Infinity;
    for (const n of nodes) {
      if (n.x < minX) minX = n.x;
      if (n.y < minY) minY = n.y;
      if (n.x > maxX) maxX = n.x;
      if (n.y > maxY) maxY = n.y;
    }
    const span = Math.ceil((maxX - minX) / cell) + 5 || 1;
    for (let i = 0; i < nodes.length; i += 1) {
      const n = nodes[i];
      const key = (Math.floor(n.x / cell) + 2) * span + Math.floor(n.y / cell) + 2;
      const list = this.grid.get(key);
      if (list) list.push(i);
      else this.grid.set(key, [i]);
    }
    return span;
  }

  /** 遍历距离上限内的节点对，结果写进 pairsA / pairsB */
  private collectPairs(cell: number, maxDist: number) {
    this.pairsA.length = 0;
    this.pairsB.length = 0;
    const span = this.rebuildGrid(cell);
    const nodes = this.nodes;
    const max2 = maxDist * maxDist;
    for (let i = 0; i < nodes.length; i += 1) {
      const a = nodes[i];
      const gx = Math.floor(a.x / cell);
      const gy = Math.floor(a.y / cell);
      for (let ox = -1; ox <= 1; ox += 1) {
        for (let oy = -1; oy <= 1; oy += 1) {
          const list = this.grid.get((gx + ox + 2) * span + (gy + oy + 2));
          if (!list) continue;
          for (const j of list) {
            if (j <= i) continue;
            const b = nodes[j];
            const dx = b.x - a.x;
            const dy = b.y - a.y;
            if (dx * dx + dy * dy > max2) continue;
            this.pairsA.push(i);
            this.pairsB.push(j);
          }
        }
      }
    }
  }

  constructor(layout: CloudLayout, data: ChainData, layers: EdgeInput, params?: Partial<PhysicsParams>) {
    if (params) this.params = { ...this.params, ...params };
    this.nodes = layout.nodes.map((n) => ({
      id: n.id,
      x: n.x,
      y: n.y,
      z: n.z,
      vx: 0,
      vy: 0,
      vz: 0,
      r: n.r,
      charge: n.charge,
      cloud: n.cloud,
      layerZ: n.type === 'head' ? layout.headZ : layout.tailZ,
      pinned: false,
      fixed: false,
    }));
    this.index = new Map(this.nodes.map((n, i) => [n.id, i]));

    this.anchors = [...layout.anchors.entries()].map(([cloud, p]) => ({
      cloud,
      x: p.x,
      y: p.y,
      radius: layout.radii.get(cloud) ?? 60,
    }));
    this.anchorIndex = new Map(this.anchors.map((a, i) => [a.cloud, i]));

    this.setLayers(data, layers);
  }

  /** 按边分层开关重建边表 */
  setLayers(data: ChainData, layers: EdgeInput) {
    const edges: SimEdge[] = [];
    const add = (aId: string, bId: string, w: number, kind: SimEdge['kind']) => {
      const a = this.index.get(aId);
      const b = this.index.get(bId);
      if (a === undefined || b === undefined || a === b) return;
      edges.push({ a, b, w, kind });
    };
    if (layers.headTail) {
      for (const e of data.edges) add(e.headId, e.tailId, 1, 'ht');
    }
    if (layers.gravity) {
      for (const g of data.gravity) add(g.aId, g.bId, g.weight, 'gravity');
    }
    if (layers.crossGravity) {
      for (const g of data.crossGravity) add(g.aId, g.bId, g.weight, 'cross');
    }
    if (layers.pulse) {
      for (const p of data.pulseLines) add(p.aId, p.bId, p.weight, 'pulse');
    }
    this.edges = edges;
    this.energy = Infinity;
  }

  setParams(params: Partial<PhysicsParams>) {
    this.params = { ...this.params, ...params };
    this.energy = Infinity;
  }

  /**
   * 拖动节点：固定到指定位置（z 保持所在层高度，不跟着鼠标跑）。
   * 拖拽期间把周围节点速度清零：否则冻结前积累的速度会在松手后一次性释放，
   * 整片节点突然炸开。
   */
  drag(id: string, x: number, y: number, z?: number) {
    const i = this.index.get(id);
    if (i === undefined) return;
    const n = this.nodes[i];
    n.x = x;
    n.y = y;
    if (z !== undefined) n.z = z;
    n.vx = 0;
    n.vy = 0;
    n.vz = 0;
    n.fixed = true;
    for (const other of this.nodes) {
      other.vx = 0;
      other.vy = 0;
      other.vz = 0;
    }
    this.energy = Infinity;
  }

  release(id: string) {
    const i = this.index.get(id);
    if (i === undefined) return;
    const n = this.nodes[i];
    n.fixed = false;
    n.vx = 0;
    n.vy = 0;
    n.vz = 0;
    this.energy = Infinity;
  }

  /** 迭代一步。返回本步最大速度，用来判断是否收敛 */
  step(): number {
    const { gravity, repulsion, centripetal, damping } = this.params;
    const nodes = this.nodes;
    const n = nodes.length;
    if (this.fxBuf.length < n) {
      this.fxBuf = new Float64Array(n);
      this.fyBuf = new Float64Array(n);
      this.fzBuf = new Float64Array(n);
    }
    const fx = this.fxBuf;
    const fy = this.fyBuf;
    const fz = this.fzBuf;
    fx.fill(0);
    fy.fill(0);
    fz.fill(0);

    // ── 引力：边弹簧（三维距离）────────────────────────────────────
    for (const e of this.edges) {
      const a = nodes[e.a];
      const b = nodes[e.b];
      let dx = b.x - a.x;
      let dy = b.y - a.y;
      let dz = b.z - a.z;
      let d = Math.sqrt(dx * dx + dy * dy + dz * dz);
      if (d < 0.01) {
        dx = Math.random() - 0.5;
        dy = Math.random() - 0.5;
        dz = Math.random() - 0.5;
        d = 0.01;
      }
      const target = BASE_DISTANCE[e.kind] / (1 + Math.log1p(Math.max(e.w, 0)));
      const k = gravity * (0.5 + Math.min(e.w, 20) * 0.05) * 0.25;
      const f = k * (d - target);
      const ux = dx / d;
      const uy = dy / d;
      const uz = dz / d;
      fx[e.a] += ux * f;
      fy[e.a] += uy * f;
      fz[e.a] += uz * f;
      fx[e.b] -= ux * f;
      fy[e.b] -= uy * f;
      fz[e.b] -= uz * f;
    }

    // ── 电荷斥力：近距离 1/d²，远距离 1/d（三维距离）──────────────
    // 只对网格邻域内的节点对计算，超出 REPULSION_CUTOFF 的本来就不受力
    const switchR = Math.sqrt(Math.max(repulsion, 0.01)) * 40;
    this.collectPairs(REPULSION_CUTOFF, REPULSION_CUTOFF);
    {
      const pa = this.pairsA;
      const pb = this.pairsB;
      for (let p = 0; p < pa.length; p += 1) {
        const i = pa[p];
        const j = pb[p];
        const a = nodes[i];
        const b = nodes[j];
        let dx = b.x - a.x;
        let dy = b.y - a.y;
        let dz = b.z - a.z;
        let d2 = dx * dx + dy * dy + dz * dz;
        if (d2 > REPULSION_CUTOFF * REPULSION_CUTOFF) continue;
        if (d2 < 1) {
          dx = Math.random() - 0.5;
          dy = Math.random() - 0.5;
          dz = Math.random() - 0.5;
          d2 = 1;
        }
        const d = Math.sqrt(d2);
        // 同云团内的节点斥力略弱，让云团内部更紧凑；跨云团斥力更强，云团之间分得开
        const sameCloud = a.cloud === b.cloud;
        const q = a.charge * b.charge * repulsion * (sameCloud ? 0.6 : 1.4);
        // 近距离 1/d²，远距离 1/d：在 switchR 处两段相等且连续
        let mag = d < switchR ? q / d2 : q / (d * switchR);
        // 超出作用半径后线性衰减到 0
        if (d > REPULSION_RANGE) {
          mag *= Math.max(0, 1 - (d - REPULSION_RANGE) / (REPULSION_CUTOFF - REPULSION_RANGE));
        }
        const ux = dx / d;
        const uy = dy / d;
        const uz = dz / d;
        fx[i] -= ux * mag;
        fy[i] -= uy * mag;
        fz[i] -= uz * mag;
        fx[j] += ux * mag;
        fy[j] += uy * mag;
        fz[j] += uz * mag;
      }
    }

    // ── 向心力：节点拉向云团锚点（锚点固定，平面内）──────────────
    for (let i = 0; i < n; i += 1) {
      const node = nodes[i];
      const ai = this.anchorIndex.get(node.cloud);
      if (ai === undefined) continue;
      const anchor = this.anchors[ai];
      const dx = anchor.x - node.x;
      const dy = anchor.y - node.y;
      const d = Math.hypot(dx, dy) || 1;
      // 超出云团半径才拉回，半径内只给很弱的向心，让引力主导内部结构。
      // 超出部分的拉力要足够硬：否则被引力拽出云团的节点会赖在外面不走。
      const excess = Math.max(0, d - anchor.radius);
      // 超出半径后拉力要足够硬：否则被引力拽出云团的节点会赖在外面不走。
      // 系数 8 是实测出来的：4 太软，12 会让体系在边界上震荡不收敛。
      const pull = centripetal * (0.15 * d + excess * 8);
      fx[i] += (dx / d) * pull;
      fy[i] += (dy / d) * pull;
      // 高度方向：拉回自己那一层，保持"链首在上、链尾在下"的分层
      fz[i] += (node.layerZ - node.z) * centripetal * 3;
    }

    // ── 积分：半隐式欧拉 + 速度上限 + 阻尼 ────────────────────────
    let maxSpeed = 0;
    for (let i = 0; i < n; i += 1) {
      const node = nodes[i];
      if (node.fixed) continue;
      node.vx = (node.vx + fx[i]) * damping;
      node.vy = (node.vy + fy[i]) * damping;
      node.vz = (node.vz + fz[i]) * damping;
      const speed = Math.sqrt(node.vx * node.vx + node.vy * node.vy + node.vz * node.vz);
      if (speed > MAX_SPEED) {
        const s = MAX_SPEED / speed;
        node.vx *= s;
        node.vy *= s;
        node.vz *= s;
      }
      node.x += node.vx;
      node.y += node.vy;
      node.z += node.vz;
      maxSpeed = Math.max(
        maxSpeed,
        Math.sqrt(node.vx * node.vx + node.vy * node.vy + node.vz * node.vz)
      );
    }

    // ── 最小间距：硬约束，直接修正位置（不经过速度，避免和弹簧力打架）──
    // 只作用于同一层的节点：链首层和链尾层之间本来就隔着 LAYER_GAP。
    // 迭代两轮：一轮修正后可能又和别的节点挤上，第二轮兜底。
    for (let pass = 0; pass < 2; pass += 1) {
      this.collectPairs(MIN_SEPARATION, MIN_SEPARATION);
      const pa = this.pairsA;
      const pb = this.pairsB;
      for (let p = 0; p < pa.length; p += 1) {
        const a = nodes[pa[p]];
        const b = nodes[pb[p]];
        if (a.fixed || b.fixed || a.layerZ !== b.layerZ) continue;
        let dx = b.x - a.x;
        let dy = b.y - a.y;
        let d = Math.hypot(dx, dy);
        if (d >= MIN_SEPARATION) continue;
        if (d < 0.01) {
          dx = Math.random() - 0.5;
          dy = Math.random() - 0.5;
          d = 0.01;
        }
        const push = (MIN_SEPARATION - d) / 2;
        const ux = dx / d;
        const uy = dy / d;
        a.x -= ux * push;
        a.y -= uy * push;
        b.x += ux * push;
        b.y += uy * push;
      }
    }

    this.energy = maxSpeed;
    return maxSpeed;
  }

  /** 节点位置写回布局的 NodePos（渲染用） */
  syncTo(nodes: CloudNode[]) {
    for (const node of nodes) {
      const i = this.index.get(node.id);
      if (i === undefined) continue;
      node.x = this.nodes[i].x;
      node.y = this.nodes[i].y;
      node.z = this.nodes[i].z;
    }
  }
}
