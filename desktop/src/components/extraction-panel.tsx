'use client';

import { useEffect, useRef, useState } from 'react';
import {
  AlertTriangle,
  CheckCircle2,
  ChevronDown,
  Cpu,
  Loader2,
  MessagesSquare,
  FolderInput,
  FileText,
  X,
} from 'lucide-react';

export type ExtractionKind = 'chatLog' | 'conversation' | 'knowledge';
export type ExtractionStatus = 'running' | 'done' | 'error';

export interface ExtractionStep {
  seq: number;
  phase: number;
  label: string;
  raw: string;
  at: number;
}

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
  estimated: boolean;
  error: string | null;
  at: number;
}

export interface LlmSummary {
  calls: number;
  failed: number;
  promptTokens: number;
  completionTokens: number;
  totalTokens: number;
  ms: number;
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
  label: string;
  path: string;
  sessionId: string;
  status: ExtractionStatus;
  startedAt: number;
  finishedAt: number | null;
  steps: ExtractionStep[];
  llmCalls: LlmCall[];
  llmSummary: LlmSummary;
  output: string;
  error: string | null;
}

const SESSION_PHASES = [
  { n: 1, name: '识别项目' },
  { n: 2, name: '清洁会话 + 尾链' },
  { n: 3, name: '云团节点' },
  { n: 4, name: '链图注入' },
];

const KNOWLEDGE_PHASES = [
  { n: 1, name: '读取文件' },
  { n: 2, name: 'LLM 提取笔记' },
  { n: 3, name: '写入知识库' },
  { n: 4, name: '链图注入' },
];

function phasesFor(kind: ExtractionKind) {
  return kind === 'knowledge' ? KNOWLEDGE_PHASES : SESSION_PHASES;
}

function fmtClock(ms: number): string {
  return new Date(ms).toLocaleTimeString('zh-CN', { hour12: false });
}

function fmtTokens(n: number): string {
  if (n < 1000) return String(n);
  if (n < 1_000_000) return `${(n / 1000).toFixed(n < 10_000 ? 1 : 0)}k`;
  return `${(n / 1_000_000).toFixed(2)}M`;
}

function fmtMs(ms: number): string {
  if (ms < 1000) return `${ms} ms`;
  if (ms < 60_000) return `${(ms / 1000).toFixed(1)} s`;
  return `${Math.floor(ms / 60_000)} 分 ${Math.round((ms % 60_000) / 1000)} 秒`;
}

/** 后端名里常带 " · 模型"，拆开展示 */
function splitBackend(name: string): { backend: string; model: string } {
  const [backend, model] = name.split(' · ');
  return { backend, model: model ?? '' };
}

/** LLM 用量：调了哪些后端、各发了多少 token */
const EMPTY_SUMMARY: LlmSummary = {
  calls: 0,
  failed: 0,
  promptTokens: 0,
  completionTokens: 0,
  totalTokens: 0,
  ms: 0,
  backends: [],
};

function LlmUsage({ job }: { job: ExtractionJob }) {
  const [showCalls, setShowCalls] = useState(false);
  // 旧任务（加计量之前起的）没有这两个字段，兜底
  const s = job.llmSummary ?? EMPTY_SUMMARY;
  const calls = job.llmCalls ?? [];
  if (s.calls === 0) {
    return (
      <div className="mt-2 flex items-center gap-1.5 text-[11px] text-muted-foreground/70">
        <Cpu className="h-3 w-3" />
        {job.status === 'running' ? '等待第一次 LLM 调用…' : '没有 LLM 调用记录'}
      </div>
    );
  }
  const estimated = calls.some((c) => c.estimated);
  return (
    <div className="mt-2 rounded-lg bg-muted/60 p-2.5">
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px]">
        <span className="flex items-center gap-1 font-medium text-foreground">
          <Cpu className="h-3 w-3 text-primary" />
          LLM 调用 {s.calls} 次
          {s.failed > 0 && <span className="text-[#ff4757]">（失败 {s.failed}）</span>}
        </span>
        <span className="text-muted-foreground">
          输入 <span className="text-foreground">{fmtTokens(s.promptTokens)}</span>
        </span>
        <span className="text-muted-foreground">
          输出 <span className="text-foreground">{fmtTokens(s.completionTokens)}</span>
        </span>
        <span className="text-muted-foreground">
          合计 <span className="font-medium text-[#00d4ff]">{fmtTokens(s.totalTokens)}</span> tokens
        </span>
        <span className="text-muted-foreground">
          耗时 <span className="text-foreground">{fmtMs(s.ms)}</span>
        </span>
        {estimated && (
          <span className="text-muted-foreground/70" title="后端没返回 usage，按字符数估算">
            ≈ 估算
          </span>
        )}
      </div>
      <div className="mt-1.5 flex flex-wrap gap-1.5">
        {s.backends.map((b) => {
          const split = splitBackend(b.backend);
          const model = b.model || split.model;
          return (
            <span
              key={`${b.backend}|${b.model}`}
              className={`flex items-center gap-1 rounded px-1.5 py-0.5 text-[11px] ${
                b.failed === b.calls
                  ? 'bg-[#ff4757]/10 text-[#ff4757]'
                  : 'bg-primary/10 text-primary'
              }`}
              title={`${b.calls} 次调用，${b.failed} 次失败，共 ${b.totalTokens} tokens，${fmtMs(b.ms)}`}
            >
              {split.backend}
              {model && <span className="text-muted-foreground/80">{model}</span>}
              <span className="text-muted-foreground">
                {fmtTokens(b.totalTokens)} tok · {b.calls} 次
              </span>
            </span>
          );
        })}
      </div>
      <button
        onClick={() => setShowCalls((v) => !v)}
        className="mt-1.5 flex items-center gap-1 text-[11px] text-muted-foreground hover:text-foreground"
      >
        <ChevronDown className={`h-3 w-3 transition-transform ${showCalls ? '' : '-rotate-90'}`} />
        {showCalls ? '收起每次调用' : `每次调用明细（${calls.length}）`}
      </button>
      {showCalls && (
        <div className="mt-1 space-y-0.5">
          {calls.map((c) => (
            <div key={c.seq} className="flex flex-wrap items-center gap-x-2 text-[11px]">
              <span className="font-mono text-[10px] text-muted-foreground/60">{fmtClock(c.at)}</span>
              <span className={c.ok ? 'text-foreground' : 'text-[#ff4757]'}>
                {c.backend}
                {c.model && <span className="text-muted-foreground"> · {c.model}</span>}
              </span>
              {c.stage && <span className="text-muted-foreground/80">{c.stage}</span>}
              <span className="text-muted-foreground">
                {fmtTokens(c.promptTokens)}→{fmtTokens(c.completionTokens)} tok · {fmtMs(c.ms)}
                {c.estimated ? ' ≈' : ''}
              </span>
              {!c.ok && c.error && (
                <span className="min-w-0 break-words text-[#ff4757]/80">{c.error}</span>
              )}
            </div>
          ))}
        </div>
      )}
    </div>
  );
}

function fmtElapsed(start: number, end: number | null): string {
  const sec = Math.max(0, Math.round(((end ?? Date.now()) - start) / 1000));
  if (sec < 60) return `${sec} 秒`;
  return `${Math.floor(sec / 60)} 分 ${sec % 60} 秒`;
}

/** 步骤条：按最新一条步骤的 phase 决定当前进度 */
function PhaseBar({ job }: { job: ExtractionJob }) {
  const last = job.steps[job.steps.length - 1];
  const current = job.status === 'done' ? 5 : last?.phase ?? 1;
  const phases = phasesFor(job.kind);
  return (
    <div className="flex flex-wrap items-center gap-1.5">
      {phases.map((p, i) => {
        const state =
          job.status === 'done' || current > p.n
            ? 'done'
            : current === p.n
              ? job.status === 'error'
                ? 'error'
                : 'active'
              : 'todo';
        return (
          <div key={p.n} className="flex items-center gap-1.5">
            <span
              className={`flex items-center gap-1 rounded-full px-2 py-0.5 text-[11px] ${
                state === 'done'
                  ? 'bg-[#00ff88]/15 text-[#00ff88]'
                  : state === 'active'
                    ? 'bg-primary/20 text-primary'
                    : state === 'error'
                      ? 'bg-[#ff4757]/15 text-[#ff4757]'
                      : 'bg-muted text-muted-foreground'
              }`}
            >
              {state === 'done' ? (
                <CheckCircle2 className="h-3 w-3" />
              ) : state === 'active' ? (
                <Loader2 className="h-3 w-3 animate-spin" />
              ) : state === 'error' ? (
                <AlertTriangle className="h-3 w-3" />
              ) : (
                <span className="h-3 w-3 text-center leading-3">{p.n}</span>
              )}
              {p.name}
            </span>
            {i < phases.length - 1 && (
              <span
                className={`h-px w-3 ${
                  job.status === 'done' || current > p.n ? 'bg-[#00ff88]/50' : 'bg-white/10'
                }`}
              />
            )}
          </div>
        );
      })}
    </div>
  );
}

function JobCard({
  job,
  onDismiss,
}: {
  job: ExtractionJob;
  onDismiss: (id: string) => void;
}) {
  const [expanded, setExpanded] = useState(false);
  const [, setTick] = useState(0);
  const logRef = useRef<HTMLPreElement>(null);

  // 运行中每秒刷新一次耗时
  useEffect(() => {
    if (job.status !== 'running') return;
    const timer = setInterval(() => setTick((t) => t + 1), 1000);
    return () => clearInterval(timer);
  }, [job.status]);

  useEffect(() => {
    if (expanded && logRef.current) logRef.current.scrollTop = logRef.current.scrollHeight;
  }, [expanded, job.output]);

  const last = job.steps[job.steps.length - 1];
  const recent = job.steps.slice(-4);
  const Icon =
    job.kind === 'conversation' ? FolderInput : job.kind === 'knowledge' ? FileText : MessagesSquare;

  return (
    <div
      className={`neural-card p-4 ${
        job.status === 'error' ? 'border-[#ff4757]/50' : job.status === 'running' ? 'border-primary/40' : ''
      }`}
    >
      <div className="flex items-start gap-3">
        <Icon
          className={`mt-0.5 h-4 w-4 shrink-0 ${
            job.kind === 'conversation'
              ? 'text-[#00d4ff]'
              : job.kind === 'knowledge'
                ? 'text-[#00ff88]'
                : 'text-[#ffb347]'
          }`}
        />
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-2">
            <span className="truncate text-sm font-medium text-foreground">{job.label}</span>
            <span className="rounded bg-muted px-2 py-0.5 text-[11px] text-muted-foreground">
              {job.kind === 'conversation'
                ? '第三方记录'
                : job.kind === 'knowledge'
                  ? '知识文件'
                  : 'Cortexia 聊天'}
            </span>
            {job.status === 'running' && (
              <span className="flex items-center gap-1 text-[11px] text-primary">
                <Loader2 className="h-3 w-3 animate-spin" />
                提取中 · {fmtElapsed(job.startedAt, null)}
              </span>
            )}
            {job.status === 'done' && (
              <span className="flex items-center gap-1 text-[11px] text-[#00ff88]">
                <CheckCircle2 className="h-3 w-3" />
                完成 · 用时 {fmtElapsed(job.startedAt, job.finishedAt)}
              </span>
            )}
            {job.status === 'error' && (
              <span className="flex items-center gap-1 text-[11px] text-[#ff4757]">
                <AlertTriangle className="h-3 w-3" />
                失败 · {fmtClock(job.finishedAt ?? job.startedAt)}
              </span>
            )}
            <span className="text-[11px] text-muted-foreground/70">
              开始于 {fmtClock(job.startedAt)}
            </span>
          </div>

          <div className="mt-2">
            <PhaseBar job={job} />
          </div>

          <LlmUsage job={job} />

          {recent.length > 0 && (
            <div className="mt-2 space-y-0.5">
              {recent.map((step) => (
                <div key={step.seq} className="flex items-start gap-2 text-xs">
                  <span className="shrink-0 font-mono text-[10px] text-muted-foreground/60">
                    {fmtClock(step.at)}
                  </span>
                  <span
                    className={`min-w-0 break-words ${
                      step.seq === last?.seq && job.status === 'running'
                        ? 'text-foreground'
                        : 'text-muted-foreground'
                    }`}
                  >
                    {step.label}
                  </span>
                </div>
              ))}
            </div>
          )}

          {job.status === 'error' && job.error && (
            <p className="mt-2 break-words rounded bg-[#ff4757]/10 p-2 text-xs text-[#ff4757]">
              {job.error}
            </p>
          )}

          <div className="mt-2 flex items-center gap-3">
            <button
              onClick={() => setExpanded((v) => !v)}
              className="flex items-center gap-1 text-[11px] text-muted-foreground hover:text-foreground"
            >
              <ChevronDown
                className={`h-3 w-3 transition-transform ${expanded ? '' : '-rotate-90'}`}
              />
              {expanded ? '收起原始输出' : '展开原始输出'}
            </button>
            {job.status !== 'running' && (
              <button
                onClick={() => onDismiss(job.id)}
                className="text-[11px] text-muted-foreground hover:text-foreground"
              >
                清除这条记录
              </button>
            )}
          </div>

          {expanded && (
            <pre
              ref={logRef}
              className="mt-2 max-h-60 overflow-auto whitespace-pre-wrap rounded-lg bg-black/30 p-3 font-mono text-[11px] leading-relaxed text-muted-foreground"
            >
              {job.output || '(暂无输出)'}
            </pre>
          )}
        </div>
        {job.status !== 'running' && (
          <button
            onClick={() => onDismiss(job.id)}
            aria-label="清除"
            className="shrink-0 rounded p-1 text-muted-foreground/60 hover:text-foreground"
          >
            <X className="h-3.5 w-3.5" />
          </button>
        )}
      </div>
    </div>
  );
}

/** 单条任务卡片（知识页等只需要卡片的地方用） */
export function JobPanel({ job, onDismiss }: { job: ExtractionJob; onDismiss: (id: string) => void }) {
  return <JobCard job={job} onDismiss={onDismiss} />;
}

/**
 * 提取进度面板。任务状态存在 Node 侧，切页回来会重新拉取并继续显示。
 */
export function ExtractionPanel({
  jobs,
  onDismiss,
  title = '提取进度',
}: {
  jobs: ExtractionJob[];
  onDismiss: (id: string) => void;
  title?: string;
}) {
  if (jobs.length === 0) return null;
  const running = jobs.filter((j) => j.status === 'running').length;
  return (
    <section className="mb-6">
      <div className="mb-3 flex items-center gap-2">
        {running > 0 ? (
          <Loader2 className="h-4 w-4 animate-spin text-primary" />
        ) : (
          <CheckCircle2 className="h-4 w-4 text-[#00ff88]" />
        )}
        <h2 className="text-lg font-semibold text-foreground">{title}</h2>
        <span className="text-xs text-muted-foreground">
          {running > 0 ? `${running} 个进行中` : '全部结束'}
          {jobs.length > running ? ` · 共 ${jobs.length} 条记录` : ''}
        </span>
      </div>
      <div className="space-y-3">
        {jobs.map((job) => (
          <JobCard key={job.id} job={job} onDismiss={onDismiss} />
        ))}
      </div>
    </section>
  );
}
