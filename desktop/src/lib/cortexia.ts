import fs from 'node:fs';
import path from 'node:path';
import { execFile } from 'node:child_process';
import { promisify } from 'node:util';
import { isArchivedLog } from './extraction-jobs';
import type { ProviderModel, ProviderModelMap } from './provider-models';
import { modelsToLegacy, normalizeProviderModels } from './provider-models';
import { ensureModelApis, normalizeApis, resolveApi } from './provider-apis';
import type { ProviderApi } from './provider-apis';

export type { ProviderModel, ProviderModelMap } from './provider-models';
export type { ProviderApi } from './provider-apis';

import {
  DIMENSIONS,
  DOMAIN_ORDER,
  DOMAIN_OTHER,
  type ChainHeadView,
  type ChainTailView,
  type ChainData,
} from './chain-types';

export {
  DIMENSIONS,
  DOMAIN_ORDER,
  DOMAIN_OTHER,
  type ChainHeadView,
  type ChainTailView,
  type ChainData,
} from './chain-types';

const execFileAsync = promisify(execFile);

/**
 * Cortexia 根目录。默认取 desktop 的上一级，
 * 也可以用 CORTEXIA_ROOT 环境变量显式指定。
 */
export const CORTEXIA_ROOT = (() => {
  const fromEnv = process.env.CORTEXIA_ROOT;
  if (fromEnv) return path.resolve(fromEnv);
  const cwd = process.cwd();
  return path.basename(cwd).toLowerCase() === 'cortexia-web'
    ? path.resolve(cwd, '..')
    : cwd;
})();

const CHAIN_DIR = path.join(CORTEXIA_ROOT, '.cortexia', 'chain_graph');
const CONFIG_FILE = path.join(CORTEXIA_ROOT, '.cortexia', 'config.json');
const ABSTRACT_FILE = path.join(CORTEXIA_ROOT, '.cortexia', 'note_abstracts.json');
const PREFERENCES_FILE = path.join(CORTEXIA_ROOT, '.cortexia', 'user_preferences.yml');
const PROJECT_DIR = path.join(CORTEXIA_ROOT, 'project');
const KNOWLEDGE_DIR = path.join(CORTEXIA_ROOT, '知识');
const OLD_PENDING_DIR = path.join(CORTEXIA_ROOT, '待处理');
const OLD_DONE_DIR = path.join(CORTEXIA_ROOT, '已处理');
const CONVERSATION_DIR = path.join(CORTEXIA_ROOT, '第三方会话记录');

// ---------------------------------------------------------------------------
// 基础工具
// ---------------------------------------------------------------------------

function readJson<T>(file: string, fallback: T): T {
  try {
    return JSON.parse(fs.readFileSync(file, 'utf8')) as T;
  } catch {
    return fallback;
  }
}

function readText(file: string, fallback = ''): string {
  try {
    return fs.readFileSync(file, 'utf8');
  } catch {
    return fallback;
  }
}

function listFiles(dir: string, ext?: string): string[] {
  try {
    return fs
      .readdirSync(dir, { withFileTypes: true })
      .filter((e) => e.isFile())
      .map((e) => path.join(dir, e.name))
      .filter((f) => (ext ? f.toLowerCase().endsWith(ext) : true));
  } catch {
    return [];
  }
}

function listDirs(dir: string): string[] {
  try {
    return fs
      .readdirSync(dir, { withFileTypes: true })
      .filter((e) => e.isDirectory())
      .map((e) => path.join(dir, e.name));
  } catch {
    return [];
  }
}

function countFiles(dir: string, ext: string): number {
  try {
    return fs.readdirSync(dir, { withFileTypes: true }).filter(
      (e) => e.isFile() && e.name.toLowerCase().endsWith(ext)
    ).length;
  } catch {
    return 0;
  }
}

function statIso(file: string): string | null {
  try {
    return fs.statSync(file).mtime.toISOString();
  } catch {
    return null;
  }
}

function daysSince(iso: string | null): number | null {
  if (!iso) return null;
  return (Date.now() - new Date(iso).getTime()) / 86_400_000;
}

// ---------------------------------------------------------------------------
// 链图
// ---------------------------------------------------------------------------

interface RawHead {
  id: string;
  keyword: string;
  aliases?: string[];
  dimension?: string;
  recall_policy?: string;
  created_at?: string;
  updated_at?: string;
}

interface RawTail {
  id: string;
  session_id: string;
  title?: string;
  summary?: string;
  content?: string;
  created_at?: string;
  source_path?: string;
  domain?: string;
}

type RawEdges = Record<string, string[]>;

interface RawCache {
  gravity?: Record<string, number>;
  pulse_lines?: Record<string, number>;
  relevance?: Record<string, number>;
}

/** 链图数据量上限：超出后截断，避免 1500+ 节点把页面和 JSON 拖垮 */
const MAX_GRAPH_HEADS = 400;
const MAX_GRAPH_TAILS = 400;
const MAX_GRAPH_EDGES = 4000;
const MAX_GRAVITY_EDGES = 2000;
const MAX_CROSS_GRAVITY_EDGES = 600;
const MAX_PULSE_LINES = 400;

export interface ChainLimits {
  heads: number;
  tails: number;
  edges: number;
  gravity: number;
  crossGravity: number;
  pulseLines: number;
}

const DEFAULT_LIMITS: ChainLimits = {
  heads: MAX_GRAPH_HEADS,
  tails: MAX_GRAPH_TAILS,
  edges: MAX_GRAPH_EDGES,
  gravity: MAX_GRAVITY_EDGES,
  crossGravity: MAX_CROSS_GRAVITY_EDGES,
  pulseLines: MAX_PULSE_LINES,
};

/** 全量上限：Canvas 渲染器能扛住几千个节点，图谱页用它换掉默认截断 */
export const FULL_GRAPH_LIMITS: ChainLimits = {
  heads: 4000,
  tails: 4000,
  edges: 40000,
  gravity: 8000,
  crossGravity: 2000,
  pulseLines: 2000,
};

/** 云团核心链首门槛：在某目录下挂载 >= N 篇笔记的链首才算该云团的核心 */
const CLOUD_CORE_MIN = 10;

/** 笔记链尾的一级目录（云团名）：知识/<目录>/<文件>.md → <目录> */
function noteFolder(sourcePath: string): string {
  if (!sourcePath) return '';
  const parts = sourcePath.replace(/\\/g, '/').split('/');
  return parts.length >= 2 ? parts[1] : '';
}

/** 目录名 → 学科领域。与 cortexia_note_import.FOLDER_DOMAIN 保持同一套规则 */
const FOLDER_DOMAIN: Record<string, string> = {
  物理学: '物理', 物理: '物理', 热学: '物理', 热力学: '物理', 量子力学: '物理',
  半导体物理: '物理', 电磁学: '物理', 材料科学: '物理', 天文学: '物理',
  物理光学: '光学', 光学: '光学', 几何光学: '光学', 光学工程: '光学',
  大气光学: '光学', 气动光学: '光学', 光学仿真: '光学', 光学系统: '光学',
  光学仪器: '光学', 光学波前重构: '光学',
  数学: '数学', 概率论: '数学', 数理统计: '数学', 复变函数: '数学', 微积分: '数学',
  线性代数: '数学', 统计学: '数学', 高等数学: '数学', 数学分析: '数学',
  泛函分析: '数学', 抽象代数: '数学', 几何学: '数学', 图论: '数学', 数值计算: '数学',
  电子工程: '电子', 模拟电路: '电子', 电磁场: '电子', 嵌入式开发: '电子',
  嵌入式系统: '电子', 电子学: '电子', 电子技术: '电子', 电路设计: '电子',
  电力电子: '电子', 微电子: '电子', 微电子学: '电子', 半导体: '电子',
  半导体技术: '电子', 信号与系统: '电子', 硬件设计: '电子', 硬件调试: '电子',
  硬件通信: '电子', 电子硬件: '电子', 电子硬件设计: '电子', 电子元器件管理: '电子',
  电子测试: '电子', 电子维修: '电子', 电源管理: '电子', 嵌入式硬件: '电子',
  工业相机: '电子', 精密测量: '电子', 智能控制: '电子', 嵌入式教学: '电子',
  Python: '计算机', Python编程: '计算机', Python开发: '计算机', 'Python 编程': '计算机',
  'Python 开发': '计算机', Python工程实践: '计算机', Python标准库: '计算机',
  MATLAB: '计算机', Git: '计算机', 版本控制: '计算机', 深度学习: '计算机',
  计算机科学: '计算机', 数据结构: '计算机', 编程: '计算机', 软件工程: '计算机',
  软件开发: '计算机', 数据可视化: '计算机', NumPy: '计算机', 计算机视觉: '计算机',
  并发编程: '计算机', 计算机基础: '计算机', 计算机技术: '计算机', 计算机数值: '计算机',
  机器学习: '计算机', 大语言模型: '计算机', 人工智能: '计算机', 神经网络: '计算机',
  Transformer: '计算机', Transformer架构: '计算机', 'C++': '计算机', 'C++编程': '计算机',
  Qt: '计算机', PySide6: '计算机', Matplotlib: '计算机', LaTeX: '计算机',
  ModelScope: '计算机', 本地AI部署: '计算机', 网络编程: '计算机', 系统编程: '计算机',
  操作系统快捷键: '计算机', 命令行: '计算机', 命令行工具: '计算机', 终端: '计算机',
  图像处理: '计算机', 信息检索: '计算机', 数据分析: '计算机', 数据处理: '计算机',
  数据格式: '计算机', 数学可视化: '计算机', 快捷键: '计算机', UI设计: '计算机',
  交互设计: '计算机', 'AI 交互设计': '计算机', AI交互设计: '计算机', 'AI Agent': '计算机',
  AI代理: '计算机', AI开发: '计算机', AI工具链整合: '计算机', 个人AI: '计算机',
  个人AI助手: '计算机', B站算法: '计算机', B站算法运营: '计算机', 系统架构: '计算机',
  系统架构设计: '计算机', 系统设计: '计算机', 系统调试: '计算机',
  知识管理: '知识管理', Cortexia开发: '知识管理', Cortexia架构: '知识管理',
  AI普及教育: '知识管理', 知识管理工具链: '知识管理',
  写作: '知识管理', 写作技巧: '知识管理', 写作方法论: '知识管理',
  学习策略: '知识管理', 学术写作工具: '知识管理', 决策: '知识管理',
  方法: '知识管理', 概念: '知识管理', 生产力工具: '知识管理', 效率工具: '知识管理',
  随笔: '随笔', 想法: '随笔', 灵感: '随笔',
};

const DOMAIN_NAMES = new Set(DOMAIN_ORDER);

/** 目录名 → 学科领域：映射表 > 领域名本身 > 关键词兜底 > 其他 */
function folderDomain(folder: string): string {
  if (!folder) return DOMAIN_OTHER;
  if (FOLDER_DOMAIN[folder]) return FOLDER_DOMAIN[folder];
  if (DOMAIN_NAMES.has(folder)) return folder;
  const low = folder.toLowerCase();
  if (
    ['python', 'git', 'matlab', 'numpy', 'c++', 'qt', 'latex', 'pyside', 'matplotlib',
      'transformer', 'ai', 'agent', '编程', '开发', '算法', '软件', '计算机', '深度学习',
      '数据结构', '可视化', '嵌入式', '并发', '前端', '后端', '数据库', '网络', '操作系统',
      'cortexia', 'ui', 'b站'].some((k) => low.includes(k))
  ) {
    return '计算机';
  }
  if (['大语言', 'llm', '机器学习', '神经网络'].some((k) => low.includes(k))) return '计算机';
  if (['物理', '热', '量子', '半导体'].some((k) => folder.includes(k))) return '物理';
  if (folder.includes('光')) return '光学';
  if (['数学', '代数', '几何', '概率', '统计', '微积分'].some((k) => folder.includes(k))) return '数学';
  if (['电子', '电路', '电磁', '硬件', '信号'].some((k) => folder.includes(k))) return '电子';
  return DOMAIN_OTHER;
}

/** 链首别名里的学科领域标记，如 "领域:物理" */
const DOMAIN_ALIAS_PREFIX = '领域:';

function headDomain(aliases: string[] | undefined): string {
  const tag = (aliases ?? []).find((a) => a.startsWith(DOMAIN_ALIAS_PREFIX));
  return tag ? tag.slice(DOMAIN_ALIAS_PREFIX.length) : '';
}

function domainRank(domain: string): number {
  const i = DOMAIN_ORDER.indexOf(domain);
  return i === -1 ? DOMAIN_ORDER.length : i;
}

export function getChain(limits?: Partial<ChainLimits>): ChainData {
  const L: ChainLimits = { ...DEFAULT_LIMITS, ...limits };
  const rawHeads = readJson<Record<string, RawHead>>(
    path.join(CHAIN_DIR, 'heads.json'),
    {}
  );
  const rawTails = readJson<Record<string, RawTail>>(
    path.join(CHAIN_DIR, 'tails.json'),
    {}
  );
  const rawEdges = readJson<RawEdges>(path.join(CHAIN_DIR, 'head_to_tail.json'), {});
  const rawCache = readJson<RawCache>(path.join(CHAIN_DIR, 'cache.json'), {});

  const tailHeads = new Map<string, string[]>();
  const edges: { headId: string; tailId: string }[] = [];
  for (const [headId, tailIds] of Object.entries(rawEdges)) {
    for (const tailId of tailIds) {
      if (!rawTails[tailId] || !rawHeads[headId]) continue;
      edges.push({ headId, tailId });
      const list = tailHeads.get(tailId) ?? [];
      list.push(headId);
      tailHeads.set(tailId, list);
    }
  }

  const allHeads: ChainHeadView[] = Object.entries(rawHeads)
    .map(([id, h]) => ({
      id,
      keyword: h.keyword,
      tailCount: (rawEdges[id] ?? []).filter((t) => rawTails[t]).length,
      tailIds: (rawEdges[id] ?? []).filter((t) => rawTails[t]),
      dimension: h.dimension ?? 'knowledge',
      recallPolicy: h.recall_policy ?? 'auto',
      domain: (h.dimension ?? 'knowledge') === 'knowledge' ? headDomain(h.aliases) : '',
      folderDegree: {},
      updatedAt: h.updated_at ?? h.created_at ?? null,
    }))
    .sort((a, b) => b.tailCount - a.tailCount || a.keyword.localeCompare(b.keyword));

  const headDimension = new Map<string, string>(
    allHeads.map((h) => [h.id, h.dimension])
  );

  // 链首的目录挂载数：每个链首挂了多少篇笔记到各个目录。云团核心链首靠它识别。
  const folderDegree = new Map<string, Record<string, number>>();
  for (const [headId, tailIds] of Object.entries(rawEdges)) {
    if (!rawHeads[headId]) continue;
    const counts: Record<string, number> = {};
    for (const tailId of tailIds) {
      const folder = noteFolder(rawTails[tailId]?.source_path ?? '');
      if (folder) counts[folder] = (counts[folder] ?? 0) + 1;
    }
    folderDegree.set(headId, counts);
  }
  for (const h of allHeads) h.folderDegree = folderDegree.get(h.id) ?? {};

  const allTails: ChainTailView[] = Object.entries(rawTails)
    .map(([id, t]) => {
      const headIds = tailHeads.get(id) ?? [];
      // 链尾的维度 = 它挂载的链首维度的并集；主维度 = 出现最多的那个
      const dimCount = new Map<string, number>();
      for (const hid of headIds) {
        const dim = headDimension.get(hid) ?? 'knowledge';
        dimCount.set(dim, (dimCount.get(dim) ?? 0) + 1);
      }
      const dimensions = [...dimCount.keys()].sort(
        (a, b) => (dimCount.get(b) ?? 0) - (dimCount.get(a) ?? 0)
      );
      const primaryDimension = dimensions[0] ?? 'knowledge';
      return {
        id,
        title: t.title || '(无标题)',
        summary: t.summary ?? '',
        sessionId: t.session_id ?? '',
        createdAt: t.created_at ?? null,
        headIds,
        headKeywords: headIds.map((hid) => rawHeads[hid]?.keyword ?? hid),
        connectionCount: headIds.length,
        isNote: (t.session_id ?? '').startsWith('note:'),
        sourcePath: t.source_path ?? '',
        domain: t.domain || DOMAIN_OTHER,
        folder: noteFolder(t.source_path ?? ''),
        dimensions,
        primaryDimension,
        crossDimension: dimensions.length > 1,
      };
    })
    .sort((a, b) => (b.createdAt ?? '').localeCompare(a.createdAt ?? ''));

  // 截断：保留连接最多的链首与链尾，再按截断后的集合过滤边。
  // 链首按（维度, 领域）轮转取，保证每个分区都有代表，而不是大分区吃掉名额。
  const headBuckets = new Map<string, ChainHeadView[]>();
  for (const h of allHeads) {
    const key = `${h.dimension}|${h.domain}`;
    const bucket = headBuckets.get(key) ?? [];
    bucket.push(h);
    headBuckets.set(key, bucket);
  }
  const bucketKeys = [...headBuckets.keys()].sort((a, b) => {
    const [da, domA] = a.split('|');
    const [db, domB] = b.split('|');
    return (
      (headBuckets.get(a)?.length ?? 0) - (headBuckets.get(b)?.length ?? 0) ||
      domainRank(da) - domainRank(db) ||
      domainRank(domA) - domainRank(domB) ||
      a.localeCompare(b)
    );
  });
  const heads: ChainHeadView[] = [];
  for (let round = 0; heads.length < L.heads; round += 1) {
    let picked = false;
    for (const key of bucketKeys) {
      const bucket = headBuckets.get(key) ?? [];
      const head = bucket[round];
      if (!head) continue;
      heads.push(head);
      picked = true;
      if (heads.length >= L.heads) break;
    }
    if (!picked) break;
  }
  const headIdSet = new Set(heads.map((h) => h.id));
  // 链尾优先保留会话链尾；笔记链尾也按领域轮转，避免一个领域占满名额
  const sessionTails = allTails.filter((t) => !t.isNote);
  const noteBuckets = new Map<string, ChainTailView[]>();
  for (const t of allTails.filter((x) => x.isNote)) {
    const key = t.domain || DOMAIN_OTHER;
    const bucket = noteBuckets.get(key) ?? [];
    bucket.push(t);
    noteBuckets.set(key, bucket);
  }
  // 小领域先取，大领域后取：轮转时小领域不会因为轮数不够被饿死
  const noteBucketKeys = [...noteBuckets.keys()].sort(
    (a, b) =>
      (noteBuckets.get(a)?.length ?? 0) - (noteBuckets.get(b)?.length ?? 0) ||
      domainRank(a) - domainRank(b)
  );
  const noteTails: ChainTailView[] = [];
  for (let round = 0; noteTails.length < L.tails; round += 1) {
    let picked = false;
    for (const key of noteBucketKeys) {
      const bucket = noteBuckets.get(key) ?? [];
      const tail = bucket[round];
      if (!tail) continue;
      noteTails.push(tail);
      picked = true;
      if (noteTails.length >= L.tails) break;
    }
    if (!picked) break;
  }
  const tails = [...sessionTails, ...noteTails].slice(0, L.tails);
  const tailIdSet = new Set(tails.map((t) => t.id));
  const tailPrimaryDim = new Map<string, string>(
    allTails.map((t) => [t.id, t.primaryDimension])
  );

  const visibleEdges = edges
    .filter((e) => headIdSet.has(e.headId) && tailIdSet.has(e.tailId))
    .slice(0, L.edges);

  // 引力边：先按权重排序再截断。缓存里 3 万条边，只有权重最高的那些才进图，
  // 否则截断结果取决于 JSON 的存储顺序，每次看到的"引力"都不一样。
  const gravity: ChainData['gravity'] = [];
  for (const [key, weight] of Object.entries(rawCache.gravity ?? {})) {
    const [aId, bId] = key.split('|');
    if (!rawTails[aId] || !rawTails[bId]) continue;
    if (!tailIdSet.has(aId) || !tailIdSet.has(bId)) continue;
    gravity.push({
      aId,
      aTitle: rawTails[aId].title ?? aId,
      bId,
      bTitle: rawTails[bId].title ?? bId,
      weight,
    });
  }
  gravity.sort((a, b) => b.weight - a.weight);
  const keptGravity = gravity.slice(0, L.gravity);

  // 跨维度引力边：两端链尾的主维度不同。这是"哪些链尾跨维度"最直观的证据。
  // 从截断后的引力边里挑，保证跨维度边一定能在引力边里找到。
  // 知识库几乎全是 knowledge 维度，跨维度边通常是 0 条；这时退回"跨云团引力"——
  // 两端笔记属于不同目录，是同一个概念在多个云团里出现的证据。
  let crossGravity = keptGravity.filter(
    (g) => (tailPrimaryDim.get(g.aId) ?? '') !== (tailPrimaryDim.get(g.bId) ?? '')
  );
  if (crossGravity.length === 0) {
    const folderOf = new Map(allTails.map((t) => [t.id, t.folder]));
    crossGravity = keptGravity.filter((g) => {
      const fa = folderOf.get(g.aId) ?? '';
      const fb = folderOf.get(g.bId) ?? '';
      return fa !== '' && fb !== '' && fa !== fb;
    });
  }

  // 脉线：召回时自动加固的链尾对，只保留两端都可见的
  const pulseLines: ChainData['pulseLines'] = [];
  for (const [key, weight] of Object.entries(rawCache.pulse_lines ?? {})) {
    const [aId, bId] = key.split('|');
    if (!tailIdSet.has(aId) || !tailIdSet.has(bId)) continue;
    pulseLines.push({ aId, bId, weight });
  }
  pulseLines.sort((a, b) => b.weight - a.weight);

  // 云团分布：一级目录 → 笔记数 / 核心链首数 / 学科领域
  const cloudMap = new Map<string, { notes: number; cores: number; domain: string }>();
  for (const t of allTails) {
    if (!t.folder) continue;
    const entry = cloudMap.get(t.folder) ?? { notes: 0, cores: 0, domain: folderDomain(t.folder) };
    entry.notes += 1;
    cloudMap.set(t.folder, entry);
  }
  for (const h of allHeads) {
    for (const [folder, count] of Object.entries(h.folderDegree)) {
      if (count < CLOUD_CORE_MIN) continue;
      const entry = cloudMap.get(folder) ?? { notes: 0, cores: 0, domain: folderDomain(folder) };
      entry.cores += 1;
      cloudMap.set(folder, entry);
    }
  }

  const groups = new Map<string, string[]>();
  for (const [id, t] of Object.entries(rawTails)) {
    const key = `${(t.title ?? '').trim().toLowerCase()}|${(t.summary ?? '').trim().toLowerCase()}`;
    const list = groups.get(key) ?? [];
    list.push(id);
    groups.set(key, list);
  }
  const duplicates = [...groups.values()]
    .filter((ids) => ids.length > 1)
    .map((ids) => {
      const t = rawTails[ids[0]];
      return { title: t.title ?? '', summary: t.summary ?? '', ids };
    });

  const lastUpdated = allTails
    .map((t) => t.createdAt)
    .filter((v): v is string => Boolean(v))
    .sort()
    .at(-1) ?? null;

  const headsCount = allHeads.length;
  const tailsCount = allTails.length;
  const edgesCount = edges.length;
  const noteTailsCount = allTails.filter((t) => t.isNote).length;

  return {
    stats: {
      headsCount,
      tailsCount,
      noteTailsCount,
      sessionTailsCount: tailsCount - noteTailsCount,
      edgesCount,
      gravityEdges: gravity.length,
      relevanceEdges: Object.keys(rawCache.relevance ?? {}).length,
      pulseLines: Object.keys(rawCache.pulse_lines ?? {}).length,
      avgHeadsPerTail: Number((edgesCount / Math.max(tailsCount, 1)).toFixed(2)),
      avgTailsPerHead: Number((edgesCount / Math.max(headsCount, 1)).toFixed(2)),
      dimensions: Object.fromEntries(
        Object.keys(DIMENSIONS).map((dim) => {
          const dimHeads = allHeads.filter((h) => h.dimension === dim);
          const tailIds = new Set(dimHeads.flatMap((h) => h.tailIds));
          return [
            dim,
            {
              heads: dimHeads.length,
              tails: tailIds.size,
              edges: dimHeads.reduce((sum, h) => sum + h.tailCount, 0),
            },
          ];
        })
      ),
      // 学科领域分布（knowledge 内部）：链首按领域标注统计，链尾按所属领域统计。
      // 未标注领域的知识链首（跨领域通用标签）单独计为"未归类"，不算进"其他"。
      domains: Object.fromEntries(
        [...DOMAIN_ORDER, ...new Set(allHeads.map((h) => h.domain).filter(Boolean))]
          .filter((d, i, arr) => arr.indexOf(d) === i)
          .map((dom) => {
            const domHeads = allHeads.filter((h) => h.domain === dom);
            const domTails = allTails.filter((t) => t.domain === dom);
            return [dom, { heads: domHeads.length, tails: domTails.length }];
          })
          .concat([
            [
              '未归类',
              {
                heads: allHeads.filter((h) => h.dimension === 'knowledge' && !h.domain)
                  .length,
                tails: 0,
              },
            ],
          ])
      ),
      crossDimensionTails: allTails.filter((t) => t.crossDimension).length,
    },
    heads,
    tails,
    edges: visibleEdges,
    gravity: keptGravity,
    crossGravity: crossGravity.slice(0, L.crossGravity),
    pulseLines: pulseLines.slice(0, L.pulseLines),
    clouds: Object.fromEntries(cloudMap),
    duplicates,
    lastUpdated,
  };
}

// ---------------------------------------------------------------------------
// 知识库
// ---------------------------------------------------------------------------

interface RawAbstract {
  concepts?: string[];
  summary?: string;
  tags?: string[];
  dir?: string;
}

export interface KnowledgeItem {
  path: string;
  title: string;
  dir: string;
  concepts: string[];
  summary: string;
  tags: string[];
  hasAbstract: boolean;
}

export interface KnowledgeData {
  totalNotes: number;
  abstractCount: number;
  byDir: { dir: string; count: number }[];
  items: KnowledgeItem[];
  truncated: boolean;
}

function countMarkdown(dir: string): number {
  let count = 0;
  try {
    for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
      if (entry.isDirectory()) count += countMarkdown(path.join(dir, entry.name));
      else if (entry.name.toLowerCase().endsWith('.md')) count += 1;
    }
  } catch {
    return count;
  }
  return count;
}

function walkMarkdown(dir: string): string[] {
  const files: string[] = [];
  try {
    for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
      const full = path.join(dir, entry.name);
      if (entry.isDirectory()) files.push(...walkMarkdown(full));
      else if (entry.name.toLowerCase().endsWith('.md')) files.push(full);
    }
  } catch {
    return files;
  }
  return files;
}

export function getKnowledge(limit = 600): KnowledgeData {
  const raw = readJson<Record<string, RawAbstract>>(ABSTRACT_FILE, {});
  const items: KnowledgeItem[] = Object.entries(raw).map(([relPath, value]) => ({
    path: relPath,
    title: path.basename(relPath).replace(/\.md$/i, ''),
    dir: value.dir ?? path.dirname(relPath),
    concepts: value.concepts ?? [],
    summary: value.summary ?? '',
    tags: value.tags ?? [],
    hasAbstract: Boolean(value.summary && value.summary !== '无有效内容'),
  }));

  // 摘要缓存只覆盖摄入管线写出的笔记；手写/导入的笔记也要能出现在知识页
  const known = new Set(items.map((item) => item.path));
  for (const abs of walkMarkdown(KNOWLEDGE_DIR)) {
    const rel = path.relative(CORTEXIA_ROOT, abs).replace(/\\/g, '/');
    if (known.has(rel)) continue;
    items.push({
      path: rel,
      title: path.basename(rel).replace(/\.md$/i, ''),
      dir: path.dirname(rel),
      concepts: [],
      summary: '',
      tags: [],
      hasAbstract: false,
    });
  }

  items.sort(
    (a, b) => a.dir.localeCompare(b.dir) || a.title.localeCompare(b.title)
  );

  const dirCounts = new Map<string, number>();
  for (const item of items) {
    dirCounts.set(item.dir, (dirCounts.get(item.dir) ?? 0) + 1);
  }

  // 只返回有摘要的条目优先，其余按目录排序补足
  const ordered = [...items].sort((a, b) => {
    if (a.hasAbstract !== b.hasAbstract) return a.hasAbstract ? -1 : 1;
    return a.dir.localeCompare(b.dir) || a.title.localeCompare(b.title);
  });

  return {
    totalNotes: countMarkdown(KNOWLEDGE_DIR),
    abstractCount: items.length,
    byDir: [...dirCounts.entries()]
      .map(([dir, count]) => ({ dir, count }))
      .sort((a, b) => b.count - a.count),
    items: ordered.slice(0, limit),
    truncated: ordered.length > limit,
  };
}

// ---------------------------------------------------------------------------
// 知识摄入：待处理/ 目录里的原始文件
// ---------------------------------------------------------------------------

export interface IngestFile {
  /** 相对 Cortexia 根目录的路径，如 待处理/xxx.pdf */
  path: string;
  name: string;
  ext: string;
  size: number;
  modifiedAt: string;
  /** .md 且已有 frontmatter：摄入时直接归库，不调 LLM */
  structured: boolean;
}

export interface IngestData {
  files: IngestFile[];
  /** 已处理/ 里最近的文件数 */
  processedCount: number;
  /** 可用后端（摄入时可指定） */
  backends: { name: string; tier: string; model: string; enabled: boolean }[];
  pendingDir: string;
}

const INGEST_SUFFIXES = new Set(['.md', '.txt', '.pdf', '.docx']);

export function getIngest(): IngestData {
  const files: IngestFile[] = [];
  try {
    for (const entry of fs.readdirSync(OLD_PENDING_DIR, { withFileTypes: true })) {
      if (!entry.isDirectory() && INGEST_SUFFIXES.has(path.extname(entry.name).toLowerCase())) {
        const abs = path.join(OLD_PENDING_DIR, entry.name);
        const stat = fs.statSync(abs);
        let structured = false;
        if (path.extname(entry.name).toLowerCase() === '.md') {
          structured = readText(abs).trimStart().startsWith('---');
        }
        files.push({
          path: `待处理/${entry.name}`,
          name: entry.name,
          ext: path.extname(entry.name).slice(1).toLowerCase(),
          size: stat.size,
          modifiedAt: stat.mtime.toISOString(),
          structured,
        });
      }
    }
  } catch {
    // 目录不存在 = 空
  }
  files.sort((a, b) => b.modifiedAt.localeCompare(a.modifiedAt));

  let processedCount = 0;
  try {
    processedCount = fs
      .readdirSync(OLD_DONE_DIR)
      .filter((name) => INGEST_SUFFIXES.has(path.extname(name).toLowerCase())).length;
  } catch {
    // 忽略
  }

  const cfg = readJson<Record<string, unknown>>(CONFIG_FILE, {});
  const rawList = Array.isArray(cfg.llm_backends) ? cfg.llm_backends : [];
  const backends = rawList
    .filter(isRecord)
    .map((b) => ({
      name: asString(b.name),
      tier: b.tier === 'capable' ? 'capable' : 'fast',
      model: asString(b.model),
      enabled: asBool(b.enabled, true),
    }))
    .filter((b) => b.name && b.enabled);

  return {
    files,
    processedCount,
    backends,
    pendingDir: path.relative(CORTEXIA_ROOT, OLD_PENDING_DIR).replace(/\\/g, '/'),
  };
}

// ---------------------------------------------------------------------------
// 项目与三层提取产物
// ---------------------------------------------------------------------------

export interface ProjectSummary {
  name: string;
  sessionFiles: number;
  tailFiles: number;
  cloudFiles: number;
  updatedAt: string | null;
}

export interface ProjectsData {
  projects: ProjectSummary[];
  activeSessions: number;
  pendingSessions: number;
  oldPending: number;
  oldDone: number;
  conversationFiles: number;
}

export function getProjects(): ProjectsData {
  const projects: ProjectSummary[] = listDirs(PROJECT_DIR)
    .filter((dir) => !path.basename(dir).startsWith('_'))
    .map((dir) => {
      const sessionFiles = countFiles(path.join(dir, 'sessions'), '.yaml');
      const tailFiles = countFiles(path.join(dir, 'tails'), '.yaml');
      const cloudFiles = countFiles(path.join(dir, 'cloud'), '.yaml');
      const stamps = ['sessions', 'tails', 'cloud']
        .map((sub) => {
          try {
            return fs.statSync(path.join(dir, sub)).mtime.toISOString();
          } catch {
            return null;
          }
        })
        .filter((v): v is string => Boolean(v))
        .sort();
      return {
        name: path.basename(dir),
        sessionFiles,
        tailFiles,
        cloudFiles,
        updatedAt: stamps.at(-1) ?? null,
      };
    })
    .sort((a, b) => (b.updatedAt ?? '').localeCompare(a.updatedAt ?? ''));

  return {
    projects,
    activeSessions: sessionFiles(path.join(PROJECT_DIR, '_sessions'), 'active').filter(
      (f) => f.extractable
    ).length,
    pendingSessions: sessionFiles(path.join(PROJECT_DIR, '_pending'), 'pending').filter(
      (f) => f.extractable
    ).length,
    oldPending: listFiles(OLD_PENDING_DIR).length,
    oldDone: listFiles(OLD_DONE_DIR).length,
    conversationFiles: listFiles(CONVERSATION_DIR, '.md').length,
  };
}

// ---------------------------------------------------------------------------
// 健康检查（本地推导，不调用 LLM）
// ---------------------------------------------------------------------------

export type HealthStatus = 'healthy' | 'warning' | 'error';

export interface HealthCheck {
  id: number;
  name: string;
  description: string;
  status: HealthStatus;
  details: string;
}

export interface HealthData {
  score: number;
  checks: HealthCheck[];
  counts: { healthy: number; warning: number; error: number };
  generatedAt: string;
}

export function getHealth(): HealthData {
  const chain = getChain();
  const projects = getProjects();

  const orphanEdges = chain.edges.filter(
    (e) =>
      !chain.heads.some((h) => h.id === e.headId) ||
      !chain.tails.some((t) => t.id === e.tailId)
  ).length;

  const emptyHeads = chain.heads.filter((h) => h.tailCount === 0).length;
  const incompleteProjects = projects.projects.filter(
    (p) => p.sessionFiles === 0 || p.tailFiles === 0 || p.cloudFiles === 0
  ).length;
  const pending = projects.activeSessions + projects.pendingSessions + projects.oldPending;
  const age = daysSince(chain.lastUpdated);

  const checks: HealthCheck[] = [
    {
      id: 1,
      name: '重复链尾',
      description: '标题与摘要完全相同的重复链尾',
      status: chain.duplicates.length === 0 ? 'healthy' : 'warning',
      details:
        chain.duplicates.length === 0
          ? '未发现重复链尾'
          : `发现 ${chain.duplicates.length} 组重复：${chain.duplicates
              .map((d) => d.title)
              .join('、')}`,
    },
    {
      id: 2,
      name: '断链与孤立边',
      description: '指向不存在链首或链尾的 H→T 边',
      status: orphanEdges === 0 ? 'healthy' : 'error',
      details: orphanEdges === 0 ? '链图连接完整' : `发现 ${orphanEdges} 条孤立边`,
    },
    {
      id: 3,
      name: '空链首',
      description: '没有任何链尾连接的关键词',
      status: emptyHeads === 0 ? 'healthy' : 'warning',
      details: emptyHeads === 0 ? '所有链首均有连接' : `${emptyHeads} 个链首悬空`,
    },
    {
      id: 4,
      name: '三层提取完整性',
      description: '项目的 L3 会话 / L2 尾链 / L1 云团是否齐全',
      status: incompleteProjects === 0 ? 'healthy' : 'warning',
      details:
        incompleteProjects === 0
          ? '所有项目三层齐全'
          : `${incompleteProjects} 个项目缺少提取层`,
    },
    {
      id: 5,
      name: '待处理队列',
      description: '运行中、待提取与旧管线的待处理文件',
      status: pending === 0 ? 'healthy' : 'warning',
      details:
        pending === 0
          ? '队列为空'
          : `运行中 ${projects.activeSessions} / 待提取 ${projects.pendingSessions} / 旧队列 ${projects.oldPending}`,
    },
    {
      id: 6,
      name: '链图新鲜度',
      description: '最近一条链尾距今是否超过 30 天',
      status: age === null ? 'warning' : age > 30 ? 'warning' : 'healthy',
      details:
        age === null
          ? '链图尚无链尾'
          : `最近更新于 ${Math.round(age)} 天前`,
    },
    {
      id: 7,
      name: '链图规模',
      description: '链首与链尾的规模概览',
      status: chain.stats.tailsCount > 0 ? 'healthy' : 'warning',
      details: `${chain.stats.headsCount} 链首 / ${chain.stats.tailsCount} 链尾 / ${chain.stats.edgesCount} 边`,
    },
  ];

  const counts = {
    healthy: checks.filter((c) => c.status === 'healthy').length,
    warning: checks.filter((c) => c.status === 'warning').length,
    error: checks.filter((c) => c.status === 'error').length,
  };
  const score = Math.round(
    ((counts.healthy + counts.warning * 0.5) / checks.length) * 100
  );

  return { score, checks, counts, generatedAt: new Date().toISOString() };
}

// ---------------------------------------------------------------------------
// 设置
// ---------------------------------------------------------------------------

interface RawBackend {
  name?: string;
  type?: string;
  endpoint?: string;
  model?: string;
  tier?: string;
  priority?: number;
  api_key?: string;
}

interface RawConfig {
  primary_backend?: string;
  llm_backends?: RawBackend[];
  api_key?: string;
  llm_backend?: string;
  llm_model?: string;
  llm_endpoint?: string;
}

function maskKey(key?: string): string {
  if (!key) return '(未设置)';
  if (key.length <= 8) return '****';
  return `${key.slice(0, 4)}****${key.slice(-2)}`;
}

export interface BackendView {
  name: string;
  type: string;
  endpoint: string;
  model: string;
  tier: string;
  priority: number;
  maskedKey: string;
}

export interface SettingsData {
  root: string;
  primaryBackend: string;
  backends: BackendView[];
  preferences: string;
  chainPath: string;
  projectPath: string;
  configPath: string;
  version: string;
}

// ---------------------------------------------------------------------------
// 供应商配置（可编辑，写入 .cortexia/config.json 的 llm_backends）
// ---------------------------------------------------------------------------

export type ProviderApiFormat = 'openai' | 'openai_compat' | 'anthropic';

export interface Provider {
  name: string;
  note: string;
  website: string;
  api_key: string;
  /** 多 API 格式；模型通过 api 字段选择其中一个 */
  apis: ProviderApi[];
  /** 以下 endpoint/type/auth 是第一条 API 的镜像，保留给旧代码和旧配置 */
  endpoint: string;
  type: ProviderApiFormat;
  auth_header: string;
  auth_prefix: string;
  model: string;
  model_map: ProviderModelMap;
  models: ProviderModel[];
  tier: 'fast' | 'capable';
  priority: number;
  capacity: number;
  enabled: boolean;
  supports_vision: boolean;
  [key: string]: unknown;
}

export interface ProvidersData {
  providers: Provider[];
  primaryBackend: string;
  configPath: string;
  updatedAt: string | null;
}

export interface ProviderTestResult {
  ok: boolean;
  status: number | null;
  latencyMs?: number;
  error?: string;
  sample?: string;
}

function asString(value: unknown, fallback = ''): string {
  return typeof value === 'string' ? value : fallback;
}

function asNumber(value: unknown, fallback: number): number {
  const parsed = typeof value === 'number' ? value : Number(value);
  return Number.isFinite(parsed) ? parsed : fallback;
}

function asBool(value: unknown, fallback: boolean): boolean {
  return typeof value === 'boolean' ? value : fallback;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function normalizeProvider(raw: Record<string, unknown>, index: number): Provider {
  const apis = normalizeApis(raw);
  const firstApi = apis[0];
  const type: ProviderApiFormat =
    firstApi?.type ??
    (raw.type === 'anthropic' || raw.type === 'openai' || raw.type === 'openai_compat'
      ? raw.type
      : 'openai_compat');
  const defaultAuth = type === 'anthropic' ? 'x-api-key' : 'Authorization';
  const authHeader = firstApi?.auth_header ?? (asString(raw.auth_header, defaultAuth) || defaultAuth);
  const defaultPrefix = authHeader.toLowerCase() === 'authorization' ? 'Bearer ' : '';
  const defaultTier = raw.tier === 'capable' ? 'capable' : 'fast';
  const models = ensureModelApis(
    normalizeProviderModels(raw, defaultTier, asBool(raw.supports_vision, false)),
    apis
  );
  const legacy = modelsToLegacy(models, defaultTier);

  return {
    ...raw,
    name: asString(raw.name, `provider-${index + 1}`),
    note: asString(raw.note),
    website: asString(raw.website),
    api_key: asString(raw.api_key),
    apis,
    endpoint: firstApi?.endpoint ?? asString(raw.endpoint),
    type,
    auth_header: authHeader,
    auth_prefix: firstApi?.auth_prefix ?? ('auth_prefix' in raw ? asString(raw.auth_prefix) : defaultPrefix),
    model: legacy.model,
    model_map: legacy.model_map,
    models,
    tier: legacy.tier,
    priority: asNumber(raw.priority, index + 1),
    capacity: asNumber(raw.capacity, 1),
    enabled: asBool(raw.enabled, true),
    supports_vision: legacy.supports_vision,
  };
}

export function getProviders(): ProvidersData {
  const cfg = readJson<Record<string, unknown>>(CONFIG_FILE, {});
  const rawList = Array.isArray(cfg.llm_backends) ? cfg.llm_backends : [];
  const providers = rawList.map((raw, index) =>
    normalizeProvider(isRecord(raw) ? raw : {}, index)
  );

  return {
    providers,
    primaryBackend: asString(cfg.primary_backend, providers[0]?.name ?? ''),
    configPath: path.relative(CORTEXIA_ROOT, CONFIG_FILE),
    updatedAt: statIso(CONFIG_FILE),
  };
}

export function saveProviders(input: {
  primaryBackend: string;
  providers: Provider[];
}): ProvidersData {
  if (!Array.isArray(input.providers) || input.providers.length === 0) {
    throw new Error('至少保留一个供应商');
  }

  const names = new Set<string>();
  const providers = input.providers.map((raw, index) => {
    const provider = normalizeProvider(raw as Record<string, unknown>, index);
    provider.name = provider.name.trim();
    if (!provider.name) throw new Error(`第 ${index + 1} 个供应商缺少名称`);
    if (provider.name.length > 80) throw new Error(`供应商名称过长: ${provider.name}`);
    if (names.has(provider.name)) throw new Error(`供应商名称重复: ${provider.name}`);
    names.add(provider.name);

    if (provider.apis.length === 0) {
      throw new Error(`${provider.name}: 至少配置一个 API 格式`);
    }
    const apiIds = new Set<string>();
    for (const api of provider.apis) {
      api.id = api.id.trim() || `api${apiIds.size + 1}`;
      if (apiIds.has(api.id)) throw new Error(`${provider.name}: API 格式标识重复 ${api.id}`);
      apiIds.add(api.id);
      if (!['openai', 'openai_compat', 'anthropic'].includes(api.type)) {
        throw new Error(`${provider.name}: 不支持的 API 格式 ${api.type}`);
      }
      if (!/^https?:\/\//i.test(api.endpoint)) {
        throw new Error(`${provider.name}: 请求地址必须是 http(s) URL`);
      }
      if (!api.auth_header.trim()) {
        throw new Error(`${provider.name}: 认证字段不能为空`);
      }
    }
    provider.models = ensureModelApis(provider.models, provider.apis);
    // 旧字段镜像第一条 API，兼容还没升级的读取方
    const firstApi = provider.apis[0];
    provider.endpoint = firstApi.endpoint;
    provider.type = firstApi.type;
    provider.auth_header = firstApi.auth_header;
    provider.auth_prefix = firstApi.auth_prefix;
    if (provider.priority < 0) throw new Error(`${provider.name}: 优先级不能为负数`);
    if (provider.capacity < 1) throw new Error(`${provider.name}: 负载权重至少为 1`);

    return provider;
  });

  const enabled = providers.filter((p) => p.enabled);
  if (enabled.length === 0) throw new Error('至少启用一个供应商');

  let primary = input.primaryBackend.trim();
  const primaryProvider = providers.find((p) => p.name === primary);
  if (!primaryProvider || !primaryProvider.enabled) {
    primary = enabled[0].name;
  }

  const current = readJson<Record<string, unknown>>(CONFIG_FILE, {});
  const next = {
    ...current,
    primary_backend: primary,
    llm_backends: providers,
  };

  // 写前备份
  try {
    if (fs.existsSync(CONFIG_FILE)) {
      const backupDir = path.join(CORTEXIA_ROOT, '.cortexia', 'backups');
      fs.mkdirSync(backupDir, { recursive: true });
      const stamp = new Date().toISOString().replace(/[:.]/g, '-');
      fs.copyFileSync(CONFIG_FILE, path.join(backupDir, `config-${stamp}.json`));
    }
  } catch {
    // 备份失败不阻塞保存
  }

  fs.writeFileSync(CONFIG_FILE, JSON.stringify(next, null, 2), 'utf8');
  return getProviders();
}

export function deleteProvider(name: string): ProvidersData {
  const current = getProviders();
  if (!current.providers.some((p) => p.name === name)) {
    throw new Error(`供应商不存在: ${name}`);
  }
  const providers = current.providers.filter((p) => p.name !== name);
  if (providers.length === 0) throw new Error('至少保留一个供应商');
  return saveProviders({
    primaryBackend: current.primaryBackend === name ? '' : current.primaryBackend,
    providers,
  });
}

// ---------------------------------------------------------------------------
// LLM 操作（语义操作 → 模型选择，写入 .cortexia/config.json 的 llm_operations）
// ---------------------------------------------------------------------------

export type LlmOpRecommend = 'basic' | 'balanced' | 'strong';

export interface LlmOperation {
  key: string;
  label: string;
  group: string;
  description: string;
  recommend: LlmOpRecommend;
  recommend_text: string;
  backend: string;
  model: string;
  fallback_backend: string;
  fallback_model: string;
  latency_sensitive: boolean;
  /** 操作对模型模态的要求：空=任意对话模型，vision=图像理解，chat=对话/推理 */
  modality?: string;
  /** 引用的模型变量名，非空时 backend/model 由变量展开得到 */
  model_variable?: string;
  /** 引用的副模型变量名 */
  fallback_model_variable?: string;
  /** 兜底模型：主、副都失败时使用 */
  backstop_backend: string;
  backstop_model: string;
  /** 引用的兜底模型变量名 */
  backstop_model_variable?: string;
}

/** 模型变量：给一组模型起别名，操作引用变量名，改变量指向时所有引用跟着变 */
export interface LlmModelVariable {
  name: string;
  backend: string;
  model: string;
}

export interface LlmOperationsData {
  enabled: boolean;
  operations: LlmOperation[];
  modelVariables: LlmModelVariable[];
}

function backupConfig(): void {
  try {
    if (fs.existsSync(CONFIG_FILE)) {
      const backupDir = path.join(CORTEXIA_ROOT, '.cortexia', 'backups');
      fs.mkdirSync(backupDir, { recursive: true });
      const stamp = new Date().toISOString().replace(/[:.]/g, '-');
      fs.copyFileSync(CONFIG_FILE, path.join(backupDir, `config-${stamp}.json`));
    }
  } catch {
    // 备份失败不阻塞保存
  }
}

export async function getLlmOperations(): Promise<LlmOperationsData> {
  // 操作登记表在 Python 里维护，避免前后端各写一份漂移
  const output = await runCli(['llm-ops', 'list', '--json']);
  const start = output.indexOf('{');
  const end = output.lastIndexOf('}');
  if (start < 0 || end <= start) throw new Error('无法解析 llm-ops 输出');
  const parsed = JSON.parse(output.slice(start, end + 1)) as {
    enabled?: boolean;
    operations?: LlmOperation[];
    model_variables?: Record<string, { backend?: string; model?: string }>;
  };
  const modelVariables: LlmModelVariable[] = [];
  const rawVariables = parsed.model_variables;
  if (rawVariables && typeof rawVariables === 'object') {
    for (const [name, target] of Object.entries(rawVariables)) {
      if (!target || typeof target !== 'object') continue;
      modelVariables.push({
        name,
        backend: typeof target.backend === 'string' ? target.backend.trim() : '',
        model: typeof target.model === 'string' ? target.model.trim() : '',
      });
    }
  }
  return {
    enabled: parsed.enabled !== false,
    operations: Array.isArray(parsed.operations) ? parsed.operations : [],
    modelVariables,
  };
}

export function saveLlmOperations(input: {
  enabled: boolean;
  operations: Record<
    string,
    {
      backend?: string;
      model?: string;
      fallback_backend?: string;
      fallback_model?: string;
      model_variable?: string;
      fallback_model_variable?: string;
      backstop_backend?: string;
      backstop_model?: string;
      backstop_model_variable?: string;
    }
  >;
  modelVariables?: LlmModelVariable[];
}): LlmOperationsData {
  const cfg = readJson<Record<string, unknown>>(CONFIG_FILE, {});
  const oldOps =
    cfg.llm_operations && typeof cfg.llm_operations === 'object' && !Array.isArray(cfg.llm_operations)
      ? (cfg.llm_operations as Record<string, Record<string, unknown>>)
      : {};
  const ops: Record<
    string,
    {
      backend?: string;
      model?: string;
      fallback_backend?: string;
      fallback_model?: string;
      model_variable?: string;
      fallback_model_variable?: string;
      backstop_backend?: string;
      backstop_model?: string;
      backstop_model_variable?: string;
      hedge_seconds?: number;
      deadline_seconds?: number;
    }
  > = {};
  for (const [key, sel] of Object.entries(input.operations ?? {})) {
    if (!/^[a-z]+\.[a-z_]+$/.test(key)) continue;
    const entry: {
      backend?: string;
      model?: string;
      fallback_backend?: string;
      fallback_model?: string;
      model_variable?: string;
      fallback_model_variable?: string;
      backstop_backend?: string;
      backstop_model?: string;
      backstop_model_variable?: string;
      hedge_seconds?: number;
      deadline_seconds?: number;
    } = {};
    for (const field of [
      'backend',
      'model',
      'fallback_backend',
      'fallback_model',
      'model_variable',
      'fallback_model_variable',
      'backstop_backend',
      'backstop_model',
      'backstop_model_variable',
    ] as const) {
      const value = typeof sel?.[field] === 'string' ? (sel[field] as string).trim() : '';
      if (value) entry[field] = value;
    }
    if (Object.keys(entry).length > 0) {
      // 表单里没有的字段（hedge_seconds / deadline_seconds）沿用旧值，避免保存时被清掉
      const old = oldOps[key];
      if (old && typeof old === 'object') {
        for (const field of ['hedge_seconds', 'deadline_seconds'] as const) {
          const value = old[field];
          if (typeof value === 'number' && Number.isFinite(value)) entry[field] = value;
        }
      }
      ops[key] = entry;
    }
  }
  // 模型变量：整体替换，保持 {名字: {backend, model}} 的形状
  const variables: Record<string, { backend: string; model: string }> = {};
  for (const variable of input.modelVariables ?? []) {
    const name = variable.name.trim();
    if (!name) continue;
    variables[name] = { backend: variable.backend.trim(), model: variable.model.trim() };
  }
  const next = {
    ...cfg,
    llm_operations: ops,
    llm_operations_enabled: input.enabled,
    llm_model_variables: variables,
  };
  backupConfig();
  fs.writeFileSync(CONFIG_FILE, JSON.stringify(next, null, 2), 'utf8');
  return { enabled: input.enabled, operations: [], modelVariables: [] };
}

export async function testProvider(provider: Provider): Promise<ProviderTestResult> {
  const selectedModel = provider.model.trim();
  const modelEntry = provider.models?.find(
    (item) => item.id.trim() === selectedModel
  );
  const api = resolveApi(normalizeApis(provider as unknown as Record<string, unknown>), modelEntry?.api);
  const apiType = modelEntry?.type || api?.type || provider.type;
  const authHeader =
    (api?.auth_header || provider.auth_header).trim() ||
    (apiType === 'anthropic' ? 'x-api-key' : 'Authorization');
  const authPrefix =
    api?.auth_prefix ??
    provider.auth_prefix ??
    (authHeader.toLowerCase() === 'authorization' ? 'Bearer ' : '');

  const fallbackModel =
    apiType === 'anthropic' ? 'claude-sonnet-4-5-20250514' : 'qwen-plus';
  const model =
    provider.model ||
    provider.model_map.fast ||
    provider.model_map.default ||
    fallbackModel;

  const headers: Record<string, string> = {
    'Content-Type': 'application/json',
    [authHeader]: `${authPrefix}${provider.api_key}`,
  };

  const endpoint = (api?.endpoint || provider.endpoint).trim().replace(/\/+$/, '');
  let url: string;
  let body: Record<string, unknown>;

  if (apiType === 'anthropic') {
    headers['anthropic-version'] = '2023-06-01';
    if (!endpoint) {
      url = 'https://api.anthropic.com/v1/messages';
    } else if (endpoint.endsWith('/v1/messages')) {
      url = endpoint;
    } else if (endpoint.endsWith('/v1')) {
      url = `${endpoint}/messages`;
    } else {
      url = `${endpoint}/v1/messages`;
    }
    body = { model, max_tokens: 256, messages: [{ role: 'user', content: 'ping' }] };
  } else {
    if (!endpoint) {
      return { ok: false, status: null, latencyMs: 0, error: '缺少请求地址' };
    }
    url =
      endpoint.endsWith('/chat/completions') || endpoint.endsWith('/completions')
        ? endpoint
        : `${endpoint}/chat/completions`;
    body = {
      model,
      messages: [{ role: 'user', content: 'ping' }],
      max_tokens: 256,
      temperature: 0,
    };
  }

  const startedAt = Date.now();
  try {
    const res = await fetch(url, {
      method: 'POST',
      headers,
      body: JSON.stringify(body),
      signal: AbortSignal.timeout(20_000),
    });
    const text = await res.text();
    const latencyMs = Date.now() - startedAt;

    if (!res.ok) {
      return { ok: false, status: res.status, latencyMs, error: text.slice(0, 400) };
    }

    let sample = '';
    try {
      const json = JSON.parse(text) as {
        content?: { type?: string; text?: string }[];
        choices?: {
          message?: { content?: string; reasoning_content?: string };
        }[];
      };
      if (apiType === 'anthropic') {
        sample = (json.content ?? [])
          .filter(
            (block) =>
              block?.type === 'text' || typeof block?.text === 'string'
          )
          .map((block) => block.text ?? '')
          .join('')
          .trim();
      } else {
        const message = json.choices?.[0]?.message;
        sample = (message?.content || message?.reasoning_content || '').trim();
      }
    } catch {
      // 有些兼容接口返回非标准结构，直接给出成功状态
    }

    return { ok: true, status: res.status, latencyMs, sample: sample.slice(0, 120) };
  } catch (error) {
    return {
      ok: false,
      status: null,
      latencyMs: Date.now() - startedAt,
      error: error instanceof Error ? error.message : String(error),
    };
  }
}

export function getSettings(): SettingsData {
  const cfg = readJson<RawConfig>(CONFIG_FILE, {});
  const backends: BackendView[] = (cfg.llm_backends ?? []).map((b, index) => ({
    name: b.name ?? `backend-${index + 1}`,
    type: b.type ?? 'unknown',
    endpoint: b.endpoint ?? '',
    model: b.model ?? '',
    tier: b.tier ?? 'fast',
    priority: b.priority ?? index + 1,
    maskedKey: maskKey(b.api_key),
  }));

  const preferences = readText(PREFERENCES_FILE)
    .split(/\r?\n/)
    .filter((line) => line.trim() && !line.trim().startsWith('#'))
    .slice(0, 40)
    .join('\n');

  return {
    root: CORTEXIA_ROOT,
    primaryBackend: cfg.primary_backend ?? cfg.llm_backend ?? '(未配置)',
    backends,
    preferences,
    chainPath: path.relative(CORTEXIA_ROOT, CHAIN_DIR),
    projectPath: path.relative(CORTEXIA_ROOT, PROJECT_DIR),
    configPath: path.relative(CORTEXIA_ROOT, CONFIG_FILE),
    version: '1.1',
  };
}

// ---------------------------------------------------------------------------
// 概览
// ---------------------------------------------------------------------------

export interface OverviewData {
  chain: ChainData['stats'];
  knowledge: { totalNotes: number; abstractCount: number };
  projects: ProjectsData;
  health: { score: number; counts: HealthData['counts'] };
  lastUpdated: string | null;
}

export function getOverview(): OverviewData {
  const chain = getChain();
  const knowledge = getKnowledge(1);
  const projects = getProjects();
  const health = getHealth();

  return {
    chain: chain.stats,
    knowledge: {
      totalNotes: knowledge.totalNotes,
      abstractCount: knowledge.abstractCount,
    },
    projects,
    health: { score: health.score, counts: health.counts },
    lastUpdated: chain.lastUpdated,
  };
}

// ---------------------------------------------------------------------------
// 会话日志
// ---------------------------------------------------------------------------

export interface SessionFile {
  name: string;
  path: string;
  size: number;
  modifiedAt: string;
  kind: 'active' | 'pending';
  /** 用户起的名字（日志头部 # 名称: 行），没起就是空串 */
  title: string;
  /** 去掉 # 开头的头部注释后，实际对话正文的字符数 */
  contentChars: number;
  /** 正文是否够长、值得跑三层提取 */
  extractable: boolean;
}

export interface SessionsData {
  active: SessionFile[];
  pending: SessionFile[];
}

/** 与 Cortexia 的聊天记录（project/_sessions 下的 .log，按轮次解析） */
export interface ChatLog {
  name: string;
  path: string;
  kind: 'active' | 'archived';
  title: string;
  /** 头部 # 开始时间: 行，没有就用文件修改时间 */
  startedAt: string;
  modifiedAt: string;
  size: number;
  turns: HistoryTurn[];
  chars: number;
}

const TURN_LINE_RE = /^###\s+(user|assistant)\b\s*\[?([^\]]*)\]?\s*$/i;

/** 解析 ### user [HH:MM:SS] / ### assistant [HH:MM:SS] 格式的会话日志 */
function readChatTurns(text: string): HistoryTurn[] {
  const turns: HistoryTurn[] = [];
  let role: HistoryTurn['role'] = 'other';
  let buffer: string[] = [];
  const flush = () => {
    const body = buffer.join('\n').trim();
    if (body) turns.push({ role, content: body });
    buffer = [];
  };
  for (const line of text.split(/\r?\n/)) {
    const m = TURN_LINE_RE.exec(line.trim());
    if (m) {
      flush();
      role = m[1].toLowerCase() === 'user' ? 'user' : 'assistant';
      continue;
    }
    if (line.trimStart().startsWith('#')) continue;
    buffer.push(line);
  }
  flush();
  return turns;
}

function readChatLog(file: string, kind: ChatLog['kind']): ChatLog {
  const stat = fs.statSync(file);
  const text = readText(file);
  const turns = readChatTurns(text);
  const started = /^#\s*开始时间\s*[:：]\s*(.*)$/m.exec(text)?.[1]?.trim() ?? '';
  const startedAt = started ? started.replace(' ', 'T') : stat.mtime.toISOString();
  return {
    name: path.basename(file),
    path: path.relative(CORTEXIA_ROOT, file),
    kind,
    title: readSessionTitle(file),
    startedAt,
    modifiedAt: stat.mtime.toISOString(),
    size: stat.size,
    turns,
    chars: turns.reduce((sum, t) => sum + t.content.length, 0),
  };
}

/** 所有与 Cortexia 的聊天记录：_sessions + _archive，空壳（没有轮次）和已提取过的不列 */
export function getChatLogs(): ChatLog[] {
  const dirs: [string, ChatLog['kind']][] = [
    [path.join(PROJECT_DIR, '_sessions'), 'active'],
    [path.join(PROJECT_DIR, '_sessions', '_archive'), 'archived'],
  ];
  return dirs
    .flatMap(([dir, kind]) =>
      listFiles(dir, '.log').map((file) => {
        try {
          // 提取过的聊天记录只留在「已提取」里，不再重复列出
          if (isArchivedLog(file)) return null;
          return readChatLog(file, kind);
        } catch {
          return null;
        }
      })
    )
    .filter((log): log is ChatLog => log !== null && log.turns.length > 0)
    .sort((a, b) => b.modifiedAt.localeCompare(a.modifiedAt));
}

/** 与 session-extract 的 20 字符下限对齐，再留点余量，避免只提取出一堆空壳 */
const MIN_EXTRACT_CHARS = 50;

/** 会话日志头部约定：# 名称: xxx（cortexia-ai.py claude init 同款） */
const TITLE_LINE_RE = /^#\s*名称\s*[:：]\s*(.*)$/;

function readSessionTitle(file: string): string {
  try {
    const head = fs.readFileSync(file, 'utf-8').split(/\r?\n/, 12);
    for (const line of head) {
      const m = TITLE_LINE_RE.exec(line.trim());
      if (m) return m[1].trim();
    }
  } catch {
    // 读不到就当没名字
  }
  return '';
}

function sessionFiles(dir: string, kind: 'active' | 'pending'): SessionFile[] {
  return listFiles(dir, '.log').map((file) => {
    const stat = fs.statSync(file);
    let content = '';
    try {
      content = fs
        .readFileSync(file, 'utf-8')
        .split(/\r?\n/)
        .filter((line) => !line.trimStart().startsWith('#'))
        .join('\n');
    } catch {
      content = '';
    }
    const contentChars = content.trim().length;
    return {
      name: path.basename(file),
      path: path.relative(CORTEXIA_ROOT, file),
      size: stat.size,
      modifiedAt: stat.mtime.toISOString(),
      kind,
      title: readSessionTitle(file),
      contentChars,
      extractable: contentChars >= MIN_EXTRACT_CHARS,
    };
  });
}

export function getSessions(): SessionsData {
  return {
    active: sessionFiles(path.join(PROJECT_DIR, '_sessions'), 'active'),
    pending: sessionFiles(path.join(PROJECT_DIR, '_pending'), 'pending'),
  };
}

// ---------------------------------------------------------------------------
// 写操作：调用 Python CLI
// ---------------------------------------------------------------------------

// 打包版由 Electron 主进程把后端 exe 路径传进来；源码版用系统 python 跑脚本
const BACKEND_EXE = process.env.CORTEXIA_BACKEND_EXE || '';

async function runCli(args: string[], timeout = 120_000): Promise<string> {
  const command = BACKEND_EXE || process.env.CORTEXIA_PYTHON || 'python';
  const commandArgs = BACKEND_EXE ? ['cli', ...args] : ['cortexia-ai.py', ...args];
  const { stdout, stderr } = await execFileAsync(command, commandArgs, {
    cwd: CORTEXIA_ROOT,
    timeout,
    maxBuffer: 16 * 1024 * 1024,
    windowsHide: true,
    env: {
      ...process.env,
      CORTEXIA_HOME: CORTEXIA_ROOT,
      PYTHONIOENCODING: 'utf-8',
      PYTHONUTF8: '1',
    },
  });
  return [stdout, stderr].filter(Boolean).join('\n');
}

export interface AddTailInput {
  keywords: string[];
  title: string;
  summary?: string;
}

export async function addTail(input: AddTailInput): Promise<{ tailId: string | null; output: string }> {
  const keywords = input.keywords
    .map((k) => k.trim())
    .filter(Boolean)
    .slice(0, 10);
  if (keywords.length === 0) throw new Error('至少需要一个关键词');
  if (keywords.some((k) => k.length > 60)) throw new Error('关键词过长');
  const title = input.title.trim().slice(0, 120);
  if (!title) throw new Error('标题不能为空');
  const summary = (input.summary ?? '').trim().slice(0, 2000);

  const output = await runCli([
    'chain',
    'add',
    '-k',
    ...keywords,
    '-t',
    title,
    '-m',
    summary,
    '-s',
    'web',
  ]);
  const match = output.match(/t_[0-9a-f]{12}/);
  return { tailId: match ? match[0] : null, output };
}

export interface PluginToolView {
  name: string;
  description: string;
  risk: 'readonly' | 'normal' | 'high';
  active: boolean;
}

export interface PluginView {
  name: string;
  version: string;
  description: string;
  path: string;
  enabled: boolean;
  error: string;
  tools: PluginToolView[];
}

export async function getPlugins(): Promise<PluginView[]> {
  const output = await runCli(['plugin', 'list', '--json'], 30_000);
  const start = output.indexOf('[');
  const end = output.lastIndexOf(']');
  if (start === -1 || end === -1) throw new Error('插件列表输出无法解析');
  return JSON.parse(output.slice(start, end + 1)) as PluginView[];
}

export async function setPluginEnabled(name: string, enabled: boolean): Promise<string> {
  if (!/^[a-z0-9]+(?:-[a-z0-9]+)*$/.test(name)) throw new Error('插件名不合法');
  return runCli(['plugin', enabled ? 'enable' : 'disable', name], 30_000);
}

// ---------------------------------------------------------------------------
// 外部智能体平台（设置页：WorkBuddy / CodeBuddy CLI）
// ---------------------------------------------------------------------------

export interface ExternalAgentConfig {
  codebuddy_path: string;
  model: string;
  max_turns: number;
  permission_mode: string;
  timeout_seconds: number;
  extra_args: string[];
}

export interface ExternalAgentPlatformView {
  name: string;
  title: string;
  available: boolean;
  enabled?: boolean;
  adapter?: string;
  kind?: 'cli' | 'sdk';
  command: string;
  headless: boolean;
  note: string;
}

export interface ExternalAgentAdapterView {
  id: string;
  title: string;
  description: string;
  headless: boolean;
  models: string[];
  permissionModes: string[];
  defaults: Partial<ExternalAgentConfig>;
  loginHint: string;
  note: string;
  missingNote: string;
}

export interface ExternalAgentSdkView {
  installed: boolean;
  version: string;
  package: string;
  agentId: string;
  enabled: boolean;
  note: string;
  missingNote: string;
}

export interface ExternalAgentSettings {
  config: ExternalAgentConfig;
  agent?: { id: string; name: string; adapter: string; enabled: boolean };
  configPath: string;
  resolved: {
    executable: string;
    source: string;
    available: boolean;
    version: string;
    headless: boolean;
  };
  sdk?: ExternalAgentSdkView;
  platforms: ExternalAgentPlatformView[];
  autoAccept?: boolean;
  specVersion?: number;
  adapters?: ExternalAgentAdapterView[];
  models: string[];
  permissionModes: string[];
  defaults: Partial<ExternalAgentConfig>;
  loginHint: string;
}

export interface ExternalAgentTestResult {
  ok: boolean;
  available?: boolean;
  version?: string;
  loggedIn?: boolean;
  reply?: string;
  duration_ms?: number;
  error?: string;
}

export interface WorkerConfig {
  enabled: boolean;
  idle_minutes: number;
  desktop_idle_minutes: number;
  respect_quiet_hours: boolean;
  max_battery_percent: number;
  max_cpu_percent: number;
  api_url: string;
  poll_seconds: number;
  window_minutes: number;
  max_tasks_per_window: number;
  max_minutes_per_window: number;
  max_steps: number;
  max_tool_calls: number;
  task_timeout_seconds: number;
  max_searches: number;
  max_pages: number;
  max_page_chars: number;
  daily_token_budget: number;
  push_results: boolean;
  auto_confirm: boolean;
  auto_confirm_min_sources: number;
  max_generated_per_scan: number;
  max_queue: number;
  generate_interval_minutes: number;
  inject_recent_hours: number;
  inject_max: number;
  allow_web: boolean;
  allow_local: boolean;
  max_attempts: number;
  idea_task_days: number;
}

export interface WorkerTaskView {
  id: string;
  title: string;
  kind?: string;
  source?: string;
  priority?: number;
  status?: string;
  created_at?: string;
  finished_at?: string;
  summary?: string;
  note_path?: string;
  confidence?: string;
  attempts?: number;
  feedback?: { score?: number; accepted?: boolean; note?: string };
}

export interface WorkerStatus {
  ok: boolean;
  enabled: boolean;
  paused: boolean;
  config: WorkerConfig;
  counts: Record<string, number>;
  queued: WorkerTaskView[];
  recent: WorkerTaskView[];
  state: {
    paused: boolean;
    last_tick: string;
    last_task: Record<string, unknown>;
    last_generate_at: string;
    source_scores: Record<string, number>;
    daily_usage: Record<string, number>;
  };
  days_usage: number;
}

function parseCliJson(output: string): unknown {
  const text = output.trim();
  // 只取最后一行 JSON（CLI 可能在前面的日志里混入花括号）
  for (let i = text.length - 1; i >= 0; i--) {
    if (text[i] !== '{') continue;
    try {
      return JSON.parse(text.slice(i));
    } catch {
      continue;
    }
  }
  const start = text.indexOf('{');
  const end = text.lastIndexOf('}');
  if (start >= 0 && end > start) return JSON.parse(text.slice(start, end + 1));
  throw new Error('外部智能体配置输出无法解析');
}

export async function getExternalAgentSettings(): Promise<ExternalAgentSettings> {
  const output = await runCli(['external-agent', 'show'], 30_000);
  return parseCliJson(output) as ExternalAgentSettings;
}

export async function getWorkerStatus(): Promise<WorkerStatus> {
  const output = await runCli(['worker', 'status', '--json'], 30_000);
  const parsed = parseCliJson(output) as WorkerStatus & { error?: string };
  if (parsed.ok === false) throw new Error(parsed.error || '读取后台工作者状态失败');
  return parsed;
}

export async function saveWorkerConfig(
  patch: Record<string, unknown>
): Promise<WorkerStatus> {
  const output = await runCli(
    ['worker', 'config', '--json', JSON.stringify(patch ?? {})],
    30_000
  );
  const parsed = parseCliJson(output) as { ok?: boolean; error?: string };
  if (parsed.ok === false) throw new Error(parsed.error || '保存后台工作者配置失败');
  return getWorkerStatus();
}

export async function workerAction(
  action: 'accept' | 'dismiss' | 'pause' | 'resume' | 'feedback',
  taskId?: string,
  vote?: 'up' | 'down'
): Promise<WorkerStatus> {
  if (action === 'pause' || action === 'resume') {
    await runCli(['worker', action], 30_000);
    return getWorkerStatus();
  }
  const args = ['worker', action, String(taskId || '')];
  if (action === 'feedback') args.push(vote === 'down' ? 'down' : 'up');
  const output = await runCli(args, 60_000);
  const parsed = parseCliJson(output) as { ok?: boolean; error?: string };
  if (parsed.ok === false) throw new Error(parsed.error || '后台任务操作失败');
  return getWorkerStatus();
}

export async function saveExternalAgentSettings(
  patch: Partial<ExternalAgentConfig> | Record<string, unknown>
): Promise<ExternalAgentSettings> {
  const output = await runCli(
    ['external-agent', 'save', '--json', JSON.stringify(patch ?? {})],
    30_000
  );
  const parsed = parseCliJson(output) as ExternalAgentSettings & { ok?: boolean; error?: string };
  if (parsed.ok === false) throw new Error(parsed.error || '保存失败');
  return parsed;
}

export async function testExternalAgent(
  patch: Partial<ExternalAgentConfig>
): Promise<ExternalAgentTestResult> {
  const args = ['external-agent', 'test'];
  if (patch && Object.keys(patch).length > 0) {
    args.push('--json', JSON.stringify(patch));
  }
  const output = await runCli(args, 90_000);
  return parseCliJson(output) as ExternalAgentTestResult;
}

export interface ExternalRunSummary {
  id: string;
  platform: string;
  task: string;
  status: string;
  started_at: string;
  finished_at?: string;
  steps_count?: number;
  last_step?: { tool: string; input: string } | null;
  session_id?: string;
  acceptance?: { status?: string; method?: string; reason?: string };
}

export interface ExternalRunsData {
  ok: boolean;
  runs: ExternalRunSummary[];
}

/** 外部智能体运行记录：默认只列进行中的（工作台轮询用），sessionId 过滤本会话派发的。 */
export async function getExternalRuns(
  sessionId?: string,
  activeOnly = true
): Promise<ExternalRunsData> {
  const args = ['external-agent', 'runs'];
  if (activeOnly) args.push('--active');
  if (sessionId) args.push('--session', sessionId);
  const output = await runCli(args, 30_000);
  const parsed = parseCliJson(output) as ExternalRunsData;
  return {
    ok: parsed.ok !== false,
    runs: Array.isArray(parsed.runs) ? parsed.runs : [],
  };
}

export async function cancelExternalRun(runId: string): Promise<{ ok: boolean; error?: string }> {
  if (!/^ext_[\w-]{1,80}$/.test(runId)) throw new Error('非法 run_id');
  const output = await runCli(['external-agent', 'cancel', runId], 30_000);
  return parseCliJson(output) as { ok: boolean; error?: string };
}

function assertInside(file: string, allowedDirs: string[]): void {
  const resolved = path.resolve(file);
  const ok = allowedDirs.some(
    (dir) => resolved === dir || resolved.startsWith(dir + path.sep)
  );
  if (!ok) throw new Error('文件不在允许的会话目录中');
}

export async function runExtraction(relPath: string, sessionId?: string): Promise<string> {
  const abs = path.resolve(CORTEXIA_ROOT, relPath);
  assertInside(abs, [
    path.join(PROJECT_DIR, '_sessions'),
    path.join(PROJECT_DIR, '_pending'),
  ]);
  if (!fs.existsSync(abs)) throw new Error('会话文件不存在');
  // 固定 session_id，提取产物和日志同名，方便历史页反查链尾
  const sid = sessionId || path.basename(abs, path.extname(abs));
  return runCli(['session-extract', '-f', abs, '-s', sid], 300_000);
}

// ---------------------------------------------------------------------------
// 会话日志：命名 / 清理
// ---------------------------------------------------------------------------

const SESSION_DIRS = [path.join(PROJECT_DIR, '_sessions'), path.join(PROJECT_DIR, '_pending')];

function resolveSessionLog(relPath: string): string {
  const abs = path.resolve(CORTEXIA_ROOT, relPath);
  assertInside(abs, SESSION_DIRS);
  if (!abs.toLowerCase().endsWith('.log')) throw new Error('只处理 .log 会话日志');
  return abs;
}

/**
 * 给会话起名：写入/替换日志头部的 `# 名称: xxx` 行。
 * 名称不参与文件名，所以改名不会影响已提取的会话 ID 和链图记录。
 * 日志还没生成时（用户先命名后发消息）先建一个最小头部。
 */
export function renameSession(relPath: string, title: string): { title: string } {
  const abs = resolveSessionLog(relPath);
  const clean = title.replace(/[\r\n]+/g, ' ').trim().slice(0, 60);
  if (!fs.existsSync(abs)) {
    const sid = path.basename(abs, '.log');
    const head = [`# 会话 ${sid}`, `# 开始时间: ${new Date().toISOString().slice(0, 19).replace('T', ' ')}`];
    if (clean) head.push(`# 名称: ${clean}`);
    head.push(`# ${'='.repeat(40)}`, '');
    fs.mkdirSync(path.dirname(abs), { recursive: true });
    fs.writeFileSync(abs, head.join('\n'), 'utf-8');
    return { title: clean };
  }
  const lines = fs.readFileSync(abs, 'utf-8').split(/\r?\n/);
  const titleLine = clean ? `# 名称: ${clean}` : null;

  // 只在头部注释块里找旧名称行，避免误伤正文里以 # 开头的 markdown
  let replaced = false;
  let lastHeader = -1;
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i].trim();
    if (!line) {
      if (lastHeader >= 0 && i > lastHeader + 1) break;
      continue;
    }
    if (!line.startsWith('#')) break;
    lastHeader = i;
    if (TITLE_LINE_RE.test(line)) {
      if (titleLine) {
        lines[i] = titleLine;
      } else {
        lines.splice(i, 1);
      }
      replaced = true;
      break;
    }
  }

  if (!replaced && titleLine) {
    // 插在 `# 会话 xxx` 之后；没有头部就放最前面
    const first = lines.findIndex((l) => l.startsWith('# 会话'));
    lines.splice(first >= 0 ? first + 1 : 0, 0, titleLine);
  }

  fs.writeFileSync(abs, lines.join('\n'), 'utf-8');
  return { title: clean };
}

/** 删除一份未提取的会话日志。返回删除的相对路径。 */
export function deleteSessionLog(relPath: string): string {
  const abs = resolveSessionLog(relPath);
  fs.unlinkSync(abs);
  return path.relative(CORTEXIA_ROOT, abs);
}

export interface CleanupResult {  removed: string[];
  kept: number;
}

/**
 * 清理会话日志：只删“没有正文”的空壳日志（心跳、测试、一两句 OK）。
 * 有正文的日志一律不动；正在运行的那个会话（currentSession）也跳过。
 * 日志只是 Web 聊天的运行态记录，不做三层提取；要提取的是 第三方会话记录/ 里的会话记录。
 */
export function cleanupSessions(currentSession?: string): CleanupResult {
  const removed: string[] = [];
  let kept = 0;
  const candidates = [
    ...sessionFiles(SESSION_DIRS[0], 'active'),
    ...sessionFiles(SESSION_DIRS[1], 'pending'),
  ];
  for (const file of candidates) {
    const isCurrent = Boolean(currentSession) && file.name === `${currentSession}.log`;
    if (file.extractable || isCurrent) {
      kept += 1;
      continue;
    }
    fs.unlinkSync(path.join(CORTEXIA_ROOT, file.path));
    removed.push(file.path);
  }
  return { removed, kept };
}

/** 日志里没有正文的空壳数量，给会话页做提示 */
export function countEmptyShells(currentSession?: string): number {
  return [
    ...sessionFiles(SESSION_DIRS[0], 'active'),
    ...sessionFiles(SESSION_DIRS[1], 'pending'),
  ].filter(
    (f) =>
      !f.extractable && !(currentSession && f.name === `${currentSession}.log`)
  ).length;
}

/**
 * 导入一份外部会话记录（第三方会话记录/*.md）并立刻三层提取。
 * 走 session-import --extract：转换格式 → 写入 _pending → 三层提取 → 链图注入。
 */
export async function importConversation(
  relPath: string,
  extract: boolean,
  sessionId?: string
): Promise<string> {
  const abs = path.resolve(CORTEXIA_ROOT, relPath);
  assertInside(abs, [CONVERSATION_DIR]);
  if (!fs.existsSync(abs)) throw new Error('会话记录文件不存在');
  const args = ['session-import', abs];
  if (sessionId) args.push('-s', sessionId);
  if (extract) args.push('--extract');
  return runCli(args, 900_000);
}

// ---------------------------------------------------------------------------
// 历史会话：三层提取产物（project/<项目>/sessions/*.yaml）
// ---------------------------------------------------------------------------

export interface HistoryTurn {
  role: 'user' | 'assistant' | 'other';
  content: string;
}

export interface HistorySession {
  /** 项目目录名（磁盘上的 slug） */
  projectDir: string;
  /** 提取时 LLM 给出的项目名 */
  project: string;
  sessionId: string;
  /** 会话日志里的 # 名称；没命名时由自动收尾补日期 */
  title: string;
  description: string;
  createdAt: string | null;
  confidence: number | null;
  turns: HistoryTurn[];
  /** 正文总字符数，列表页用来展示体量 */
  chars: number;
  /** 关联的链尾 ID（从 tails/*.yaml 里反查） */
  tailIds: string[];
  /** 原始来源（导入的外部第三方会话记录路径等） */
  source: string;
}

/** 第三方会话记录/ 下的外部会话记录（第三方导出、手动整理） */
export interface ConversationFile {
  name: string;
  path: string;
  size: number;
  modifiedAt: string;
}

export interface HistoryData {
  sessions: HistorySession[];
  projects: string[];
  totalTurns: number;
  /** 第三方会话记录/ 下的外部会话记录（已导入过的不再列出） */
  conversations: ConversationFile[];
  /** 与 Cortexia 的聊天记录（project/_sessions 下的 .log） */
  chatLogs: ChatLog[];
}

/** 只取顶层 key: value，够读 session_record 的头部字段 */
function readTopScalars(text: string): Record<string, string> {
  const out: Record<string, string> = {};
  for (const line of text.split(/\r?\n/)) {
    if (!line || /^\s/.test(line) || line.startsWith('-')) continue;
    const m = /^([A-Za-z_][\w]*):\s*(.*)$/.exec(line);
    if (!m) continue;
    let value = m[2].trim();
    if (
      (value.startsWith("'") && value.endsWith("'") && value.length >= 2) ||
      (value.startsWith('"') && value.endsWith('"') && value.length >= 2)
    ) {
      value = value.slice(1, -1).replace(/''/g, "'");
    }
    out[m[1]] = value;
  }
  return out;
}

/** 解析 session_parts: 下的 `- role: x` / `content: |` 块 */
function readSessionParts(text: string): HistoryTurn[] {
  const lines = text.split(/\r?\n/);
  const start = lines.findIndex((l) => /^session_parts:\s*$/.test(l));
  if (start < 0) return [];

  const turns: HistoryTurn[] = [];
  let role: HistoryTurn['role'] = 'other';
  let content: string[] = [];
  let mode: 'none' | 'literal' = 'none';
  let blockIndent = 0;

  const flush = () => {
    const body = content.join('\n').trim();
    if (body) turns.push({ role, content: body });
    content = [];
  };

  for (let i = start + 1; i < lines.length; i++) {
    const line = lines[i];
    const indent = line.length - line.trimStart().length;

    if (mode === 'literal' && (line.trim() === '' || indent > blockIndent)) {
      content.push(line.slice(Math.min(indent, blockIndent + 2)));
      continue;
    }
    mode = 'none';

    if (!line.trim()) continue;
    if (indent === 0 && !line.startsWith('-')) break; // 离开 session_parts

    const roleMatch = /^\s*-\s*role:\s*(.+)$/.exec(line);
    if (roleMatch) {
      flush();
      const r = roleMatch[1].trim().toLowerCase();
      role = r === 'user' ? 'user' : r === 'assistant' ? 'assistant' : 'other';
      continue;
    }
    const contentMatch = /^\s*content:\s*(.*)$/.exec(line);
    if (contentMatch) {
      const rest = contentMatch[1].trim();
      blockIndent = indent;
      if (rest === '|' || rest === '>' || rest === '|-' || rest === '>-') {
        mode = 'literal';
      } else if (rest) {
        content.push(rest.replace(/^'(.*)'$/, '$1').replace(/^"(.*)"$/, '$1'));
      }
      continue;
    }
  }
  flush();
  return turns;
}

/** tails/*.yaml 里 session_ref 指向哪个 session 文件 */
function tailIdsBySession(dir: string): Map<string, string[]> {
  const map = new Map<string, string[]>();
  for (const file of listFiles(path.join(dir, 'tails'), '.yaml')) {
    const text = readText(file);
    const scalars = readTopScalars(text);
    const ref = scalars.session_ref ?? '';
    const key = path.posix.basename(ref.replace(/\\/g, '/')).replace(/\.yaml$/i, '');
    if (!key) continue;
    const ids = map.get(key) ?? [];
    ids.push(scalars.tail_id ?? path.basename(file, '.yaml'));
    map.set(key, ids);
  }
  return map;
}

// ---------------------------------------------------------------------------
// 事实层（memory/）：一行条事实，按主题分文件
// ---------------------------------------------------------------------------

const MEMORY_DIR = path.join(CORTEXIA_ROOT, 'memory');
const COMMITMENTS_FILE = path.join(MEMORY_DIR, 'commitments.json');

/** 与 cortexia_session_extract._FACT_LINE_RE 保持一致 */
const FACT_LINE_RE =
  /^- (.+?)（(mem_\w+)，(\d{4}-\d{2}-\d{2})，(stated|inferred)(?:，(turn|task|long))?(?:，到期 (\d{4}-\d{2}-\d{2}))?）\s*$/;

export type FactLifecycle = 'turn' | 'task' | 'long';

export interface FactView {
  id: string;
  text: string;
  date: string;
  confidence: 'stated' | 'inferred';
  lifecycle: FactLifecycle;
  expires: string;
}

export interface FactTopic {
  /** 主题路径，如 健康/减脂 */
  topic: string;
  /** 相对 memory/ 的文件路径，如 健康/减脂.md */
  relPath: string;
  facts: FactView[];
  /** 被取代的历史条目 */
  history: FactView[];
}

export interface CommitmentView {
  id: string;
  text: string;
  due: string;
  status: 'open' | 'done' | 'dropped';
  createdAt: string;
  doneAt: string | null;
  overdue: boolean;
}

export interface MemoryData {
  topics: FactTopic[];
  commitments: CommitmentView[];
  essays: EssayView[];
  stats: {
    factCount: number;
    topicCount: number;
    historyCount: number;
    openCommitments: number;
    overdueCommitments: number;
    essayCount: number;
  };
}

export interface EssayView {
  relPath: string;
  title: string;
  type: string;
  status: string;
  trigger: string;
  lastReviewed: string;
  idleDays: number;
  tags: string[];
  domain: string[];
  body: string;
}

function parseFactLines(text: string): FactView[] {  const out: FactView[] = [];
  for (const line of text.split(/\r?\n/)) {
    const m = FACT_LINE_RE.exec(line.trim());
    if (!m) continue;
    out.push({
      id: m[2],
      text: m[1],
      date: m[3],
      confidence: m[4] === 'stated' ? 'stated' : 'inferred',
      lifecycle: (m[5] as FactLifecycle) || 'long',
      expires: m[6] || '',
    });
  }
  return out;
}

/** 解析历史行：格式是 `- 正文（id，日期，confidence） → 被 X 取代（日期）`，宽松匹配。 */
function parseHistoryLines(text: string): FactView[] {
  const out: FactView[] = [];
  const re = /^- (.+?)（(mem_\w+)，(\d{4}-\d{2}-\d{2})，(stated|inferred)）\s*→/;
  for (const line of text.split(/\r?\n/)) {
    const m = re.exec(line.trim());
    if (!m) continue;
    out.push({
      id: m[2],
      text: m[1],
      date: m[3],
      confidence: m[4] === 'stated' ? 'stated' : 'inferred',
      lifecycle: 'long',
      expires: '',
    });
  }
  return out;
}

function parseFrontmatter(text: string): {
  fields: Record<string, string>;
  body: string;
} {
  if (!text.startsWith('---')) return { fields: {}, body: text };
  const end = text.indexOf('\n---', 3);
  if (end < 0) return { fields: {}, body: text };
  const head = text.slice(3, end);
  const body = text.slice(end + 4).replace(/^\r?\n/, '');
  const fields: Record<string, string> = {};
  for (const line of head.split(/\r?\n/)) {
    const index = line.indexOf(':');
    if (index < 0) continue;
    const key = line.slice(0, index).trim();
    let value = line.slice(index + 1).trim();
    if (
      (value.startsWith('"') && value.endsWith('"')) ||
      (value.startsWith("'") && value.endsWith("'"))
    ) {
      value = value.slice(1, -1);
    }
    fields[key] = value;
  }
  return { fields, body };
}

function parseListValue(value: string | undefined): string[] {
  if (!value) return [];
  return value
    .replace(/^\[|\]$/g, '')
    .split(',')
    .map((item) => item.trim().replace(/^["']|["']$/g, ''))
    .filter(Boolean);
}

/** memory/随笔/ 下的长文想法：不参与事实行解析，单独展示。 */
function readEssays(): EssayView[] {
  const dir = path.join(MEMORY_DIR, '随笔');
  if (!fs.existsSync(dir)) return [];
  const essays: EssayView[] = [];
  const walk = (current: string) => {
    for (const entry of fs.readdirSync(current, { withFileTypes: true })) {
      const abs = path.join(current, entry.name);
      if (entry.isDirectory()) {
        walk(abs);
        continue;
      }
      if (!entry.name.endsWith('.md')) continue;
      const relPath = path.relative(MEMORY_DIR, abs).replace(/\\/g, '/');
      const { fields, body } = parseFrontmatter(readText(abs));
      const heading = body.match(/^#\s+(.+)$/m)?.[1]?.trim();
      const title = (heading ?? path.basename(abs, '.md')).replace(
        /^想法\s*[:：]\s*/,
        ''
      );
      const lastReviewed = fields.last_reviewed || fields.created_at || '';
      let idleDays = 0;
      if (lastReviewed) {
        const stamp = Date.parse(`${lastReviewed}T00:00:00`);
        if (Number.isFinite(stamp)) {
          idleDays = Math.max(0, Math.floor((Date.now() - stamp) / 86_400_000));
        }
      } else {
        try {
          idleDays = Math.max(
            0,
            Math.floor((Date.now() - fs.statSync(abs).mtimeMs) / 86_400_000)
          );
        } catch {
          idleDays = 0;
        }
      }
      essays.push({
        relPath,
        title,
        type: fields.type || '',
        status: fields.status || '待验证',
        trigger: fields.trigger || '',
        lastReviewed,
        idleDays,
        tags: parseListValue(fields.tags),
        domain: parseListValue(fields.domain),
        body: body.trim(),
      });
    }
  };
  walk(dir);
  return essays.sort(
    (a, b) =>
      (b.lastReviewed || '').localeCompare(a.lastReviewed || '') ||
      a.title.localeCompare(b.title, 'zh-CN')
  );
}

function readCommitments(): CommitmentView[] {
  const raw = readJson<unknown>(COMMITMENTS_FILE, []);
  if (!Array.isArray(raw)) return [];
  // 用本地时间比较：due 是本地时区写的（+08:00），用 UTC 的 now 比会差 8 小时
  const now = new Date().toLocaleString('sv-SE').replace(' ', 'T');
  return raw
    .filter((c): c is Record<string, unknown> => typeof c === 'object' && c !== null)
    .map((c) => {
      const status = c.status === 'done' || c.status === 'dropped' ? c.status : 'open';
      const due = typeof c.due === 'string' ? c.due : '';
      return {
        id: String(c.id ?? ''),
        text: String(c.text ?? ''),
        due,
        status,
        createdAt: String(c.created_at ?? ''),
        doneAt: typeof c.done_at === 'string' ? c.done_at : null,
        overdue: status === 'open' && Boolean(due) && due < now,
      };
    });
}

export function getMemory(): MemoryData {
  const topics: FactTopic[] = [];
  let factCount = 0;
  let historyCount = 0;

  if (fs.existsSync(MEMORY_DIR)) {
    const walk = (dir: string, inHistory: boolean) => {
      for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
        const abs = path.join(dir, entry.name);
        if (entry.isDirectory()) {
          if (!inHistory && entry.name === '随笔') continue;
          walk(abs, inHistory || entry.name === 'history');
          continue;
        }
        if (!entry.name.endsWith('.md')) continue;
        const rel = path.relative(MEMORY_DIR, abs).replace(/\\/g, '/');
        if (inHistory) {
          // 历史行的格式和正文不同（带 "→ 被 X 取代" 后缀），FACT_LINE_RE 匹配不上，
          // 直接数 "- " 开头的行。
          historyCount += readText(abs)
            .split(/\r?\n/)
            .filter((l) => l.trim().startsWith('- ')).length;
          continue;
        }
        const facts = parseFactLines(readText(abs));
        factCount += facts.length;
        topics.push({
          topic: rel.replace(/\.md$/, ''),
          relPath: rel,
          facts,
          history: [],
        });
      }
    };
    walk(MEMORY_DIR, false);

    // 历史条目挂回对应主题
    const historyDir = path.join(MEMORY_DIR, 'history');
    if (fs.existsSync(historyDir)) {
      for (const t of topics) {
        const histFile = path.join(historyDir, t.relPath);
        if (fs.existsSync(histFile)) t.history = parseHistoryLines(readText(histFile));
      }
    }
  }

  topics.sort((a, b) => a.topic.localeCompare(b.topic, 'zh-CN'));
  // 正文和历史都空的主题不展示（比如文件被手动清空）
  const visible = topics.filter((t) => t.facts.length > 0 || t.history.length > 0);
  const commitments = readCommitments();
  const open = commitments.filter((c) => c.status === 'open');
  const essays = readEssays();

  return {
    topics: visible,
    commitments,
    essays,
    stats: {
      factCount,
      topicCount: visible.length,
      historyCount,
      openCommitments: open.length,
      overdueCommitments: open.filter((c) => c.overdue).length,
      essayCount: essays.length,
    },
  };
}

/** 主题路径 -> memory/ 下的绝对路径，拒绝越界 */
function resolveMemoryFile(relPath: string): string {
  const normalized = relPath.replace(/\\/g, '/');
  if (!normalized.endsWith('.md') || normalized.includes('..') || normalized.startsWith('/')) {
    throw new Error('非法记忆路径');
  }
  // 用 path.join 而不是 path.resolve：Next 打包环境下 resolve 的行为可能不一致，
  // join 只拼接不规范化，配合上面的 .. 检查足够安全。
  const abs = path.join(MEMORY_DIR, ...normalized.split('/'));
  const rel = path.relative(MEMORY_DIR, abs);
  if (rel.startsWith('..') || path.isAbsolute(rel)) throw new Error('非法记忆路径');
  return abs;
}

export interface EditFactInput {
  relPath: string;
  factId: string;
  text: string;
}

/** 改一条事实的正文。写 editedAt 到行尾，不新建条目。 */
export function editFact(input: EditFactInput): { ok: true } {
  const abs = resolveMemoryFile(input.relPath);
  if (!fs.existsSync(abs)) throw new Error('记忆文件不存在');
  const text = input.text.trim();
  if (!text) throw new Error('正文不能为空');
  if (text.length > 200) throw new Error('正文过长');

  const lines = fs.readFileSync(abs, 'utf8').split(/\r?\n/);
  let hit = false;
  const next = lines.map((line) => {
    const m = FACT_LINE_RE.exec(line.trim());
    if (!m || m[2] !== input.factId) return line;
    hit = true;
    const tail = line.slice(line.lastIndexOf('（'));
    return `- ${text}${tail}`;
  });
  if (!hit) throw new Error('未找到该事实');
  fs.writeFileSync(abs, next.join('\n'), 'utf8');
  return { ok: true };
}

export interface DeleteFactInput {
  relPath: string;
  factId: string;
}

/** 删一条事实：写墓碑到 history，正文移除。不是物理抹掉。 */
export function deleteFact(input: DeleteFactInput): { ok: true } {
  const abs = resolveMemoryFile(input.relPath);
  if (!fs.existsSync(abs)) throw new Error('记忆文件不存在');

  const lines = fs.readFileSync(abs, 'utf8').split(/\r?\n/);
  let removed: FactView | null = null;
  const kept: string[] = [];
  for (const line of lines) {
    const m = FACT_LINE_RE.exec(line.trim());
    if (m && m[2] === input.factId) {
      removed = {
        id: m[2],
        text: m[1],
        date: m[3],
        confidence: m[4] === 'stated' ? 'stated' : 'inferred',
        lifecycle: (m[5] as FactLifecycle) || 'long',
        expires: m[6] || '',
      };
      continue;
    }
    kept.push(line);
  }
  if (!removed) throw new Error('未找到该事实');

  const histFile = path.join(MEMORY_DIR, 'history', input.relPath);
  fs.mkdirSync(path.dirname(histFile), { recursive: true });
  const today = new Date().toISOString().slice(0, 10);
  const histLines = fs.existsSync(histFile)
    ? fs.readFileSync(histFile, 'utf8').split(/\r?\n/)
    : [`# ${input.relPath.replace(/\.md$/, '')}（历史）`, ''];
  histLines.push(
    `- ${removed.text}（${removed.id}，${removed.date}，${removed.confidence}） → 用户删除（${today}）`
  );
  fs.writeFileSync(histFile, histLines.join('\n'), 'utf8');
  fs.writeFileSync(abs, kept.join('\n'), 'utf8');
  return { ok: true };
}

export interface UpdateCommitmentInput {
  id: string;
  status: 'done' | 'dropped';
}

export function updateCommitment(input: UpdateCommitmentInput): { ok: true } {
  const raw = readJson<unknown>(COMMITMENTS_FILE, []);
  if (!Array.isArray(raw)) throw new Error('承诺文件格式异常');
  let hit = false;
  const now = new Date().toLocaleString('sv-SE').replace(' ', 'T');
  const next = raw.map((c) => {
    if (typeof c !== 'object' || c === null) return c;
    const item = c as Record<string, unknown>;
    if (item.id !== input.id) return item;
    hit = true;
    return {
      ...item,
      status: input.status,
      done_at: input.status === 'done' ? now : item.done_at ?? null,
    };
  });
  if (!hit) throw new Error('未找到该承诺');
  fs.writeFileSync(COMMITMENTS_FILE, JSON.stringify(next, null, 2), 'utf8');
  return { ok: true };
}

export function getHistory(): HistoryData {
  const sessions: HistorySession[] = [];
  const projectNames = new Set<string>();

  for (const dir of listDirs(PROJECT_DIR)) {
    const dirName = path.basename(dir);
    if (dirName.startsWith('_')) continue;
    const tailMap = tailIdsBySession(dir);
    for (const file of listFiles(path.join(dir, 'sessions'), '.yaml')) {
      const text = readText(file);
      if (!text) continue;
      const scalars = readTopScalars(text);
      const turns = readSessionParts(text);
      if (turns.length === 0) continue;
      const project = scalars.project || dirName;
      projectNames.add(project);
      const confidence = Number.parseFloat(scalars.confidence ?? '');
      sessions.push({
        projectDir: dirName,
        project,
        sessionId: scalars.session_id || path.basename(file, '.yaml'),
        title: scalars.title ?? '',
        description: scalars.description ?? '',
        createdAt: scalars.created_at || null,
        confidence: Number.isFinite(confidence) ? confidence : null,
        turns,
        chars: turns.reduce((sum, t) => sum + t.content.length, 0),
        tailIds: tailMap.get(path.basename(file, '.yaml')) ?? [],
        source: scalars.session_ref ?? '',
      });
    }
  }

  // 已经导入并提取过的第三方记录不再列在「第三方会话记录」里
  const imported = new Set<string>();
  for (const s of sessions) {
    if (s.sessionId.startsWith('import_')) imported.add(s.sessionId.slice('import_'.length));
    const m = /[\\/]第三方会话记录[\\/]([^\\/]+?)(?:\\.md)?$/i.exec(s.source);
    if (m) imported.add(m[1]);
  }

  sessions.sort((a, b) => (b.createdAt ?? '').localeCompare(a.createdAt ?? ''));
  return {
    sessions,
    projects: [...projectNames].sort((a, b) => a.localeCompare(b, 'zh-CN')),
    totalTurns: sessions.reduce((sum, s) => sum + s.turns.length, 0),
    conversations: listFiles(CONVERSATION_DIR, '.md')
      .filter((file) => !imported.has(path.basename(file, path.extname(file))))
      .map((file) => {
        const stat = fs.statSync(file);
        return {
          name: path.basename(file),
          path: path.relative(CORTEXIA_ROOT, file),
          size: stat.size,
          modifiedAt: stat.mtime.toISOString(),
        };
      })
      .sort((a, b) => b.modifiedAt.localeCompare(a.modifiedAt)),
    chatLogs: getChatLogs(),
  };
}

function isSafeSegment(name: string): boolean {
  return (
    name.length > 0 &&
    name.length <= 160 &&
    !/[\/:*?"<>|\u0000-\u001f]/.test(name) &&
    name !== '.' &&
    name !== '..'
  );
}

export interface DeleteHistoryInput {
  projectDir: string;
  sessionId: string;
  /** 已提取会话的链尾 ID；没提取过就传空数组 */
  tailIds: string[];
}

export interface DeleteHistoryResult {
  removedFiles: string[];
  removedTails: string[];
  prunedHeads: number;
  output: string;
}

/**
 * 删除一条历史会话：会话 YAML + 同 ID 的尾链/云团 YAML，
 * 已提取的再删对应链尾（及关联边），顺带清理空链首。
 */
export async function deleteHistorySession(
  input: DeleteHistoryInput
): Promise<DeleteHistoryResult> {
  const { projectDir, sessionId } = input;
  // 项目目录/会话 ID 来自磁盘上的真实文件名，只挡路径分隔符和 .. 这类穿越
  if (!isSafeSegment(projectDir) || projectDir.startsWith('_')) {
    throw new Error('非法项目目录');
  }
  if (!isSafeSegment(sessionId) || sessionId.includes('..')) throw new Error('非法会话 ID');

  const projectRoot = path.join(PROJECT_DIR, projectDir);
  const targets = [
    path.join(projectRoot, 'sessions', `${sessionId}.yaml`),
    path.join(projectRoot, 'tails', `${sessionId}.yaml`),
    path.join(projectRoot, 'cloud', `${sessionId}_cloud.yaml`),
  ];
  const removedFiles: string[] = [];
  for (const file of targets) {
    assertInside(file, [projectRoot]);
    if (fs.existsSync(file)) {
      fs.unlinkSync(file);
      removedFiles.push(path.relative(CORTEXIA_ROOT, file));
    }
  }
  if (removedFiles.length === 0) throw new Error('会话文件不存在或已被删除');

  const { removedTails, prunedHeads, output } = await removeChainTails(input.tailIds);

  // 项目目录空了（只剩空子目录）就顺手清掉，免得历史页/项目页留空壳
  for (const sub of ['sessions', 'tails', 'cloud']) {
    const dir = path.join(projectRoot, sub);
    try {
      if (fs.readdirSync(dir).length === 0) fs.rmdirSync(dir);
    } catch {
      // 目录不存在或非空，跳过
    }
  }
  try {
    if (fs.readdirSync(projectRoot).length === 0) fs.rmdirSync(projectRoot);
  } catch {
    // 跳过
  }

  return { removedFiles, removedTails, prunedHeads, output };
}

/** 删链尾 + 清理空链首（只清会话产生的，带 领域:xx 别名的笔记链首保留） */
async function removeChainTails(
  ids: string[]
): Promise<{ removedTails: string[]; prunedHeads: number; output: string }> {
  const tailIds = [...new Set(ids)].filter((t) => /^t_[0-9a-f]{12}$/.test(t));
  if (tailIds.length === 0) return { removedTails: [], prunedHeads: 0, output: '' };
  const output = await runCli(['chain', 'remove', ...tailIds, '--prune-heads']);
  const removedTails = tailIds.filter((t) => output.includes(`- ${t}`));
  const m = /清理空链首:\s*(\d+)/.exec(output);
  return { removedTails, prunedHeads: m ? Number(m[1]) : 0, output };
}

export interface BatchDeleteInput {
  /** 已提取会话 */
  sessions: { projectDir: string; sessionId: string; tailIds: string[] }[];
  /** 聊天日志（_sessions / _archive 下的 .log） */
  logs: string[];
  /** 第三方会话记录（第三方会话记录/*.md） */
  conversations: string[];
}

export interface BatchDeleteResult {
  removedFiles: string[];
  removedTails: string[];
  prunedHeads: number;
  errors: string[];
}

/** 批量删除：逐项尽力删除，单项失败不影响其他项 */
export async function deleteHistoryBatch(input: BatchDeleteInput): Promise<BatchDeleteResult> {
  const result: BatchDeleteResult = { removedFiles: [], removedTails: [], prunedHeads: 0, errors: [] };

  for (const item of input.sessions) {
    try {
      const single = await deleteHistorySession(item);
      result.removedFiles.push(...single.removedFiles);
      result.removedTails.push(...single.removedTails);
      result.prunedHeads += single.prunedHeads;
    } catch (error) {
      result.errors.push(`${item.projectDir}/${item.sessionId}: ${messageOf(error)}`);
    }
  }

  for (const relPath of input.logs) {
    try {
      result.removedFiles.push(deleteSessionLog(relPath));
    } catch (error) {
      result.errors.push(`${relPath}: ${messageOf(error)}`);
    }
  }

  for (const relPath of input.conversations) {
    try {
      const abs = path.resolve(CORTEXIA_ROOT, relPath);
      assertInside(abs, [CONVERSATION_DIR]);
      if (!fs.existsSync(abs)) throw new Error('文件不存在');
      fs.unlinkSync(abs);
      result.removedFiles.push(path.relative(CORTEXIA_ROOT, abs));
    } catch (error) {
      result.errors.push(`${relPath}: ${messageOf(error)}`);
    }
  }

  return result;
}

function messageOf(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

export async function runScaffold(name: string, description: string): Promise<string> {
  const safeName = name.trim().slice(0, 80);
  if (!safeName) throw new Error('项目名不能为空');
  const desc = description.trim().slice(0, 2000);
  if (!desc) throw new Error('项目描述不能为空');
  return runCli(
    ['scaffold', '-n', safeName, '-d', desc, '--create'],
    300_000
  );
}

export interface FinishSessionResult {
  output: string;
  extracted: boolean;
  pendingPath: string | null;
}

/**
 * 完结 Web 会话：把 _sessions/<id>.log 移入 _pending，
 * 可选地立刻执行三层提取。
 */
export async function finishSession(
  sessionId: string,
  extract: boolean,
  title?: string
): Promise<FinishSessionResult> {
  if (!/^[\w.-]{1,80}$/.test(sessionId)) {
    throw new Error('非法会话 ID');
  }

  // 先落名字再完结，这样 _pending 里的日志和提取结果都带着它
  if (title && title.trim()) {
    const logPath = path.join(PROJECT_DIR, '_sessions', `${sessionId}.log`);
    if (fs.existsSync(logPath)) {
      renameSession(path.relative(CORTEXIA_ROOT, logPath), title);
    }
  }

  const finishOutput = await runCli(['session-finish', '-s', sessionId]);
  const pending = path.join(PROJECT_DIR, '_pending', `${sessionId}.log`);
  if (!fs.existsSync(pending)) {
    return { output: finishOutput, extracted: false, pendingPath: null };
  }

  // 交接简报：新会话靠它继承称谓、语气和未完成事项。失败不影响完结流程。
  let handoffOutput = '';
  try {
    handoffOutput = await runCli(['session-handoff', '-s', sessionId], 120_000);
  } catch (error) {
    handoffOutput = `交接简报生成失败：${error instanceof Error ? error.message : String(error)}`;
  }

  if (!extract) {
    return {
      output: [finishOutput, handoffOutput].filter(Boolean).join('\n'),
      extracted: false,
      pendingPath: path.relative(CORTEXIA_ROOT, pending),
    };
  }

  const extractOutput = await runCli(
    ['session-extract', '-f', pending, '-s', sessionId],
    300_000
  );
  return {
    output: [finishOutput, handoffOutput, extractOutput].filter(Boolean).join('\n'),
    extracted: true,
    pendingPath: path.relative(CORTEXIA_ROOT, pending),
  };
}

// ---------------------------------------------------------------------------
// API 与插件配置（高德 / 企业微信 / 立创商城 / 硬件 MQTT / EDA / 学术搜索）
// ---------------------------------------------------------------------------

const CORTEXIA_DIR = path.join(CORTEXIA_ROOT, '.cortexia');
const WECOM_FILE = path.join(CORTEXIA_DIR, 'wecom.json');
const HARDWARE_FILE = path.join(CORTEXIA_DIR, 'hardware.json');
const EDA_FILE = path.join(CORTEXIA_DIR, 'eda.json');
const COMPONENT_HUB_FILE = path.join(CORTEXIA_DIR, 'component_hub.json');

export interface ApiConfigStatus {
  configured: boolean;
  detail: string;
}

export interface AmapConfig {
  webservice_key: string;
  configured: boolean;
}

export interface WecomConfig {
  bot_id: string;
  secret: string;
  has_secret: boolean;
  api_base: string;
  allowed_users: string[];
  tool_mode: string;
  configured: boolean;
}

export interface ComponentHubConfig {
  port: number;
  project_dir: string;
  auto_start: boolean;
  service_running: boolean;
  lcsc_app_id: string;
  lcsc_access_key: string;
  lcsc_has_secret: boolean;
  lcsc_configured: boolean;
}

export interface HardwareConfig {
  host: string;
  port: number;
  username: string;
  password: string;
  has_password: boolean;
  devices: { name: string; label: string; type: string }[];
  configured: boolean;
}

export interface EdaConfig {
  exe: string;
  default_exe: string;
  exists: boolean;
}

export interface AcademicConfig {
  deepxiv_token: string;
  has_token: boolean;
  search_provider: string;
}

export interface ApiSettingsData {
  amap: AmapConfig;
  wecom: WecomConfig;
  componentHub: ComponentHubConfig;
  hardware: HardwareConfig;
  eda: EdaConfig;
  academic: AcademicConfig;
}

function backupFile(file: string, prefix: string): void {
  try {
    if (!fs.existsSync(file)) return;
    const backupDir = path.join(CORTEXIA_DIR, 'backups');
    fs.mkdirSync(backupDir, { recursive: true });
    const stamp = new Date().toISOString().replace(/[:.]/g, '-');
    fs.copyFileSync(file, path.join(backupDir, `${prefix}-${stamp}.json`));
  } catch {
    // 备份失败不阻塞保存
  }
}

function writeJsonFile(file: string, data: unknown, backupPrefix?: string): void {
  fs.mkdirSync(path.dirname(file), { recursive: true });
  if (backupPrefix) backupFile(file, backupPrefix);
  fs.writeFileSync(file, JSON.stringify(data, null, 2) + '\n', 'utf8');
}

const DEFAULT_EDA_EXE = 'D:\\software\\嘉立创EDA\\lceda-pro\\lceda-pro.exe';

function componentHubBase(port: number): string {
  return `http://127.0.0.1:${port}`;
}

async function fetchJson(url: string, init?: RequestInit, timeoutMs = 4000): Promise<{ status: number; data: unknown }> {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const res = await fetch(url, { ...init, signal: controller.signal, cache: 'no-store' });
    const text = await res.text();
    let data: unknown = null;
    try {
      data = JSON.parse(text);
    } catch {
      data = { raw: text };
    }
    return { status: res.status, data };
  } finally {
    clearTimeout(timer);
  }
}

export async function getApiSettings(): Promise<ApiSettingsData> {
  const cfg = readJson<Record<string, unknown>>(CONFIG_FILE, {});
  const amap = (cfg.amap ?? {}) as Record<string, unknown>;
  const amapKey = asString(amap.webservice_key);

  const wecom = readJson<Record<string, unknown>>(WECOM_FILE, {});
  const wecomSecret = asString(wecom.secret);
  const wecomBot = asString(wecom.bot_id);

  const hubCfg = readJson<Record<string, unknown>>(COMPONENT_HUB_FILE, {});
  const hubPort = asNumber(hubCfg.port, 5000) || 5000;
  let serviceRunning = false;
  let lcscAppId = '';
  let lcscAccessKey = '';
  let lcscHasSecret = false;
  try {
    const health = await fetchJson(`${componentHubBase(hubPort)}/api/data/health`, undefined, 1500);
    serviceRunning = health.status === 200;
    if (serviceRunning) {
      const creds = await fetchJson(`${componentHubBase(hubPort)}/api/credentials`, undefined, 2000);
      const d = (creds.data ?? {}) as Record<string, unknown>;
      lcscAppId = asString(d.appId);
      lcscAccessKey = asString(d.accessKey);
      lcscHasSecret = Boolean(d.hasSecret);
    }
  } catch {
    serviceRunning = false;
  }

  const hardware = readJson<Record<string, unknown>>(HARDWARE_FILE, {});
  const broker = (hardware.broker ?? {}) as Record<string, unknown>;
  const devices = Array.isArray(hardware.devices)
    ? (hardware.devices as Record<string, unknown>[]).map((d) => ({
        name: asString(d.name),
        label: asString(d.label),
        type: asString(d.type, 'mqtt'),
      }))
    : [];

  const eda = readJson<Record<string, unknown>>(EDA_FILE, {});
  const edaExe = asString(eda.exe) || DEFAULT_EDA_EXE;

  const academic = (cfg.academic ?? {}) as Record<string, unknown>;
  const deepxivToken = asString(academic.deepxiv_token) || process.env.DEEPXIV_TOKEN || '';

  return {
    amap: {
      webservice_key: amapKey,
      configured: Boolean(amapKey),
    },
    wecom: {
      bot_id: wecomBot,
      secret: '',
      has_secret: Boolean(wecomSecret),
      api_base: asString(wecom.api_base) || 'http://127.0.0.1:8765',
      allowed_users: Array.isArray(wecom.allowed_users)
        ? (wecom.allowed_users as unknown[]).map((u) => String(u))
        : [],
      tool_mode: asString(wecom.tool_mode) || 'ask',
      configured: Boolean(wecomBot && wecomSecret),
    },
    componentHub: {
      port: hubPort,
      project_dir: asString(hubCfg.project_dir) || 'workspace/项目/component-hub',
      auto_start: hubCfg.auto_start === undefined ? true : Boolean(hubCfg.auto_start),
      service_running: serviceRunning,
      lcsc_app_id: lcscAppId,
      lcsc_access_key: lcscAccessKey,
      lcsc_has_secret: lcscHasSecret,
      lcsc_configured: Boolean(lcscAppId && lcscAccessKey && lcscHasSecret),
    },
    hardware: {
      host: asString(broker.host) || 'broker.emqx.io',
      port: asNumber(broker.port, 1883) || 1883,
      username: asString(broker.username),
      password: '',
      has_password: Boolean(asString(broker.password)),
      devices,
      configured: Boolean(asString(broker.host)),
    },
    eda: {
      exe: edaExe,
      default_exe: DEFAULT_EDA_EXE,
      exists: fs.existsSync(edaExe),
    },
    academic: {
      deepxiv_token: deepxivToken,
      has_token: Boolean(deepxivToken),
      search_provider: asString(cfg.search_provider) || 'duckduckgo',
    },
  };
}

export async function saveApiSettings(patch: Record<string, unknown>): Promise<ApiSettingsData> {
  const cfg = readJson<Record<string, unknown>>(CONFIG_FILE, {});
  let cfgChanged = false;

  if (isRecord(patch.amap)) {
    const key = asString(patch.amap.webservice_key).trim();
    cfg.amap = { ...(isRecord(cfg.amap) ? cfg.amap : {}), webservice_key: key };
    cfgChanged = true;
  }

  if (isRecord(patch.academic)) {
    const token = asString(patch.academic.deepxiv_token).trim();
    const provider = asString(patch.academic.search_provider).trim();
    const currentAcademic = isRecord(cfg.academic) ? cfg.academic : {};
    if (token || currentAcademic.deepxiv_token) {
      cfg.academic = { ...currentAcademic, deepxiv_token: token };
    } else if ('academic' in cfg) {
      delete cfg.academic;
    }
    if (provider && provider !== 'duckduckgo') cfg.search_provider = provider;
    else delete cfg.search_provider;
    cfgChanged = true;
  }

  if (cfgChanged) writeJsonFile(CONFIG_FILE, cfg, 'config');

  if (isRecord(patch.wecom)) {
    const current = readJson<Record<string, unknown>>(WECOM_FILE, {});
    const next: Record<string, unknown> = { ...current };
    if ('bot_id' in patch.wecom) next.bot_id = asString(patch.wecom.bot_id).trim();
    if ('secret' in patch.wecom) {
      const secret = asString(patch.wecom.secret).trim();
      if (secret) next.secret = secret;
    }
    if ('api_base' in patch.wecom) next.api_base = asString(patch.wecom.api_base).trim() || 'http://127.0.0.1:8765';
    if ('allowed_users' in patch.wecom) {
      const raw = patch.wecom.allowed_users;
      next.allowed_users = Array.isArray(raw)
        ? raw.map((u) => String(u).trim()).filter(Boolean)
        : asString(raw).split(/[,\n，]/).map((u) => u.trim()).filter(Boolean);
    }
    if ('tool_mode' in patch.wecom) next.tool_mode = asString(patch.wecom.tool_mode).trim() || 'ask';
    writeJsonFile(WECOM_FILE, next, 'wecom');
  }

  if (isRecord(patch.hardware)) {
    const current = readJson<Record<string, unknown>>(HARDWARE_FILE, {});
    const broker = { ...(isRecord(current.broker) ? current.broker : {}) };
    if ('host' in patch.hardware) broker.host = asString(patch.hardware.host).trim();
    if ('port' in patch.hardware) broker.port = asNumber(patch.hardware.port, 1883) || 1883;
    if ('username' in patch.hardware) broker.username = asString(patch.hardware.username).trim();
    if ('password' in patch.hardware) {
      const password = asString(patch.hardware.password);
      if (password) broker.password = password;
    }
    const next: Record<string, unknown> = { ...current, broker };
    if (!Array.isArray(next.devices)) next.devices = [];
    writeJsonFile(HARDWARE_FILE, next, 'hardware');
  }

  if (isRecord(patch.eda)) {
    const exe = asString(patch.eda.exe).trim();
    if (exe) writeJsonFile(EDA_FILE, { ...readJson<Record<string, unknown>>(EDA_FILE, {}), exe }, 'eda');
  }

  if (isRecord(patch.componentHub)) {
    const current = readJson<Record<string, unknown>>(COMPONENT_HUB_FILE, {});
    const next: Record<string, unknown> = { ...current };
    if ('port' in patch.componentHub) next.port = asNumber(patch.componentHub.port, 5000) || 5000;
    if ('project_dir' in patch.componentHub) {
      next.project_dir = asString(patch.componentHub.project_dir).trim() || 'workspace/项目/component-hub';
    }
    if ('auto_start' in patch.componentHub) next.auto_start = Boolean(patch.componentHub.auto_start);
    writeJsonFile(COMPONENT_HUB_FILE, next, 'component_hub');

    if (isRecord(patch.componentHub.lcsc)) {
      const lcsc = patch.componentHub.lcsc;
      const payload: Record<string, string> = {};
      for (const key of ['appId', 'accessKey', 'secretKey']) {
        const value = asString(lcsc[key]).trim();
        if (value) payload[key] = value;
      }
      if (Object.keys(payload).length > 0) {
        const port = asNumber(next.port, 5000) || 5000;
        const res = await fetchJson(`${componentHubBase(port)}/api/credentials`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload),
        }, 5000);
        if (res.status !== 200) {
          const d = (res.data ?? {}) as Record<string, unknown>;
          throw new Error(asString(d.message) || `保存 LCSC 凭据失败: HTTP ${res.status}`);
        }
      }
    }
  }

  return getApiSettings();
}

export async function testApiConnection(
  target: string,
  payload: Record<string, unknown>
): Promise<{ ok: boolean; message: string; detail?: unknown }> {
  if (target === 'amap') {
    const key = asString(payload.webservice_key).trim();
    if (!key) return { ok: false, message: '缺少高德 Key' };
    try {
      const res = await fetchJson(
        `https://restapi.amap.com/v3/geocode/geo?address=${encodeURIComponent('北京')}&key=${encodeURIComponent(key)}`,
        undefined,
        8000
      );
      const d = (res.data ?? {}) as Record<string, unknown>;
      if (asString(d.status) === '1') return { ok: true, message: '高德 Key 有效' };
      return { ok: false, message: asString(d.info) || '高德 Key 无效', detail: d };
    } catch (error) {
      return { ok: false, message: error instanceof Error ? error.message : String(error) };
    }
  }

  if (target === 'componentHub') {
    const port = asNumber(payload.port, 5000) || 5000;
    try {
      const health = await fetchJson(`${componentHubBase(port)}/api/data/health`, undefined, 2000);
      if (health.status !== 200) return { ok: false, message: `component-hub 返回 HTTP ${health.status}` };
      const creds = await fetchJson(`${componentHubBase(port)}/api/credentials`, undefined, 3000);
      const d = (creds.data ?? {}) as Record<string, unknown>;
      if (d.configured) return { ok: true, message: '服务在线，LCSC 凭据已配置' };
      return { ok: true, message: '服务在线，但 LCSC 凭据未配置' };
    } catch (error) {
      return { ok: false, message: `component-hub 服务不可达: ${error instanceof Error ? error.message : String(error)}` };
    }
  }

  if (target === 'hardware') {
    const host = asString(payload.host).trim();
    const port = asNumber(payload.port, 1883) || 1883;
    if (!host) return { ok: false, message: '缺少 broker 地址' };
    const net = await import('node:net');
    return new Promise((resolve) => {
      const socket = net.connect({ host, port });
      const timer = setTimeout(() => {
        socket.destroy();
        resolve({ ok: false, message: `连接 ${host}:${port} 超时` });
      }, 5000);
      socket.once('connect', () => {
        clearTimeout(timer);
        socket.destroy();
        resolve({ ok: true, message: `TCP 连接 ${host}:${port} 成功` });
      });
      socket.once('error', (error) => {
        clearTimeout(timer);
        resolve({ ok: false, message: error.message });
      });
    });
  }

  if (target === 'eda') {
    const exe = asString(payload.exe).trim();
    if (!exe) return { ok: false, message: '缺少 EDA 可执行文件路径' };
    return fs.existsSync(exe)
      ? { ok: true, message: '找到 lceda-pro 可执行文件' }
      : { ok: false, message: `文件不存在: ${exe}` };
  }

  return { ok: false, message: `未知测试目标: ${target}` };
}

// ---------------------------------------------------------------------------
// LLM 供应商漂移巡检 / 验真（接口测谎仪接进主动式防线）
// ---------------------------------------------------------------------------

function extractCliJson(output: string): unknown {
  const text = output.trim();
  const start = text.indexOf('{');
  const end = text.lastIndexOf('}');
  if (start < 0 || end <= start) {
    throw new Error(`后端没有返回 JSON：${text.slice(0, 200) || '(空输出)'}`);
  }
  return JSON.parse(text.slice(start, end + 1));
}

export interface LlmDriftProviderStatus {
  name: string;
  last_probe_at: string | null;
  last_verdict: string | null;
  baseline_model: string | null;
  last_model_guess: string | null;
  drift_count: number;
  last_drift_at: string | null;
  last_verify: { at?: string; verdict?: string; matched?: string; reason?: string; fingerprint?: string } | null;
  last_reasons: string[];
}

export interface LlmDriftStatus {
  enabled: boolean;
  interval_hours: number | null;
  targets: number;
  providers: LlmDriftProviderStatus[];
  drifted: string[];
}

export async function getLlmDriftStatus(): Promise<LlmDriftStatus> {
  const output = await runCli(['llm-drift', 'status', '--json'], 30_000);
  return extractCliJson(output) as LlmDriftStatus;
}

export async function runLlmDriftProbe(provider: string): Promise<Record<string, unknown>> {
  const output = await runCli(['llm-drift', 'probe', provider], 120_000);
  return extractCliJson(output) as Record<string, unknown>;
}

export async function runLlmDriftVerify(provider: string): Promise<Record<string, unknown>> {
  const output = await runCli(['llm-drift', 'verify', provider], 700_000);
  return extractCliJson(output) as Record<string, unknown>;
}
