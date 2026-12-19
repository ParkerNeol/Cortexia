'use client';

import {
  DIMENSIONS,
  DOMAIN_ORDER,
  type ChainData,
  type ChainHeadView,
  type ChainTailView,
} from '@/lib/chain-types';

// ---------------------------------------------------------------------------
// 配色
// ---------------------------------------------------------------------------

/** 维度配色，与 DIMENSIONS 的 key 对应 */
export const DIMENSION_COLORS: Record<string, string> = {
  values: '#c084fc',
  social: '#f472b6',
  profile: '#fbbf24',
  knowledge: '#00d4ff',
  expert: '#f59e0b',
  timeline: '#34d399',
  emotion: '#fb7185',
  decision: '#60a5fa',
  body: '#a3e635',
  project: '#ff6b35',
};

/** knowledge 内部按学科领域分区时用的配色 */
export const DOMAIN_COLORS: Record<string, string> = {
  计算机: '#00d4ff',
  物理: '#c084fc',
  光学: '#34d399',
  数学: '#fbbf24',
  电子: '#fb7185',
  知识管理: '#a3e635',
  随笔: '#f472b6',
  其他: '#94a3b8',
};

export const TAIL_COLOR = '#00ff88';
export const GRAVITY_COLOR = '#ff6b35';
export const CROSS_GRAVITY_COLOR = '#ffd166';

// ---------------------------------------------------------------------------
// 布局
// ---------------------------------------------------------------------------

export type LayoutMode = 'partition' | 'timeline';

export interface NodePos {
  id: string;
  label: string;
  type: 'head' | 'tail';
  connections: number;
  dimension: string;
  recallPolicy: string;
  /** 所属分区（维度或学科领域） */
  partition: string;
  x: number;
  y: number;
  r: number;
}

export interface PartitionBox {
  key: string;
  label: string;
  color: string;
  x: number;
  y: number;
  w: number;
  h: number;
  heads: number;
  tails: number;
}

export interface GraphLayout {
  width: number;
  height: number;
  nodes: NodePos[];
  nodeMap: Map<string, NodePos>;
  boxes: PartitionBox[];
}

export interface LayoutOptions {
  /** 分区依据：按维度，或把 knowledge 再拆成学科领域 */
  partitionBy: 'dimension' | 'domain';
  /** 只显示这些维度（空集合 = 全部） */
  visibleDimensions: Set<string>;
  /** 只显示这些学科领域（空集合 = 全部） */
  visibleDomains: Set<string>;
  /** 最多显示多少个链首 / 链尾 */
  maxHeads: number;
  maxTails: number;
}

function headPartition(head: ChainHeadView, by: 'dimension' | 'domain'): string {
  if (by === 'domain' && head.dimension === 'knowledge') {
    return head.domain || '未归类';
  }
  return head.dimension;
}

function tailPartition(
  tail: ChainTailView,
  heads: Map<string, ChainHeadView>,
  by: 'dimension' | 'domain'
): string {
  if (by === 'domain') {
    // 链尾的领域：挂载链首里出现最多的领域；笔记链尾优先用笔记自己的领域
    if (tail.isNote && tail.domain) return tail.domain;
    const counts = new Map<string, number>();
    for (const hid of tail.headIds) {
      const h = heads.get(hid);
      if (!h) continue;
      const p = headPartition(h, by);
      counts.set(p, (counts.get(p) ?? 0) + 1);
    }
    const best = [...counts.entries()].sort((a, b) => b[1] - a[1])[0];
    return best ? best[0] : '未归类';
  }
  return tail.primaryDimension;
}

function partitionColor(key: string, by: 'dimension' | 'domain'): string {
  if (by === 'domain') return DOMAIN_COLORS[key] ?? '#94a3b8';
  return DIMENSION_COLORS[key] ?? '#94a3b8';
}

function partitionLabel(key: string, by: 'dimension' | 'domain'): string {
  if (by === 'domain') return key;
  return DIMENSIONS[key] ?? key;
}

function partitionRank(key: string, by: 'dimension' | 'domain'): number {
  if (by === 'domain') {
    const i = DOMAIN_ORDER.indexOf(key);
    return i === -1 ? DOMAIN_ORDER.length : i;
  }
  const i = Object.keys(DIMENSIONS).indexOf(key);
  return i === -1 ? Object.keys(DIMENSIONS).length : i;
}

/**
 * 分区布局：每个分区一个矩形，链首沿矩形内圈排，链尾沿外圈排。
 * 分区之间按面积大小排成网格，大分区占大格子。
 */
export function buildPartitionLayout(data: ChainData, opts: LayoutOptions): GraphLayout {
  const headMap = new Map(data.heads.map((h) => [h.id, h]));

  const headsByPartition = new Map<string, ChainHeadView[]>();
  for (const h of data.heads) {
    if (!opts.visibleDimensions.has(h.dimension)) continue;
    if (h.dimension === 'knowledge' && opts.partitionBy === 'domain' && opts.visibleDomains.size > 0) {
      if (!opts.visibleDomains.has(h.domain || '未归类')) continue;
    }
    const key = headPartition(h, opts.partitionBy);
    const list = headsByPartition.get(key) ?? [];
    list.push(h);
    headsByPartition.set(key, list);
  }

  const tailsByPartition = new Map<string, ChainTailView[]>();
  for (const t of data.tails) {
    if (!opts.visibleDimensions.has(t.primaryDimension)) continue;
    const key = tailPartition(t, headMap, opts.partitionBy);
    if (opts.partitionBy === 'domain' && opts.visibleDomains.size > 0) {
      if (!opts.visibleDomains.has(key)) continue;
    }
    const list = tailsByPartition.get(key) ?? [];
    list.push(t);
    tailsByPartition.set(key, list);
  }

  // 每个分区按连接数取前 N，保证小分区不被大分区挤掉
  const keys = [...new Set([...headsByPartition.keys(), ...tailsByPartition.keys()])].sort(
    (a, b) => partitionRank(a, opts.partitionBy) - partitionRank(b, opts.partitionBy) || a.localeCompare(b)
  );

  const perHeads = Math.max(4, Math.floor(opts.maxHeads / Math.max(keys.length, 1)));
  const perTails = Math.max(4, Math.floor(opts.maxTails / Math.max(keys.length, 1)));

  const items = keys.map((key) => {
    const heads = (headsByPartition.get(key) ?? [])
      .slice()
      .sort((a, b) => b.tailCount - a.tailCount)
      .slice(0, perHeads);
    const tails = (tailsByPartition.get(key) ?? [])
      .slice()
      .sort((a, b) => b.connectionCount - a.connectionCount)
      .slice(0, perTails);
    const weight = heads.length + tails.length;
    return { key, heads, tails, weight };
  });

  const total = items.reduce((sum, it) => sum + it.weight, 0) || 1;
  const width = 1400;
  const gap = 18;
  // 每个节点大致需要的面积，决定画布高度
  const cell = 24;
  const area = total * cell * cell * 2.2;
  const height = Math.max(760, Math.round(area / width));

  // 按权重切行：每行高度正比于该行分区权重之和
  const rows: typeof items[] = [];
  let row: typeof items = [];
  let rowWeight = 0;
  const targetRowWeight = total / Math.max(1, Math.round(Math.sqrt(total / 60)));
  for (const it of items) {
    row.push(it);
    rowWeight += it.weight;
    if (rowWeight >= targetRowWeight) {
      rows.push(row);
      row = [];
      rowWeight = 0;
    }
  }
  if (row.length) rows.push(row);

  const rowWeights = rows.map((r) => r.reduce((s, it) => s + it.weight, 0) || 1);
  const rowWeightSum = rowWeights.reduce((a, b) => a + b, 0) || 1;

  const nodes: NodePos[] = [];
  const boxes: PartitionBox[] = [];
  let y = 0;
  rows.forEach((r, ri) => {
    const rowH = (height * rowWeights[ri]) / rowWeightSum;
    const rw = rowWeights[ri];
    let x = 0;
    for (const it of r) {
      const w = (width * it.weight) / rw;
      const boxX = x + gap / 2;
      const boxY = y + gap / 2;
      const boxW = w - gap;
      const boxH = rowH - gap;
      const color = partitionColor(it.key, opts.partitionBy);
      boxes.push({
        key: it.key,
        label: partitionLabel(it.key, opts.partitionBy),
        color,
        x: boxX,
        y: boxY,
        w: boxW,
        h: boxH,
        heads: it.heads.length,
        tails: it.tails.length,
      });

      const cx = boxX + boxW / 2;
      const cy = boxY + boxH / 2;
      const headR = Math.max(10, Math.min(boxW, boxH) * 0.26);
      const tailR = Math.max(headR + 14, Math.min(boxW, boxH) * 0.46);

      it.heads.forEach((h, i) => {
        const angle = -Math.PI / 2 + (Math.PI * 2 * i) / Math.max(it.heads.length, 1);
        nodes.push({
          id: h.id,
          label: h.keyword,
          type: 'head',
          connections: h.tailCount,
          dimension: h.dimension,
          recallPolicy: h.recallPolicy,
          partition: it.key,
          x: cx + Math.cos(angle) * headR,
          y: cy + Math.sin(angle) * headR,
          r: Math.min(9 + Math.sqrt(h.tailCount) * 1.6, 18),
        });
      });
      it.tails.forEach((t, i) => {
        const angle =
          -Math.PI / 2 + (Math.PI * 2 * i) / Math.max(it.tails.length, 1) + Math.PI / Math.max(it.tails.length, 1);
        nodes.push({
          id: t.id,
          label: t.title,
          type: 'tail',
          connections: t.connectionCount,
          dimension: t.primaryDimension,
          recallPolicy: 'auto',
          partition: it.key,
          x: cx + Math.cos(angle) * tailR,
          y: cy + Math.sin(angle) * tailR,
          r: Math.min(4 + Math.sqrt(t.connectionCount) * 1.2, 9),
        });
      });

      x += w;
    }
    y += rowH;
  });

  return { width, height, nodes, nodeMap: new Map(nodes.map((n) => [n.id, n])), boxes };
}

/**
 * 时间轴布局：横轴是 created_at，纵轴是分区。
 * 同一天创建的链尾在纵向上错开，避免叠成一团。
 */
export function buildTimelineLayout(data: ChainData, opts: LayoutOptions): GraphLayout {
  const headMap = new Map(data.heads.map((h) => [h.id, h]));
  const tails = data.tails.filter((t) => {
    if (!opts.visibleDimensions.has(t.primaryDimension)) return false;
    const key = tailPartition(t, headMap, opts.partitionBy);
    if (opts.partitionBy === 'domain' && opts.visibleDomains.size > 0) {
      if (!opts.visibleDomains.has(key)) return false;
    }
    return true;
  });

  const times = tails
    .map((t) => (t.createdAt ? new Date(t.createdAt).getTime() : NaN))
    .filter((v) => Number.isFinite(v));
  const minT = times.length ? Math.min(...times) : Date.now() - 86_400_000;
  const maxT = times.length ? Math.max(...times) : Date.now();
  const span = Math.max(maxT - minT, 86_400_000);

  // 时间轴车道：按维度分，领域模式下 knowledge 车道再按学科领域拆开
  const laneOf = (t: ChainTailView): string => {
    if (opts.partitionBy !== 'domain') return t.primaryDimension;
    if (t.primaryDimension !== 'knowledge') return DIMENSIONS[t.primaryDimension] ?? t.primaryDimension;
    return tailPartition(t, headMap, 'domain');
  };
  const lanes = [...new Set(tails.map(laneOf))].sort((a, b) => {
    const ia = opts.partitionBy === 'domain' ? DOMAIN_ORDER.indexOf(a) : Object.keys(DIMENSIONS).indexOf(a);
    const ib = opts.partitionBy === 'domain' ? DOMAIN_ORDER.indexOf(b) : Object.keys(DIMENSIONS).indexOf(b);
    const ra = ia === -1 ? 99 : ia;
    const rb = ib === -1 ? 99 : ib;
    return ra - rb || a.localeCompare(b);
  });

  const width = 1400;
  const left = 120;
  const right = 30;
  const top = 40;
  const laneH = Math.max(60, Math.min(140, 640 / Math.max(lanes.length, 1)));
  const height = top + laneH * lanes.length + 40;
  const usable = width - left - right;

  const laneIndex = new Map(lanes.map((k, i) => [k, i]));
  const dayCount = new Map<string, number>();

  const nodes: NodePos[] = [];
  const boxes: PartitionBox[] = [];
  lanes.forEach((key, i) => {
    boxes.push({
      key,
      label: partitionLabel(key, opts.partitionBy),
      color: partitionColor(key, opts.partitionBy),
      x: 0,
      y: top + i * laneH,
      w: width,
      h: laneH,
      heads: 0,
      tails: tails.filter((t) => laneOf(t) === key).length,
    });
  });

  for (const t of tails) {
    const key = laneOf(t);
    const lane = laneIndex.get(key) ?? 0;
    const ts = t.createdAt ? new Date(t.createdAt).getTime() : NaN;
    const ratio = Number.isFinite(ts) ? (ts - minT) / span : 1;
    const dayKey = `${key}|${(t.createdAt ?? '').slice(0, 10)}`;
    const n = dayCount.get(dayKey) ?? 0;
    dayCount.set(dayKey, n + 1);
    // 同一天的点在车道内上下错开
    const jitter = ((n % 7) - 3) * (laneH / 16);
    nodes.push({
      id: t.id,
      label: t.title,
      type: 'tail',
      connections: t.connectionCount,
      dimension: t.primaryDimension,
      recallPolicy: 'auto',
      partition: key,
      x: left + ratio * usable,
      y: top + lane * laneH + laneH / 2 + jitter,
      r: Math.min(4 + Math.sqrt(t.connectionCount) * 1.2, 10),
    });
  }

  return { width, height, nodes, nodeMap: new Map(nodes.map((n) => [n.id, n])), boxes };
}
