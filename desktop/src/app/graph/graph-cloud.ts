'use client';

/**
 * 云团布局：物理引擎的初始位置 + 云团锚点。
 *
 * 云团 = 笔记的一级目录（知识/<目录>/），会话链尾归入「会话」云团。
 * 每个云团是一个圆：核心链首在内圈，普通链首居中，链尾在外圈。
 * 云团本身按面积排成网格，同领域相邻，给物理引擎一个稳定的起点。
 */

import {
  type ChainData,
  type ChainHeadView,
  type ChainTailView,
} from '@/lib/chain-types';
import { DOMAIN_COLORS, DIMENSION_COLORS, TAIL_COLOR } from './graph-layout';

/** 所有节点统一半径：链首链尾一样大，视觉上更干净，物理上也更稳定 */
export const NODE_RADIUS = 6;

/** 云团核心链首门槛：在某目录下挂载 >= N 篇笔记 */
export const CLOUD_CORE_MIN = 10;

/** 链首层与链尾层的间距（三维分层：莲叶在水面，藕在淤泥） */
export const LAYER_GAP = 190;
/** 同层节点在高度方向上的厚度：避免两层像两块板子 */
export const LAYER_THICKNESS = 46;

/** 会话链尾的云团名 */
export const SESSION_CLOUD = '会话';
/** 挂不上核心链首的笔记 */
export const UNASSIGNED_CLOUD = '未归类';

export interface CloudNode {
  id: string;
  label: string;
  type: 'head' | 'tail';
  /** head 的 role：core = 云团核心链首 */
  role: 'core' | 'head' | 'tail';
  connections: number;
  dimension: string;
  recallPolicy: string;
  /** 所属云团 */
  cloud: string;
  /** 学科领域（颜色分组用） */
  domain: string;
  x: number;
  y: number;
  /** 层高：链首层在上（正值），链尾层在下（负值） */
  z: number;
  r: number;
  /** 电荷量：斥力用 */
  charge: number;
  /** 是否被用户钉住（不受物理引擎影响） */
  pinned: boolean;
}

export interface CloudBox {
  key: string;
  label: string;
  domain: string;
  color: string;
  x: number;
  y: number;
  /** 云团中心高度：链首层与链尾层各一个框 */
  z: number;
  w: number;
  h: number;
  heads: number;
  tails: number;
  cx: number;
  cy: number;
}

export interface CloudLayout {
  width: number;
  height: number;
  nodes: CloudNode[];
  nodeMap: Map<string, CloudNode>;
  boxes: CloudBox[];
  /** 云团锚点：云团名 → 中心 */
  anchors: Map<string, { x: number; y: number }>;
  /** 云团半径：云团名 → 半径 */
  radii: Map<string, number>;
  /** 链首层高度（正）与链尾层高度（负） */
  headZ: number;
  tailZ: number;
}

export interface CloudLayoutOptions {
  visibleDimensions: Set<string>;
  /** 只显示这些云团（空集合 = 全部） */
  visibleClouds: Set<string>;
  maxHeads: number;
  maxTails: number;
  /** 核心链首斥力加成 */
  coreBoost?: number;
}

/** 云团配色：所属领域的颜色，同领域内按序号微调亮度 */
function cloudColor(domain: string, indexInDomain: number): string {
  const base = DOMAIN_COLORS[domain] ?? '#94a3b8';
  if (indexInDomain === 0) return base;
  // 同领域第 2、3 个云团：往暗/亮各偏一点，肉眼可区分
  const shift = indexInDomain % 2 === 1 ? 0.72 : 1.28;
  const hex = base.replace('#', '');
  const r = Math.min(255, Math.round(parseInt(hex.slice(0, 2), 16) * shift));
  const g = Math.min(255, Math.round(parseInt(hex.slice(2, 4), 16) * shift));
  const b = Math.min(255, Math.round(parseInt(hex.slice(4, 6), 16) * shift));
  return `#${r.toString(16).padStart(2, '0')}${g.toString(16).padStart(2, '0')}${b
    .toString(16)
    .padStart(2, '0')}`;
}

/** 链首的主云团：挂载笔记最多的目录；没有笔记挂载返回空串 */
function headPrimaryCloud(head: ChainHeadView): string {
  let best = '';
  let bestCount = 0;
  for (const [folder, count] of Object.entries(head.folderDegree)) {
    if (count > bestCount) {
      best = folder;
      bestCount = count;
    }
  }
  return best;
}

/** 链首是不是某个云团的核心 */
export function isCloudCore(head: ChainHeadView, cloud: string): boolean {
  return (head.folderDegree[cloud] ?? 0) >= CLOUD_CORE_MIN;
}

/** 节点颜色：核心链首用云团色，普通链首用维度色，链尾用绿色 */
export function cloudNodeColor(node: CloudNode, boxes: CloudBox[]): string {
  if (node.type === 'tail') return TAIL_COLOR;
  if (node.role === 'core') {
    const box = boxes.find((b) => b.key === `${node.cloud}::head`);
    return box?.color ?? DIMENSION_COLORS[node.dimension] ?? '#00d4ff';
  }
  return DIMENSION_COLORS[node.dimension] ?? '#00d4ff';
}

/**
 * 链尾的云团归属。
 * - 笔记链尾：自己的目录
 * - 会话链尾：会话云团
 */
export function buildCloudLayout(data: ChainData, opts: CloudLayoutOptions): CloudLayout {
  const headMap = new Map(data.heads.map((h) => [h.id, h]));

  // 0. 链首主云团缓存：每个链尾都要查，不缓存的话
  //    1559 个链尾 × 每个链首的 folderDegree 遍历，会卡住主线程好几秒
  const primaryCache = new Map<string, string>();
  const primaryOf = (h: ChainHeadView) => {
    let p = primaryCache.get(h.id);
    if (p === undefined) {
      p = headPrimaryCloud(h);
      primaryCache.set(h.id, p);
    }
    return p;
  };
  const isCoreOf = (h: ChainHeadView, cloud: string) =>
    (h.folderDegree[cloud] ?? 0) >= CLOUD_CORE_MIN;

  // 1. 收集每个云团的链首与链尾
  const headsByCloud = new Map<string, ChainHeadView[]>();
  for (const h of data.heads) {
    if (!opts.visibleDimensions.has(h.dimension)) continue;
    // 没挂过笔记的链首是会话里提取的，归到「会话」云团；
    // 否则它们会被丢掉，会话链尾在图上就成了没有链首的孤立点。
    const cloud = primaryOf(h) || SESSION_CLOUD;
    if (opts.visibleClouds.size > 0 && !opts.visibleClouds.has(cloud)) continue;
    const list = headsByCloud.get(cloud) ?? [];
    list.push(h);
    headsByCloud.set(cloud, list);
  }

  const tailsByCloud = new Map<string, ChainTailView[]>();
  for (const t of data.tails) {
    if (!opts.visibleDimensions.has(t.primaryDimension)) continue;
    let cloud: string;
    if (!t.folder) {
      cloud = SESSION_CLOUD;
    } else if (
      t.headIds.some((hid) => {
        const h = headMap.get(hid);
        return h ? isCoreOf(h, t.folder) : false;
      })
    ) {
      // 目录本身有核心链首 → 目录就是云团
      cloud = t.folder;
    } else {
      // 软归属：标题/摘要命中核心关键词
      const text = `${t.title} ${t.summary}`.toLowerCase();
      let best = '';
      let bestScore = 0;
      for (const hid of t.headIds) {
        const h = headMap.get(hid);
        if (!h) continue;
        const primary = primaryOf(h);
        if (!primary) continue;
        const count = h.folderDegree[primary] ?? 0;
        if (count < CLOUD_CORE_MIN) continue;
        if (!text.includes(h.keyword.toLowerCase())) continue;
        if (count > bestScore) {
          bestScore = count;
          best = primary;
        }
      }
      if (!best) {
        // 按挂载的核心链首归属
        let bestCount = 0;
        for (const hid of t.headIds) {
          const h = headMap.get(hid);
          if (!h) continue;
          const primary = primaryOf(h);
          if (!primary) continue;
          const count = h.folderDegree[primary] ?? 0;
          if (count < CLOUD_CORE_MIN) continue;
          if (count > bestCount) {
            bestCount = count;
            best = primary;
          }
        }
      }
      cloud = best || UNASSIGNED_CLOUD;
    }
    if (opts.visibleClouds.size > 0 && !opts.visibleClouds.has(cloud)) continue;
    const list = tailsByCloud.get(cloud) ?? [];
    list.push(t);
    tailsByCloud.set(cloud, list);
  }

  // 2. 云团列表：按（领域, 笔记数）排序，同领域相邻
  const cloudNames = [...new Set([...headsByCloud.keys(), ...tailsByCloud.keys()])];
  const domainOf = (cloud: string) =>
    cloud === SESSION_CLOUD ? '会话' : (data.clouds[cloud]?.domain ?? '其他');
  /** 云团颜色缓存：同领域内按出现序号微调亮度 */
  const cloudColorOf = new Map<string, string>();
  const domainCount = new Map<string, number>();
  const colorFor = (cloud: string) => {
    let c = cloudColorOf.get(cloud);
    if (c === undefined) {
      const d = domainOf(cloud);
      const idx = domainCount.get(d) ?? 0;
      domainCount.set(d, idx + 1);
      c = cloudColor(d, idx);
      cloudColorOf.set(cloud, c);
    }
    return c;
  };
  const domainRank = (d: string) => {
    const order = ['计算机', '物理', '光学', '数学', '电子', '知识管理', '随笔', '其他', '会话'];
    const i = order.indexOf(d);
    return i === -1 ? order.length : i;
  };
  cloudNames.sort((a, b) => {
    const da = domainOf(a);
    const db = domainOf(b);
    return (
      domainRank(da) - domainRank(db) ||
      (tailsByCloud.get(b)?.length ?? 0) - (tailsByCloud.get(a)?.length ?? 0) ||
      a.localeCompare(b)
    );
  });

  // 3. 每个云团按连接数取前 N，保证小云团不被大云团挤掉。
  //    名额按云团规模加权：大云团多给几个，小云团至少 2 个，避免 159 个云团
  //    平均分名额后每个只剩一两个节点、云团之间挤成一团。
  const headBudget = opts.maxHeads;
  const tailBudget = opts.maxTails;
  const totalHeads = cloudNames.reduce((s, c) => s + (headsByCloud.get(c)?.length ?? 0), 0) || 1;
  const totalTails = cloudNames.reduce((s, c) => s + (tailsByCloud.get(c)?.length ?? 0), 0) || 1;
  const quota = (size: number, total: number, budget: number, min: number) =>
    Math.max(min, Math.round((size / total) * budget));
  const items = cloudNames.map((cloud) => {
    const allHeads = headsByCloud.get(cloud) ?? [];
    const allTails = tailsByCloud.get(cloud) ?? [];
    const heads = allHeads
      .slice()
      .sort(
        (a, b) =>
          (b.folderDegree[cloud] ?? 0) - (a.folderDegree[cloud] ?? 0) ||
          b.tailCount - a.tailCount
      )
      .slice(0, quota(allHeads.length, totalHeads, headBudget, 2));
    const tails = allTails
      .slice()
      .sort((a, b) => b.connectionCount - a.connectionCount)
      .slice(0, quota(allTails.length, totalTails, tailBudget, 3));
    return { cloud, heads, tails, weight: heads.length + tails.length };
  });

  // 4. 云团排布：力导向散开。
  //    每个云团一个圆，半径按节点数开方（面积 ∝ 节点数）。初始位置按领域分组撒在
  //    一个圆盘上，然后跑力导向：云团之间斥力、向中心弱引力、重叠时硬推开。
  //    结果是不规则但互不重叠的团簇，比矩形网格自然得多。
  //    云团位置在这里定死，物理引擎只负责云团内部，不再移动云团本身。
  const CELL_PX = 34;
  const gap = 18;

  const radiusOf = (it: (typeof items)[number]) => Math.sqrt(it.weight) * CELL_PX * 0.62;
  const cloudRadii = items.map(radiusOf);
  const radiusSum = cloudRadii.reduce((a, b) => a + b, 0) || 1;
  // 画布面积按云团总面积放大，给力导向留出散开的余地
  const canvasArea = Math.PI * radiusSum * radiusSum * 2.4;
  const width = Math.max(1600, Math.round(Math.sqrt(canvasArea * 1.6)));
  const height = Math.max(900, Math.round(canvasArea / width));

  // 初始位置：按领域分组，每组撒在一个扇区里，避免同领域的云团一开始就叠在一起
  const domainGroups = new Map<string, number[]>();
  items.forEach((it, i) => {
    const d = domainOf(it.cloud);
    const list = domainGroups.get(d) ?? [];
    list.push(i);
    domainGroups.set(d, list);
  });
  const groupKeys = [...domainGroups.keys()];
  const pos = items.map(() => ({ x: 0, y: 0 }));
  groupKeys.forEach((d, gi) => {
    const members = domainGroups.get(d) ?? [];
    const baseAngle = (Math.PI * 2 * gi) / Math.max(groupKeys.length, 1);
    members.forEach((idx, mi) => {
      const r = radiusOf(items[idx]);
      const spread = Math.sqrt(mi + 1) * r * 1.6;
      const angle = baseAngle + mi * 2.4;
      pos[idx] = {
        x: width / 2 + Math.cos(angle) * spread,
        y: height / 2 + Math.sin(angle) * spread,
      };
    });
  });

  // 力导向迭代：斥力 + 向心 + 硬推开重叠
  const cx0 = width / 2;
  const cy0 = height / 2;
  for (let iter = 0; iter < 260; iter += 1) {
    const fx = new Float64Array(items.length);
    const fy = new Float64Array(items.length);
    for (let i = 0; i < items.length; i += 1) {
      for (let j = i + 1; j < items.length; j += 1) {
        let dx = pos[j].x - pos[i].x;
        let dy = pos[j].y - pos[i].y;
        let d = Math.hypot(dx, dy);
        if (d < 0.5) {
          dx = Math.random() - 0.5;
          dy = Math.random() - 0.5;
          d = 0.5;
        }
        const want = cloudRadii[i] + cloudRadii[j] + gap;
        // 重叠时硬推开，不重叠时只有很弱的远距斥力
        const overlap = Math.max(0, want - d);
        const push = overlap * 0.5 + (cloudRadii[i] * cloudRadii[j]) / (d * d) * 0.6;
        const ux = dx / d;
        const uy = dy / d;
        fx[i] -= ux * push;
        fy[i] -= uy * push;
        fx[j] += ux * push;
        fy[j] += uy * push;
      }
    }
    for (let i = 0; i < items.length; i += 1) {
      // 向中心弱引力
      fx[i] += (cx0 - pos[i].x) * 0.002;
      fy[i] += (cy0 - pos[i].y) * 0.002;
      const speed = Math.hypot(fx[i], fy[i]);
      const cap = 14;
      if (speed > cap) {
        fx[i] = (fx[i] / speed) * cap;
        fy[i] = (fy[i] / speed) * cap;
      }
      pos[i].x += fx[i];
      pos[i].y += fy[i];
    }
  }

  // 迭代结束后按实际包围盒重新归一化到画布
  let minX = Infinity;
  let minY = Infinity;
  let maxX = -Infinity;
  let maxY = -Infinity;
  items.forEach((_, i) => {
    minX = Math.min(minX, pos[i].x - cloudRadii[i]);
    minY = Math.min(minY, pos[i].y - cloudRadii[i]);
    maxX = Math.max(maxX, pos[i].x + cloudRadii[i]);
    maxY = Math.max(maxY, pos[i].y + cloudRadii[i]);
  });
  const pad = 30;
  const spanX = maxX - minX || 1;
  const spanY = maxY - minY || 1;
  const finalWidth = Math.max(1600, Math.round(spanX + pad * 2));
  const finalHeight = Math.max(900, Math.round(spanY + pad * 2));
  const scale = Math.min(
    (finalWidth - pad * 2) / spanX,
    (finalHeight - pad * 2) / spanY
  );
  items.forEach((_, i) => {
    pos[i] = {
      x: (pos[i].x - minX) * scale + pad,
      y: (pos[i].y - minY) * scale + pad,
    };
  });

  const nodes: CloudNode[] = [];
  const boxes: CloudBox[] = [];
  const anchors = new Map<string, { x: number; y: number }>();
  const radii = new Map<string, number>();
  // 链首层在上、链尾层在下，以 z=0 为中间面
  const headZ = LAYER_GAP / 2;
  const tailZ = -LAYER_GAP / 2;

  items.forEach((it, i) => {
    const domain = domainOf(it.cloud);
    const color = colorFor(it.cloud);

    const cx = pos[i].x;
    const cy = pos[i].y;
    // 半径按节点数开方算，保证节点装得下：面积 ∝ 节点数
    const count = it.heads.length + it.tails.length;
    const radius = Math.max(20, Math.sqrt(count) * CELL_PX * 0.62 * scale);
    anchors.set(it.cloud, { x: cx, y: cy });
    radii.set(it.cloud, radius);
    // 三维分层：链首层在上（莲叶），链尾层在下（藕）。两层各一个框。
    boxes.push({
      key: `${it.cloud}::head`,
      label: it.cloud,
      domain,
      color,
      x: cx - radius,
      y: cy - radius,
      z: headZ,
      w: radius * 2,
      h: radius * 2,
      heads: it.heads.length,
      tails: 0,
      cx,
      cy,
    });
    boxes.push({
      key: `${it.cloud}::tail`,
      label: it.cloud,
      domain,
      color,
      x: cx - radius,
      y: cy - radius,
      z: tailZ,
      w: radius * 2,
      h: radius * 2,
      heads: 0,
      tails: it.tails.length,
      cx,
      cy,
    });

    const cores = it.heads.filter((h) => isCloudCore(h, it.cloud));
    const others = it.heads.filter((h) => !isCloudCore(h, it.cloud));
    const headR = radius * 0.72;
    const tailR = radius * 0.8;
    const golden = Math.PI * (3 - Math.sqrt(5));
    const coreBoost = opts.coreBoost ?? 1.8;
    // 层内厚度：同层节点在高度方向上有 ±LAYER_THICKNESS 的随机分布，避免两层像两块板子
    const jitterZ = () => (Math.random() - 0.5) * LAYER_THICKNESS;

    cores.forEach((h, ci) => {
      const angle = ci * golden;
      const rr = cores.length === 1 ? 0 : headR * Math.sqrt((ci + 0.5) / cores.length);
      nodes.push(
        makeHeadNode(
          h, it.cloud, domain,
          cx + Math.cos(angle) * rr, cy + Math.sin(angle) * rr, headZ + jitterZ(),
          true, coreBoost
        )
      );
    });
    others.forEach((h, oi) => {
      const angle = -Math.PI / 2 + (Math.PI * 2 * oi) / Math.max(others.length, 1);
      nodes.push(
        makeHeadNode(
          h, it.cloud, domain,
          cx + Math.cos(angle) * headR, cy + Math.sin(angle) * headR, headZ + jitterZ(),
          false, coreBoost
        )
      );
    });
    it.tails.forEach((t, ti) => {
      const angle =
        -Math.PI / 2 +
        (Math.PI * 2 * ti) / Math.max(it.tails.length, 1) +
        Math.PI / Math.max(it.tails.length, 1);
      const rr = tailR * (0.85 + 0.15 * ((ti * 7) % 5) / 4);
      nodes.push({
        id: t.id,
        label: t.title,
        type: 'tail',
        role: 'tail',
        connections: t.connectionCount,
        dimension: t.primaryDimension,
        recallPolicy: 'auto',
        cloud: it.cloud,
        domain,
        x: cx + Math.cos(angle) * rr,
        y: cy + Math.sin(angle) * rr,
        z: tailZ + jitterZ(),
        r: NODE_RADIUS,
        charge: 1 + 0.5 * Math.sqrt(t.connectionCount),
        pinned: false,
      });
    });
  });

  return {
    width: finalWidth,
    height: finalHeight,
    nodes,
    nodeMap: new Map(nodes.map((n) => [n.id, n])),
    boxes,
    anchors,
    radii,
    headZ,
    tailZ,
  };
}

function makeHeadNode(
  h: ChainHeadView,
  cloud: string,
  domain: string,
  x: number,
  y: number,
  z: number,
  core: boolean,
  coreBoost: number
): CloudNode {
  const baseCharge = 1 + Math.sqrt(h.tailCount);
  return {
    id: h.id,
    label: h.keyword,
    type: 'head',
    role: core ? 'core' : 'head',
    connections: h.tailCount,
    dimension: h.dimension,
    recallPolicy: h.recallPolicy,
    cloud,
    domain,
    x,
    y,
    z,
    r: NODE_RADIUS,
    charge: core ? baseCharge * coreBoost : baseCharge,
    pinned: false,
  };
}
