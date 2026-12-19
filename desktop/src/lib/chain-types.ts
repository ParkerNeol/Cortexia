/**
 * 链图共享类型与常量。
 * 这个文件必须保持纯数据（无 node:fs 等 Node 模块），
 * 客户端组件可以直接 import，不会把服务端代码打进浏览器 bundle。
 */

/** 维度 key → 显示名，与 cortexia_chain.DIMENSIONS 保持一致 */
export const DIMENSIONS: Record<string, string> = {
  values: '价值观与心智底层',
  social: '社会拓扑与人际关系网',
  profile: '用户画像',
  knowledge: '知识',
  expert: '专家知识',
  timeline: '时空与动态时间线',
  emotion: '情绪、创伤与心理流变',
  decision: '决策与行动记录',
  body: '身体与生活状态',
  project: '项目',
};

/** 学科领域（knowledge 内部的分区依据，来自链首别名 "领域:xx"） */
export const DOMAIN_OTHER = '其他';

export const DOMAIN_ORDER = ['计算机', '物理', '光学', '数学', '电子', '知识管理', '随笔', DOMAIN_OTHER];

export interface ChainHeadView {
  id: string;
  keyword: string;
  tailCount: number;
  tailIds: string[];
  dimension: string;
  recallPolicy: string;
  /** 学科领域；非 knowledge 链首或未标注时为空串 */
  domain: string;
  /** 按笔记目录统计的挂载数：目录名 → 挂载笔记数（只含笔记链尾） */
  folderDegree: Record<string, number>;
  updatedAt: string | null;
}

export interface ChainTailView {
  id: string;
  title: string;
  summary: string;
  sessionId: string;
  createdAt: string | null;
  headIds: string[];
  headKeywords: string[];
  connectionCount: number;
  /** 知识笔记链尾（session_id 以 note: 开头） */
  isNote: boolean;
  /** 笔记链尾的源文件相对路径 */
  sourcePath: string;
  /** 笔记链尾的学科领域（按目录归类） */
  domain: string;
  /** 笔记链尾的一级目录（云团名），如 "物理光学"；会话链尾为空串 */
  folder: string;
  /** 链尾挂载的维度集合（链首维度的并集） */
  dimensions: string[];
  /** 链尾的主维度：挂载链首最多的维度 */
  primaryDimension: string;
  /** 链尾是否跨维度（挂载了 2 个以上维度的链首） */
  crossDimension: boolean;
}

export interface ChainData {
  stats: {
    headsCount: number;
    tailsCount: number;
    noteTailsCount: number;
    sessionTailsCount: number;
    edgesCount: number;
    gravityEdges: number;
    relevanceEdges: number;
    pulseLines: number;
    avgHeadsPerTail: number;
    avgTailsPerHead: number;
    dimensions: Record<string, { heads: number; tails: number; edges: number }>;
    /** 学科领域分布（knowledge 内部） */
    domains: Record<string, { heads: number; tails: number }>;
    /** 跨维度链尾数：挂载了 2 个以上维度链首的链尾 */
    crossDimensionTails: number;
  };
  heads: ChainHeadView[];
  tails: ChainTailView[];
  edges: { headId: string; tailId: string }[];
  gravity: { aId: string; aTitle: string; bId: string; bTitle: string; weight: number }[];
  /** 跨维度引力边：两端链尾的主维度不同 */
  crossGravity: { aId: string; aTitle: string; bId: string; bTitle: string; weight: number }[];
  /** 脉线：召回时自动加固的链尾对 */
  pulseLines: { aId: string; bId: string; weight: number }[];
  /** 云团分布：一级目录 → 笔记数 / 核心链首数 */
  clouds: Record<string, { notes: number; cores: number; domain: string }>;
  duplicates: { title: string; summary: string; ids: string[] }[];
  lastUpdated: string | null;
}
