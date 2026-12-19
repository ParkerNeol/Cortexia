'use client';

import {
  Brain,
  RefreshCw,
  Search,
  Pencil,
  Trash2,
  Check,
  X,
  ChevronDown,
  ChevronRight,
  Clock,
  AlertTriangle,
  Pin,
  Layers,
  Calendar,
  Lightbulb,
} from 'lucide-react';
import { useMemo, useState } from 'react';
import { useApi } from '@/hooks/use-api';
import type { EssayView, FactTopic, FactView, MemoryData } from '@/lib/cortexia';

const LIFECYCLE_LABEL: Record<string, string> = {
  long: '长期',
  task: '任务',
  turn: '临时',
};

const LIFECYCLE_COLOR: Record<string, string> = {
  long: 'text-[#00ff88] border-[#00ff88]/40',
  task: 'text-[#ffb347] border-[#ffb347]/40',
  turn: 'text-muted-foreground border-border',
};

function fmtDate(iso: string): string {
  return iso || '未知';
}

function FactRow({
  fact,
  topic,
  onChanged,
}: {
  fact: FactView;
  topic: FactTopic;
  onChanged: () => void;
}) {
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState(fact.text);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);

  const patch = async (body: Record<string, unknown>) => {
    setBusy(true);
    setErr(null);
    try {
      const res = await fetch('/api/memory', {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });
      const json = (await res.json()) as { error?: string };
      if (!res.ok) throw new Error(json.error ?? `请求失败 (${res.status})`);
      onChanged();
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  const save = async () => {
    if (!draft.trim() || draft.trim() === fact.text) {
      setEditing(false);
      return;
    }
    await patch({ action: 'edit', relPath: topic.relPath, factId: fact.id, text: draft });
    setEditing(false);
  };

  return (
    <div className="group rounded-lg border border-border/60 bg-background/40 px-3 py-2.5 hover:border-primary/40 transition-colors">
      {editing ? (
        <div className="space-y-2">
          <textarea
            value={draft}
            onChange={(e) => setDraft(e.target.value)}
            rows={2}
            className="w-full resize-none rounded-md border border-border bg-background px-2 py-1.5 text-sm text-foreground focus:border-primary focus:outline-none"
          />
          <div className="flex items-center gap-2">
            <button
              onClick={() => void save()}
              disabled={busy}
              className="flex items-center gap-1 rounded-md bg-primary px-2.5 py-1 text-xs font-medium text-primary-foreground disabled:opacity-50"
            >
              <Check className="w-3 h-3" /> 保存
            </button>
            <button
              onClick={() => {
                setDraft(fact.text);
                setEditing(false);
              }}
              className="flex items-center gap-1 rounded-md border border-border px-2.5 py-1 text-xs text-muted-foreground hover:text-foreground"
            >
              <X className="w-3 h-3" /> 取消
            </button>
          </div>
        </div>
      ) : (
        <div className="flex items-start gap-2">
          <span className="mt-1.5 h-1.5 w-1.5 shrink-0 rounded-full bg-primary" />
          <div className="min-w-0 flex-1">
            <p className="text-sm leading-relaxed text-foreground">{fact.text}</p>
            <div className="mt-1 flex flex-wrap items-center gap-2 text-[11px] text-muted-foreground">
              <span>{fmtDate(fact.date)}</span>
              <span>·</span>
              <span className={fact.confidence === 'inferred' ? 'text-[#ffb347]' : ''}>
                {fact.confidence === 'stated' ? '用户原话' : '推断'}
              </span>
              <span
                className={`rounded border px-1.5 py-0.5 ${LIFECYCLE_COLOR[fact.lifecycle] ?? ''}`}
              >
                {LIFECYCLE_LABEL[fact.lifecycle] ?? fact.lifecycle}
              </span>
              {fact.expires && <span>到期 {fact.expires}</span>}
              <span className="font-mono opacity-50">{fact.id}</span>
            </div>
            {err && <p className="mt-1 text-[11px] text-[#ff4757]">{err}</p>}
          </div>
          <div className="flex shrink-0 items-center gap-1 opacity-0 transition-opacity group-hover:opacity-100">
            <button
              onClick={() => setEditing(true)}
              title="编辑"
              className="rounded p-1 text-muted-foreground hover:bg-primary/10 hover:text-primary"
            >
              <Pencil className="w-3.5 h-3.5" />
            </button>
            <button
              onClick={() => {
                if (!window.confirm('删除这条记忆？会移到历史，不会物理抹掉。')) return;
                void patch({ action: 'delete', relPath: topic.relPath, factId: fact.id });
              }}
              disabled={busy}
              title="删除"
              className="rounded p-1 text-muted-foreground hover:bg-[#ff4757]/10 hover:text-[#ff4757] disabled:opacity-50"
            >
              <Trash2 className="w-3.5 h-3.5" />
            </button>
          </div>
        </div>
      )}
    </div>
  );
}

function TopicCard({
  topic,
  onChanged,
}: {
  topic: FactTopic;
  onChanged: () => void;
}) {
  const [openHistory, setOpenHistory] = useState(false);
  return (
    <div className="neural-card no-hover p-4">
      <div className="mb-3 flex items-center justify-between">
        <h3 className="text-sm font-semibold text-foreground">{topic.topic}</h3>
        <span className="text-xs text-muted-foreground">{topic.facts.length} 条</span>
      </div>
      <div className="space-y-2">
        {topic.facts.map((f) => (
          <FactRow key={f.id} fact={f} topic={topic} onChanged={onChanged} />
        ))}
      </div>
      {topic.history.length > 0 && (
        <div className="mt-3 border-t border-border/50 pt-2">
          <button
            onClick={() => setOpenHistory((v) => !v)}
            className="flex items-center gap-1 text-xs text-muted-foreground hover:text-foreground"
          >
            {openHistory ? <ChevronDown className="w-3 h-3" /> : <ChevronRight className="w-3 h-3" />}
            已取代 {topic.history.length} 条
          </button>
          {openHistory && (
            <div className="mt-2 space-y-1.5">
              {topic.history.map((f) => (
                <div key={f.id} className="rounded border border-border/40 px-2 py-1.5 text-xs text-muted-foreground">
                  <span className="line-through opacity-70">{f.text}</span>
                  <span className="ml-2 opacity-50">
                    {f.date} · {f.id}
                  </span>
                </div>
              ))}
            </div>
          )}
        </div>
      )}
    </div>
  );
}

function EssayCard({ essay }: { essay: EssayView }) {
  const [open, setOpen] = useState(false);
  return (
    <div className="neural-card no-hover p-4">
      <div className="flex items-start justify-between gap-3">
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-2">
            <span className="rounded bg-[#f472b6]/15 px-1.5 py-0.5 text-[11px] text-[#f472b6]">
              随笔
            </span>
            <span
              className={`rounded border px-1.5 py-0.5 text-[11px] ${
                essay.status === '待验证'
                  ? 'border-[#ffb347]/40 text-[#ffb347]'
                  : 'border-border text-muted-foreground'
              }`}
            >
              {essay.status}
            </span>
            <span className="text-[11px] text-muted-foreground">
              {essay.lastReviewed || '未记录'} · {essay.idleDays} 天没动
            </span>
          </div>
          <h3 className="mt-1.5 text-sm font-semibold text-foreground">{essay.title}</h3>
          {essay.trigger && (
            <p className="mt-1 line-clamp-2 text-[11px] text-muted-foreground">
              钩子：{essay.trigger}
            </p>
          )}
        </div>
        <button
          onClick={() => setOpen((value) => !value)}
          className="flex shrink-0 items-center gap-1 rounded-md border border-border px-2 py-1 text-[11px] text-muted-foreground hover:text-foreground"
        >
          {open ? (
            <ChevronDown className="h-3 w-3" />
          ) : (
            <ChevronRight className="h-3 w-3" />
          )}
          {open ? '收起' : '展开'}
        </button>
      </div>
      {open && (
        <div className="mt-3 max-h-[420px] overflow-auto rounded-lg border border-border/50 bg-background/40 p-3">
          <pre className="whitespace-pre-wrap font-sans text-sm leading-relaxed text-foreground">
            {essay.body}
          </pre>
        </div>
      )}
      <p className="mt-2 truncate font-mono text-[11px] text-muted-foreground/60">
        {essay.relPath}
      </p>
    </div>
  );
}

function EmptyState({ hasTopics }: { hasTopics: boolean }) {
  return (
    <div className="neural-card no-hover p-12 text-center">
      <Brain className="mx-auto mb-3 h-10 w-10 text-muted-foreground/50" />
      <p className="text-sm text-muted-foreground">
        {hasTopics ? '没有匹配的事实。' : '还没有记忆。跑一次会话提取，事实会出现在这里。'}
      </p>
    </div>
  );
}

export default function MemoryPage() {
  const { data, error, loading, reload } = useApi<MemoryData>('/api/memory');
  const [query, setQuery] = useState('');
  const [activeTopic, setActiveTopic] = useState<string>('全部');
  const [view, setView] = useState<'list' | 'timeline'>('list');

  const topics = data?.topics ?? [];
  const topicNames = useMemo(() => ['全部', ...topics.map((t) => t.topic)], [topics]);

  const essays = useMemo(() => {
    const q = query.trim().toLowerCase();
    const all = data?.essays ?? [];
    if (!q) return all;
    return all.filter((essay) =>
      [essay.title, essay.trigger, essay.body, ...essay.tags, ...essay.domain]
        .join(' ')
        .toLowerCase()
        .includes(q)
    );
  }, [data, query]);

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    return topics
      .filter((t) => activeTopic === '全部' || t.topic === activeTopic)
      .map((t) => ({
        ...t,
        facts: q ? t.facts.filter((f) => f.text.toLowerCase().includes(q)) : t.facts,
      }))
      .filter((t) => t.facts.length > 0);
  }, [topics, activeTopic, query]);

  // 时间轴：把所有事实按日期聚合，日期倒序
  const byDate = useMemo(() => {
    const q = query.trim().toLowerCase();
    const map = new Map<string, { topic: string; relPath: string; fact: FactView }[]>();
    for (const t of topics) {
      if (activeTopic !== '全部' && t.topic !== activeTopic) continue;
      for (const f of t.facts) {
        if (q && !f.text.toLowerCase().includes(q)) continue;
        const list = map.get(f.date) ?? [];
        list.push({ topic: t.topic, relPath: t.relPath, fact: f });
        map.set(f.date, list);
      }
    }
    return [...map.entries()].sort((a, b) => b[0].localeCompare(a[0]));
  }, [topics, activeTopic, query]);

  const openCommitments = (data?.commitments ?? []).filter((c) => c.status === 'open');

  return (
    <div className="p-8">
      <div className="mb-6 flex items-center justify-between">
        <div className="flex items-center gap-4">
          <Brain className={`w-8 h-8 text-primary ${loading ? 'animate-pulse' : ''}`} />
          <div>
            <h1 className="text-2xl font-bold text-foreground">记忆</h1>
            <p className="text-sm text-muted-foreground">
              一行条事实，按主题分文件；随笔和想法单独一栏
            </p>
          </div>
        </div>
        <button
          onClick={() => void reload()}
          disabled={loading}
          className="flex items-center gap-2 rounded-lg bg-primary px-4 py-2 text-primary-foreground transition-all hover:bg-primary/90 disabled:opacity-50"
        >
          <RefreshCw className={`w-4 h-4 ${loading ? 'animate-spin' : ''}`} />
          <span className="font-medium">{loading ? '加载中…' : '刷新'}</span>
        </button>
      </div>

      {error && (
        <div className="neural-card mb-4 border-[#ff4757] p-4">
          <p className="text-sm text-[#ff4757]">加载失败：{error}</p>
        </div>
      )}

      {/* 统计 */}
      <div className="mb-6 grid grid-cols-2 gap-4 md:grid-cols-4">
        {[
          { label: '事实', value: data?.stats.factCount ?? 0, color: 'text-primary' },
          { label: '主题', value: data?.stats.topicCount ?? 0, color: 'text-[#00ff88]' },
          { label: '未完成承诺', value: data?.stats.openCommitments ?? 0, color: 'text-[#ffb347]' },
          { label: '逾期承诺', value: data?.stats.overdueCommitments ?? 0, color: 'text-[#ff4757]' },
        ].map((s) => (
          <div key={s.label} className="neural-card no-hover p-4">
            <p className={`text-2xl font-bold ${s.color}`}>{s.value}</p>
            <p className="text-xs text-muted-foreground">{s.label}</p>
          </div>
        ))}
      </div>

      {/* 承诺 */}
      {openCommitments.length > 0 && (
        <div className="neural-card no-hover mb-6 p-4">
          <div className="mb-3 flex items-center gap-2">
            <Clock className="w-4 h-4 text-[#ffb347]" />
            <h2 className="text-sm font-semibold text-foreground">未完成的承诺</h2>
          </div>
          <div className="space-y-2">
            {openCommitments.map((c) => (
              <div
                key={c.id}
                className="flex items-center gap-3 rounded-lg border border-border/60 bg-background/40 px-3 py-2"
              >
                {c.overdue ? (
                  <AlertTriangle className="w-4 h-4 shrink-0 text-[#ff4757]" />
                ) : (
                  <Pin className="w-4 h-4 shrink-0 text-muted-foreground" />
                )}
                <div className="min-w-0 flex-1">
                  <p className="text-sm text-foreground">{c.text}</p>
                  <p className={`text-[11px] ${c.overdue ? 'text-[#ff4757]' : 'text-muted-foreground'}`}>
                    {c.due ? `${c.due.slice(0, 16).replace('T', ' ')} 前` : '未定期限'}
                    {c.overdue && ' · 已逾期'}
                  </p>
                </div>
                <button
                  onClick={async () => {
                    await fetch('/api/memory', {
                      method: 'PATCH',
                      headers: { 'Content-Type': 'application/json' },
                      body: JSON.stringify({ action: 'commitment', id: c.id, status: 'done' }),
                    });
                    void reload();
                  }}
                  className="shrink-0 rounded-md border border-[#00ff88]/40 px-2 py-1 text-xs text-[#00ff88] hover:bg-[#00ff88]/10"
                >
                  完成
                </button>
                <button
                  onClick={async () => {
                    await fetch('/api/memory', {
                      method: 'PATCH',
                      headers: { 'Content-Type': 'application/json' },
                      body: JSON.stringify({ action: 'commitment', id: c.id, status: 'dropped' }),
                    });
                    void reload();
                  }}
                  className="shrink-0 rounded-md border border-border px-2 py-1 text-xs text-muted-foreground hover:text-foreground"
                >
                  作废
                </button>
              </div>
            ))}
          </div>
        </div>
      )}

      {/* 随笔：memory/随笔 下的长文想法 */}
      {essays.length > 0 && (
        <div className="mb-6">
          <div className="mb-3 flex flex-wrap items-center gap-2">
            <Lightbulb className="h-4 w-4 text-[#f472b6]" />
            <h2 className="text-sm font-semibold text-foreground">随笔</h2>
            <span className="text-xs text-muted-foreground">
              {essays.length} 条 · 灵光一现，status 待验证
            </span>
          </div>
          <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
            {essays.map((essay) => (
              <EssayCard key={essay.relPath} essay={essay} />
            ))}
          </div>
        </div>
      )}

      {/* 搜索 + 视图切换 + 主题过滤 */}
      <div className="mb-4 flex flex-wrap items-center gap-2">
        <div className="relative flex-1 min-w-[200px]">
          <Search className="absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-muted-foreground" />
          <input
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder="搜索事实…"
            className="w-full rounded-lg border border-border bg-background py-2 pl-9 pr-3 text-sm text-foreground focus:border-primary focus:outline-none"
          />
        </div>
        <div className="flex gap-1 rounded-lg border border-border p-0.5">
          <button
            onClick={() => setView('list')}
            className={`flex items-center gap-1 rounded-md px-2.5 py-1.5 text-xs transition-colors ${
              view === 'list' ? 'bg-primary/15 text-primary' : 'text-muted-foreground hover:text-foreground'
            }`}
          >
            <Layers className="w-3.5 h-3.5" /> 列表
          </button>
          <button
            onClick={() => setView('timeline')}
            className={`flex items-center gap-1 rounded-md px-2.5 py-1.5 text-xs transition-colors ${
              view === 'timeline' ? 'bg-primary/15 text-primary' : 'text-muted-foreground hover:text-foreground'
            }`}
          >
            <Calendar className="w-3.5 h-3.5" /> 时间轴
          </button>
        </div>
        <div className="flex flex-wrap gap-1.5">
          {topicNames.slice(0, 12).map((name) => (
            <button
              key={name}
              onClick={() => setActiveTopic(name)}
              className={`rounded-lg border px-2.5 py-1.5 text-xs transition-colors ${
                activeTopic === name
                  ? 'border-primary bg-primary/15 text-primary'
                  : 'border-border text-muted-foreground hover:text-foreground'
              }`}
            >
              {name}
            </button>
          ))}
        </div>
      </div>

      {/* 列表视图 */}
      {view === 'list' &&
        (filtered.length === 0 ? (
          <EmptyState hasTopics={topics.length > 0} />
        ) : (
          <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
            {filtered.map((t) => (
              <TopicCard key={t.relPath} topic={t} onChanged={() => void reload()} />
            ))}
          </div>
        ))}

      {/* 时间轴视图 */}
      {view === 'timeline' &&
        (byDate.length === 0 ? (
          <EmptyState hasTopics={topics.length > 0} />
        ) : (
          <div className="relative pl-6">
            {/* 竖线 */}
            <div className="absolute left-2 top-1 bottom-1 w-px bg-border" />
            <div className="space-y-6">
              {byDate.map(([date, items]) => (
                <div key={date} className="relative">
                  {/* 节点圆点 */}
                  <div className="absolute -left-[18px] top-1.5 h-2.5 w-2.5 rounded-full border-2 border-primary bg-background" />
                  <div className="mb-2 flex items-center gap-2">
                    <span className="text-sm font-semibold text-foreground">{date}</span>
                    <span className="text-xs text-muted-foreground">{items.length} 条</span>
                  </div>
                  <div className="space-y-1.5">
                    {items.map(({ topic, relPath, fact }) => (
                      <div
                        key={`${relPath}-${fact.id}`}
                        className="rounded-lg border border-border/50 bg-background/40 px-3 py-2"
                      >
                        <p className="text-sm text-foreground">{fact.text}</p>
                        <div className="mt-1 flex flex-wrap items-center gap-2 text-[11px] text-muted-foreground">
                          <span className="rounded bg-primary/10 px-1.5 py-0.5 text-primary">{topic}</span>
                          <span
                            className={`rounded border px-1.5 py-0.5 ${LIFECYCLE_COLOR[fact.lifecycle] ?? ''}`}
                          >
                            {LIFECYCLE_LABEL[fact.lifecycle] ?? fact.lifecycle}
                          </span>
                          {fact.confidence === 'inferred' && <span className="text-[#ffb347]">推断</span>}
                        </div>
                      </div>
                    ))}
                  </div>
                </div>
              ))}
            </div>
          </div>
        ))}
    </div>
  );
}
