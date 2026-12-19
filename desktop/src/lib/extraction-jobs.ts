import fs from 'node:fs';
import path from 'node:path';
import { spawn } from 'node:child_process';
/** Cortexia 根目录（与 cortexia.ts 保持一致；这里单独算，避免循环依赖） */
const CORTEXIA_ROOT = (() => {
  const fromEnv = process.env.CORTEXIA_ROOT;
  if (fromEnv) return path.resolve(fromEnv);
  const cwd = process.cwd();
  return path.basename(cwd).toLowerCase() === 'cortexia-web'
    ? path.resolve(cwd, '..')
    : cwd;
})();

/**
 * 提取任务管理器：三层提取跑在 Node 进程里，和浏览器页面无关。
 * 切页、刷新、关标签都不会打断；重新打开历史页时按任务 ID 重新订阅进度。
 */

export type ExtractionKind = 'chatLog' | 'conversation' | 'knowledge';
export type ExtractionStatus = 'running' | 'done' | 'error';

export interface ExtractionStep {
  /** 任务内单调递增 */
  seq: number;
  /** 1-4，对应界面上的步骤条 */
  phase: number;
  label: string;
  /** 原始输出行，展开时看 */
  raw: string;
  at: number;
}

/** 一次 LLM 调用：哪个后端、哪个模型、发了多少 token、花了多久 */
export interface LlmCall {
  seq: number;
  backend: string;
  model: string;
  tier: string;
  stage: string;
  ok: boolean;
  promptTokens: number;
  completionTokens: number;
  totalTokens: number;
  ms: number;
  /** token 数是服务端返回的还是本地估算的 */
  estimated: boolean;
  error: string | null;
  at: number;
}

/** 整个任务的 LLM 用量汇总 */
export interface LlmSummary {
  calls: number;
  failed: number;
  promptTokens: number;
  completionTokens: number;
  totalTokens: number;
  ms: number;
  /** 按后端汇总，按 token 从多到少 */
  backends: {
    backend: string;
    model: string;
    calls: number;
    failed: number;
    totalTokens: number;
    ms: number;
  }[];
}

export interface ExtractionJob {
  id: string;
  kind: ExtractionKind;
  /** 展示名：聊天记录标题或第三方记录文件名 */
  label: string;
  /** 相对 Cortexia 根目录的源文件路径 */
  path: string;
  sessionId: string;
  status: ExtractionStatus;
  startedAt: number;
  finishedAt: number | null;
  steps: ExtractionStep[];
  /** 每次 LLM 调用 */
  llmCalls: LlmCall[];
  llmSummary: LlmSummary;
  /** 最近 200 行原始输出 */
  output: string[];
  error: string | null;
}

export interface ExtractionJobView extends Omit<ExtractionJob, 'output'> {
  /** 原始输出尾部，展开时看 */
  output: string;
}

interface JobState extends ExtractionJob {
  seq: number;
  /** 输出行缓冲，凑成整行再入 steps */
  lineBuffer: string;
}

const MAX_JOBS = 12;
const MAX_STEPS = 60;
const MAX_OUTPUT = 200;
const MAX_LLM_CALLS = 40;
const METER_PREFIX = '[LLM-METER]';

const store = globalThis as typeof globalThis & {
  __cortexiaExtractionJobs?: Map<string, JobState>;
};
const jobs: Map<string, JobState> = (store.__cortexiaExtractionJobs ??= new Map());

/** 把 Python 的一条输出行映射到步骤条上的位置 */
function classify(raw: string): { phase: number; label: string } | null {
  const line = raw.trim();
  if (!line) return null;
  if (line.startsWith('=')) return null;
  if (/会话提取开始/.test(line)) return { phase: 1, label: '开始提取' };
  if (/导入完成，开始三层提取/.test(line)) return { phase: 1, label: '导入完成，开始提取' };
  if (/\[OK\] .* -> .*\.log/.test(line)) return { phase: 1, label: `已导入 ${line.replace(/.*->\s*/, '')}` };
  if (/\[Layer 3\] 正在分析会话/.test(line)) return { phase: 1, label: '正在分析会话，识别项目' };
  if (/\[Layer 3\] 识别到/.test(line)) return { phase: 1, label: line.replace(/^\s*/, '') };
  if (/\[Layer 3\] 会话记录已保存/.test(line)) return { phase: 2, label: '会话记录已保存' };
  if (/\[Layer 2\] 正在生成链尾描述/.test(line)) return { phase: 2, label: '正在生成尾链摘要' };
  if (/\[Layer 2\] 尾链摘要已保存/.test(line)) return { phase: 2, label: '尾链摘要已保存' };
  if (/\[Layer 1\] 正在提取/.test(line)) return { phase: 3, label: '正在提取链首关键词' };
  if (/\[Layer 1\] 云团节点已保存/.test(line)) return { phase: 3, label: '云团节点已保存' };
  if (/\[ChainGraph\] 已注入链尾/.test(line)) return { phase: 4, label: line.replace(/^\s*/, '') };
  if (/\[ChainGraph\] 脉线/.test(line)) return { phase: 4, label: line.replace(/^\s*/, '') };
  if (/处理项目 \[\d+\/\d+\]/.test(line)) return { phase: 2, label: line.replace(/^\s*/, '') };
  if (/三层提取完成/.test(line)) return { phase: 4, label: line.replace(/^\s*/, '') };
  if (/提取完成 \|/.test(line)) return { phase: 4, label: line.replace(/^\s*/, '') };
  if (/未识别到任何项目/.test(line)) return { phase: 1, label: '未识别到任何项目' };
  // ---- 知识文件摄入（ingest）----
  if (/\[\d+\/\d+\] 处理: /.test(line)) return { phase: 1, label: line.replace(/^\s*/, '') };
  if (/读取文件…/.test(line)) return { phase: 1, label: '读取文件' };
  if (/文本 \d+ 字符/.test(line)) return { phase: 1, label: line.replace(/^\s*/, '') };
  if (/已有 frontmatter/.test(line)) return { phase: 3, label: '已有 frontmatter，直接归入知识库' };
  if (/大文件 \(\d+ 字符/.test(line)) return { phase: 2, label: line.replace(/^\s*/, '') };
  if (/正在提取/.test(line)) return { phase: 2, label: line.replace(/^\s*/, '') };
  if (/\s(经验|想法|知识点|创新点|画像|系统设定|模板): /.test(line)) return { phase: 3, label: line.replace(/^\s*/, '') };
  if (/\[ChainGraph\] 已挂入/.test(line)) return { phase: 4, label: line.replace(/^\s*/, '') };
  if (/更新摘要缓存|摘要缓存已更新/.test(line)) return { phase: 3, label: line.replace(/^\s*/, '') };
  if (/处理完成/.test(line)) return { phase: 4, label: '处理完成' };
  if (/跳过: /.test(line)) return { phase: 1, label: line.replace(/^\s*/, '') };
  if (/API 错误|ERROR/.test(line)) return { phase: 0, label: `LLM 调用异常，正在切换后端重试：${line.replace(/^\s*/, '')}` };
  if (/\[WARN\]|失败|错误|Traceback|Error/.test(line)) return { phase: 1, label: line.replace(/^\s*/, '') };
  return null;
}

/** 解析 Python 侧打出的 [LLM-METER] 计量行 */
function parseMeter(line: string): Omit<LlmCall, 'seq' | 'at'> | null {
  const idx = line.indexOf(METER_PREFIX);
  if (idx < 0) return null;
  try {
    const raw = JSON.parse(line.slice(idx + METER_PREFIX.length).trim()) as Record<string, unknown>;
    const num = (v: unknown) => (typeof v === 'number' && Number.isFinite(v) ? v : 0);
    const str = (v: unknown) => (typeof v === 'string' ? v : '');
    return {
      backend: str(raw.backend) || '?',
      model: str(raw.model),
      tier: str(raw.tier),
      stage: str(raw.stage),
      ok: raw.ok !== false,
      promptTokens: num(raw.prompt_tokens),
      completionTokens: num(raw.completion_tokens),
      totalTokens: num(raw.total_tokens),
      ms: num(raw.ms),
      // 服务端没给 usage 时 Python 用字符数估算，标记出来
      estimated: raw.estimated === true,
      error: str(raw.error) || null,
    };
  } catch {
    return null;
  }
}

function summarize(calls: LlmCall[]): LlmSummary {
  const byBackend = new Map<string, LlmSummary['backends'][number]>();
  const summary: LlmSummary = {
    calls: calls.length,
    failed: 0,
    promptTokens: 0,
    completionTokens: 0,
    totalTokens: 0,
    ms: 0,
    backends: [],
  };
  for (const call of calls) {
    summary.promptTokens += call.promptTokens;
    summary.completionTokens += call.completionTokens;
    summary.totalTokens += call.totalTokens;
    summary.ms += call.ms;
    if (!call.ok) summary.failed += 1;
    const key = `${call.backend}|${call.model}`;
    const entry =
      byBackend.get(key) ??
      { backend: call.backend, model: call.model, calls: 0, failed: 0, totalTokens: 0, ms: 0 };
    entry.calls += 1;
    entry.totalTokens += call.totalTokens;
    entry.ms += call.ms;
    if (!call.ok) entry.failed += 1;
    byBackend.set(key, entry);
  }
  summary.backends = [...byBackend.values()].sort((a, b) => b.totalTokens - a.totalTokens);
  return summary;
}

function pushLine(job: JobState, line: string) {
  job.output.push(line);
  if (job.output.length > MAX_OUTPUT) job.output.splice(0, job.output.length - MAX_OUTPUT);
  const meter = parseMeter(line);
  if (meter) {
    job.seq += 1;
    job.llmCalls.push({ ...meter, seq: job.seq, at: Date.now() });
    if (job.llmCalls.length > MAX_LLM_CALLS) {
      job.llmCalls.splice(0, job.llmCalls.length - MAX_LLM_CALLS);
    }
    job.llmSummary = summarize(job.llmCalls);
    return;
  }
  const step = classify(line);
  if (!step) return;
  job.seq += 1;
  // phase 0 是提示行（比如 LLM 后端切换），不改变步骤条进度
  const phase = step.phase === 0 ? job.steps[job.steps.length - 1]?.phase ?? 1 : step.phase;
  job.steps.push({ seq: job.seq, phase, label: step.label, raw: line, at: Date.now() });
  if (job.steps.length > MAX_STEPS) job.steps.splice(0, job.steps.length - MAX_STEPS);
}

function consume(job: JobState, chunk: string) {
  job.lineBuffer += chunk.replace(/\r\n/g, '\n');
  const parts = job.lineBuffer.split('\n');
  job.lineBuffer = parts.pop() ?? '';
  for (const line of parts) pushLine(job, line);
}

function finish(job: JobState, status: ExtractionStatus, error: string | null) {
  if (job.lineBuffer.trim()) pushLine(job, job.lineBuffer);
  job.lineBuffer = '';
  job.status = status;
  job.error = error;
  job.finishedAt = Date.now();
}

function toView(job: JobState): ExtractionJobView {
  return {
    id: job.id,
    kind: job.kind,
    label: job.label,
    path: job.path,
    sessionId: job.sessionId,
    status: job.status,
    startedAt: job.startedAt,
    finishedAt: job.finishedAt,
    steps: job.steps,
    llmCalls: job.llmCalls,
    llmSummary: job.llmSummary,
    error: job.error,
    output: job.output.slice(-60).join('\n'),
  };
}

/** 运行中的任务排前面，其余按开始时间倒序 */
function sortedJobs(): JobState[] {
  return [...jobs.values()].sort((a, b) => {
    if (a.status !== b.status) {
      if (a.status === 'running') return -1;
      if (b.status === 'running') return 1;
    }
    return b.startedAt - a.startedAt;
  });
}

export function listExtractionJobs(): ExtractionJobView[] {
  return sortedJobs().map(toView);
}

export function getExtractionJob(id: string): ExtractionJobView | null {
  const job = jobs.get(id);
  return job ? toView(job) : null;
}

/** 同一份文件正在提取就不重复起任务 */
export function findRunningJob(kind: ExtractionKind, relPath: string): ExtractionJobView | null {
  for (const job of jobs.values()) {
    if (job.status === 'running' && job.kind === kind && job.path === relPath) return toView(job);
  }
  return null;
}

export function dismissExtractionJob(id: string): boolean {
  const job = jobs.get(id);
  if (!job) return false;
  if (job.status === 'running') throw new Error('任务还在运行，不能清除');
  jobs.delete(id);
  return true;
}

function prune() {
  const finished = sortedJobs().filter((j) => j.status !== 'running');
  while (jobs.size > MAX_JOBS && finished.length > 0) {
    const oldest = finished.pop()!;
    jobs.delete(oldest.id);
  }
}

export interface StartExtractionInput {
  kind: ExtractionKind;
  /** 展示名 */
  label: string;
  /** 相对 Cortexia 根目录的源文件路径 */
  path: string;
  sessionId: string;
  /** 知识文件摄入：指定后端名（llm_backends 里的 name） */
  backend?: string;
}

/** 起一个后台提取任务，立刻返回任务快照 */
export function startExtraction(input: StartExtractionInput): ExtractionJobView {
  const running = findRunningJob(input.kind, input.path);
  if (running) return running;
  // 第三方记录导入前先清掉上次失败留下的同名待处理日志，免得被重复提取
  if (input.kind === 'conversation') {
    const stale = path.join(CORTEXIA_ROOT, 'project', '_pending', `${input.sessionId}.log`);
    try {
      if (fs.existsSync(stale)) fs.unlinkSync(stale);
    } catch {
      // 删不掉就交给 Python 覆盖
    }
  }

  const id = `ex_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 8)}`;
  const job: JobState = {
    id,
    kind: input.kind,
    label: input.label,
    path: input.path,
    sessionId: input.sessionId,
    status: 'running',
    startedAt: Date.now(),
    finishedAt: null,
    steps: [],
    llmCalls: [],
    llmSummary: summarize([]),
    output: [],
    error: null,
    seq: 0,
    lineBuffer: '',
  };
  jobs.set(id, job);
  prune();

  const abs = path.resolve(CORTEXIA_ROOT, input.path);
  let args: string[];
  if (input.kind === 'conversation') {
    args = ['cortexia-ai.py', 'session-import', abs, '--tier', 'capable', '-s', input.sessionId, '--extract'];
  } else if (input.kind === 'knowledge') {
    // 知识文件：走 ingest 管线（LLM 提取 → 写知识/ → 自动挂链图 → 更新摘要缓存）
    args = ['cortexia-ai.py', 'ingest', '-f', input.path, '--tier', 'capable'];
    if (input.backend) args.push('--backend', input.backend);
  } else {
    args = ['cortexia-ai.py', 'session-extract', '-f', abs, '-s', input.sessionId, '--tier', 'fast'];
  }

  const python = process.env.CORTEXIA_PYTHON || 'python';
  let child: ReturnType<typeof spawn>;
  try {
    child = spawn(python, args, {
      cwd: CORTEXIA_ROOT,
      windowsHide: true,
      stdio: ['ignore', 'pipe', 'pipe'],
      env: { ...process.env, PYTHONIOENCODING: 'utf-8', PYTHONUTF8: '1' },
    });
  } catch (error) {
    finish(job, 'error', error instanceof Error ? error.message : String(error));
    return toView(job);
  }

  let stderr = '';
  child.stdout?.setEncoding('utf-8');
  child.stderr?.setEncoding('utf-8');
  child.stdout?.on('data', (chunk: string) => consume(job, chunk));
  child.stderr?.on('data', (chunk: string) => {
    stderr += chunk;
    consume(job, chunk);
  });
  child.on('error', (error) => finish(job, 'error', error.message));
  child.on('close', (code) => {
    if (job.status !== 'running') return;
    if (code === 0) {
      finish(job, 'done', null);
      onJobFinished(toView(job));
    } else {
      const tail = stderr.trim().split(/\r?\n/).slice(-3).join(' ');
      finish(job, 'error', tail || `提取进程退出码 ${code ?? '未知'}`);
    }
  });

  return toView(job);
}

// ---------------------------------------------------------------------------
// 已提取的聊天记录：不再列在「Cortexia 聊天记录」里
// ---------------------------------------------------------------------------

const ARCHIVED_MARK = '# 已提取:';

function isArchivedLog(abs: string): boolean {
  try {
    const head = fs.readFileSync(abs, 'utf-8').split(/\r?\n/, 12);
    return head.some((line) => line.trim().startsWith(ARCHIVED_MARK));
  } catch {
    return false;
  }
}

/** 在日志头部写上「已提取」标记（幂等） */
export function markLogArchived(relPath: string): void {
  const abs = path.resolve(CORTEXIA_ROOT, relPath);
  if (!fs.existsSync(abs)) return;
  const lines = fs.readFileSync(abs, 'utf-8').split(/\r?\n/);
  if (lines.slice(0, 12).some((line) => line.trim().startsWith(ARCHIVED_MARK))) return;
  const stamp = new Date().toISOString().slice(0, 19).replace('T', ' ');
  lines.splice(0, 0, `${ARCHIVED_MARK} ${stamp}`);
  fs.writeFileSync(abs, lines.join('\n'), 'utf-8');
}

/** 任务完成后：聊天记录打标记，第三方记录不再需要额外处理 */
export function onJobFinished(job: ExtractionJobView): void {
  if (job.status !== 'done' || job.kind !== 'chatLog') return;
  try {
    markLogArchived(job.path);
  } catch {
    // 标记失败不影响提取结果
  }
}

export { isArchivedLog };
