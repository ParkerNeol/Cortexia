'use client';

import {
  Anchor,
  CalendarDays,
  Check,
  MapPin,
  Play,
  Radar,
  RefreshCw,
  Trash2,
  Users,
} from 'lucide-react';
import { useMemo, useState } from 'react';
import { useApi } from '@/hooks/use-api';

interface ScheduleEvent {
  id: string;
  title: string;
  start: string;
  all_day?: boolean;
  place?: string;
  city?: string;
  people?: string[];
  status: string;
  confidence?: number;
  source?: { message?: string; session_id?: string };
}

interface ScheduleResponse {
  events?: ScheduleEvent[];
}

interface TriggerResult {
  ok?: boolean;
  fire?: boolean;
  value?: unknown;
  detail?: unknown;
  message?: string;
  error?: string;
}

interface TriggerTask {
  id: string;
  name: string;
  status: string;
  fire_once?: boolean;
  interval_seconds?: number;
  message?: string;
  code?: string;
  last_checked_at?: string | null;
  last_result?: TriggerResult | null;
  last_error?: string;
  consecutive_errors?: number;
}

interface TriggersResponse {
  triggers?: TriggerTask[];
}

const WEEKDAYS = ['日', '一', '二', '三', '四', '五', '六'];

function localDayKey(date = new Date()): string {
  const y = date.getFullYear();
  const m = String(date.getMonth() + 1).padStart(2, '0');
  const d = String(date.getDate()).padStart(2, '0');
  return `${y}-${m}-${d}`;
}

function dayLabel(key: string): string {
  const today = localDayKey();
  const tomorrowDate = new Date();
  tomorrowDate.setDate(tomorrowDate.getDate() + 1);
  if (key === today) return '今天';
  if (key === localDayKey(tomorrowDate)) return '明天';
  const date = new Date(`${key}T00:00:00+08:00`);
  if (Number.isNaN(date.getTime())) return key;
  return `${key.slice(5).replace('-', '/')} 周${WEEKDAYS[date.getDay()]}`;
}

function timeLabel(event: ScheduleEvent): string {
  if (event.all_day) return '全天';
  const date = new Date(event.start);
  if (Number.isNaN(date.getTime())) return '—';
  return date.toLocaleTimeString('zh-CN', {
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
    timeZone: 'Asia/Shanghai',
  });
}

function formatMoment(value?: string | null): string {
  if (!value) return '—';
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return date.toLocaleString('zh-CN', {
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
    timeZone: 'Asia/Shanghai',
  });
}

function triggerStatusLabel(status: string): string {
  switch (status) {
    case 'active':
      return '启用中';
    case 'pending':
      return '待批准';
    case 'done':
      return '已完成';
    case 'disabled':
      return '已停用';
    case 'cancelled':
      return '已取消';
    default:
      return status;
  }
}

function triggerStatusClass(status: string): string {
  switch (status) {
    case 'active':
      return 'text-[#00ff88]';
    case 'pending':
      return 'text-[#ffb347]';
    case 'disabled':
      return 'text-[#ff4757]';
    default:
      return 'text-muted-foreground';
  }
}

function resultText(result?: TriggerResult | null): string {
  if (!result) return '尚未检查';
  if (!result.ok) return result.error ? `失败：${result.error.slice(0, 80)}` : '失败';
  const fire = result.fire ? '命中' : '未命中';
  const value = result.value === undefined || result.value === null
    ? ''
    : ` · value=${String(result.value)}`;
  return `${fire}${value}`;
}

export default function AnchorPage() {
  const { data, error, loading, reload } =
    useApi<ScheduleResponse>('/api/schedule?days=30');
  const triggersApi = useApi<TriggersResponse>('/api/triggers');
  const [tab, setTab] = useState<'schedule' | 'triggers'>('schedule');
  const [busy, setBusy] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const [runResults, setRunResults] = useState<Record<string, TriggerResult>>({});

  const events = useMemo(() => data?.events ?? [], [data]);
  const triggers = useMemo(
    () => triggersApi.data?.triggers ?? [],
    [triggersApi.data]
  );

  const grouped = useMemo(() => {
    const map = new Map<string, ScheduleEvent[]>();
    for (const event of events) {
      const key = (event.start || '').slice(0, 10);
      if (!key) continue;
      if (!map.has(key)) map.set(key, []);
      map.get(key)!.push(event);
    }
    return Array.from(map.entries()).sort(([a], [b]) => a.localeCompare(b));
  }, [events]);

  const tentative = events.filter((e) => e.status === 'tentative').length;
  const todayCount = grouped.find(([key]) => key === localDayKey())?.[1].length ?? 0;
  const activeTriggers = triggers.filter((t) => t.status === 'active').length;
  const pendingTriggers = triggers.filter((t) => t.status === 'pending').length;
  const brokenTriggers = triggers.filter(
    (t) => (t.consecutive_errors ?? 0) > 0 && t.status !== 'cancelled'
  ).length;

  const refreshing = tab === 'schedule' ? loading : triggersApi.loading;

  async function setStatus(id: string, status: string) {
    setBusy(id);
    setMessage(null);
    try {
      const res = await fetch('/api/schedule', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ id, status }),
      });
      const json = (await res.json()) as { error?: string };
      if (!res.ok) throw new Error(json.error ?? `更新失败 (${res.status})`);
      await reload();
    } catch (err) {
      setMessage(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(null);
    }
  }

  async function triggerAction(
    id: string,
    action: 'approve' | 'cancel' | 'run'
  ) {
    setBusy(id);
    setMessage(null);
    try {
      const res = await fetch('/api/triggers', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ id, action }),
      });
      const json = (await res.json()) as {
        error?: string;
        result?: TriggerResult;
      };
      if (!res.ok) throw new Error(json.error ?? `操作失败 (${res.status})`);
      if (json.result) {
        setRunResults((prev) => ({ ...prev, [id]: json.result! }));
      }
      await triggersApi.reload();
    } catch (err) {
      setMessage(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(null);
    }
  }

  function refreshActive() {
    void (tab === 'schedule' ? reload() : triggersApi.reload());
  }

  return (
    <div className="p-8">
      <div className="mb-6 flex items-center justify-between">
        <div className="flex items-center gap-4">
          <Anchor className="w-8 h-8 text-primary" />
          <div>
            <h1 className="text-2xl font-bold text-foreground">锚点</h1>
            <p className="text-sm text-muted-foreground">
              到点提醒与条件巡查：日程由对话自动记录，触发器在条件成立时提醒
            </p>
          </div>
        </div>
        <button
          onClick={refreshActive}
          disabled={refreshing}
          className="flex items-center gap-2 rounded-lg bg-muted px-4 py-2 text-muted-foreground transition-all hover:bg-primary hover:text-primary-foreground disabled:opacity-50"
        >
          <RefreshCw className={`w-4 h-4 ${refreshing ? 'animate-spin' : ''}`} />
          <span className="font-medium">刷新</span>
        </button>
      </div>

      <div className="mb-6 flex items-center gap-1 border-b border-border">
        <button
          onClick={() => setTab('schedule')}
          className={`flex items-center gap-2 border-b-2 px-4 py-2 text-sm font-medium transition-colors ${
            tab === 'schedule'
              ? 'border-primary text-primary'
              : 'border-transparent text-muted-foreground hover:text-foreground'
          }`}
        >
          <CalendarDays className="w-4 h-4" />
          日程
        </button>
        <button
          onClick={() => setTab('triggers')}
          className={`flex items-center gap-2 border-b-2 px-4 py-2 text-sm font-medium transition-colors ${
            tab === 'triggers'
              ? 'border-primary text-primary'
              : 'border-transparent text-muted-foreground hover:text-foreground'
          }`}
        >
          <Radar className="w-4 h-4" />
          巡查
          {triggers.length > 0 && (
            <span className="rounded-full bg-muted px-1.5 py-0.5 text-[10px] text-muted-foreground">
              {triggers.length}
            </span>
          )}
        </button>
      </div>

      {error && (
        <div className="neural-card mb-4 border-[#ff4757] p-4">
          <p className="text-sm text-[#ff4757]">读取日程失败：{error}</p>
        </div>
      )}
      {triggersApi.error && (
        <div className="neural-card mb-4 border-[#ff4757] p-4">
          <p className="text-sm text-[#ff4757]">
            读取触发器失败：{triggersApi.error}
          </p>
        </div>
      )}
      {message && (
        <div className="neural-card mb-4 border-[#ff4757] p-4">
          <p className="text-sm text-[#ff4757]">{message}</p>
        </div>
      )}

      {tab === 'schedule' ? (
        <>
          <div className="mb-6 grid grid-cols-2 gap-4 md:grid-cols-3">
            <div className="neural-card p-4 text-center">
              <p className="text-2xl font-bold text-primary">{events.length}</p>
              <p className="text-xs text-muted-foreground">未来 30 天</p>
            </div>
            <div className="neural-card p-4 text-center">
              <p className="text-2xl font-bold text-[#00ff88]">{todayCount}</p>
              <p className="text-xs text-muted-foreground">今天</p>
            </div>
            <div className="neural-card p-4 text-center">
              <p className="text-2xl font-bold text-[#ffb347]">{tentative}</p>
              <p className="text-xs text-muted-foreground">待确认</p>
            </div>
          </div>

          {!loading && grouped.length === 0 && (
            <div className="neural-card p-8 text-center">
              <p className="text-sm text-muted-foreground">
                还没有记录日程。在会话里直接说「我周五要去找一下导师」，
                系统会在后台识别并记到这里。
              </p>
            </div>
          )}

          <div className="space-y-7">
            {grouped.map(([day, items]) => (
              <section key={day}>
                <div className="mb-3 flex items-center gap-3">
                  <h2 className="text-lg font-semibold text-foreground">
                    {dayLabel(day)}
                  </h2>
                  <span className="rounded-full bg-muted px-2 py-0.5 text-xs text-muted-foreground">
                    {items.length}
                  </span>
                </div>
                <div className="grid gap-3 md:grid-cols-2">
                  {items.map((event) => (
                    <article
                      key={event.id}
                      className={`neural-card p-4 ${
                        event.status === 'tentative' ? 'border-[#ffb347]' : ''
                      }`}
                    >
                      <div className="flex items-start justify-between gap-3">
                        <div className="min-w-0">
                          <div className="flex items-baseline gap-2">
                            <span className="font-mono text-sm text-primary">
                              {timeLabel(event)}
                            </span>
                            <h3 className="truncate text-base font-medium text-foreground">
                              {event.title}
                            </h3>
                          </div>
                          <div className="mt-1.5 flex flex-wrap items-center gap-x-4 gap-y-1 text-xs text-muted-foreground">
                            {(event.place || event.city) && (
                              <span className="inline-flex items-center gap-1">
                                <MapPin className="w-3 h-3" />
                                {event.place || event.city}
                              </span>
                            )}
                            {event.people && event.people.length > 0 && (
                              <span className="inline-flex items-center gap-1">
                                <Users className="w-3 h-3" />
                                {event.people.join('、')}
                              </span>
                            )}
                            <span
                              className={
                                event.status === 'tentative'
                                  ? 'text-[#ffb347]'
                                  : 'text-[#00ff88]'
                              }
                            >
                              {event.status === 'tentative' ? '待确认' : '已记录'}
                            </span>
                          </div>
                        </div>
                        <div className="flex shrink-0 items-center gap-1">
                          {event.status === 'tentative' && (
                            <button
                              title="确认这条日程"
                              disabled={busy === event.id}
                              onClick={() => void setStatus(event.id, 'active')}
                              className="rounded-lg p-2 text-muted-foreground transition-all hover:bg-[#00ff88]/10 hover:text-[#00ff88] disabled:opacity-40"
                            >
                              <Check className="w-4 h-4" />
                            </button>
                          )}
                          <button
                            title="标记完成"
                            disabled={busy === event.id}
                            onClick={() => void setStatus(event.id, 'done')}
                            className="rounded-lg p-2 text-muted-foreground transition-all hover:bg-primary/10 hover:text-primary disabled:opacity-40"
                          >
                            <Check className="w-4 h-4" />
                          </button>
                          <button
                            title="取消"
                            disabled={busy === event.id}
                            onClick={() => void setStatus(event.id, 'cancelled')}
                            className="rounded-lg p-2 text-muted-foreground transition-all hover:bg-[#ff4757]/15 hover:text-[#ff4757] disabled:opacity-40"
                          >
                            <Trash2 className="w-4 h-4" />
                          </button>
                        </div>
                      </div>
                    </article>
                  ))}
                </div>
              </section>
            ))}
          </div>
        </>
      ) : (
        <>
          <div className="mb-6 grid grid-cols-3 gap-4">
            <div className="neural-card p-4 text-center">
              <p className="text-2xl font-bold text-[#00ff88]">
                {activeTriggers}
              </p>
              <p className="text-xs text-muted-foreground">启用中</p>
            </div>
            <div className="neural-card p-4 text-center">
              <p className="text-2xl font-bold text-[#ffb347]">
                {pendingTriggers}
              </p>
              <p className="text-xs text-muted-foreground">待批准</p>
            </div>
            <div className="neural-card p-4 text-center">
              <p className="text-2xl font-bold text-[#ff4757]">
                {brokenTriggers}
              </p>
              <p className="text-xs text-muted-foreground">异常</p>
            </div>
          </div>

          {!triggersApi.loading && triggers.length === 0 && (
            <div className="neural-card p-8 text-center">
              <p className="text-sm text-muted-foreground">
                还没有条件触发器。在会话里说「帮我盯着链尾数量，到 500 提醒我
                采用 embedding 方案」，系统会写一条 check(ctx) 脚本，
                批准后由守护进程定期检查。
              </p>
            </div>
          )}

          <div className="grid gap-3 md:grid-cols-2">
            {triggers.map((trigger) => {
              const run = runResults[trigger.id];
              const canApprove = trigger.status === 'pending';
              const canCancel = ['active', 'pending'].includes(trigger.status);
              return (
                <article key={trigger.id} className="neural-card p-4">
                  <div className="flex items-start justify-between gap-3">
                    <div className="min-w-0">
                      <h3 className="truncate text-base font-medium text-foreground">
                        {trigger.name}
                      </h3>
                      <p className="mt-1 text-xs text-muted-foreground">
                        <span className={triggerStatusClass(trigger.status)}>
                          {triggerStatusLabel(trigger.status)}
                        </span>
                        {' · '}
                        每 {trigger.interval_seconds ?? 300}s 检查
                        {trigger.fire_once ? ' · 一次性' : ' · 可重复'}
                        {' · 上次 '}
                        {formatMoment(trigger.last_checked_at)}
                      </p>
                    </div>
                    <div className="flex shrink-0 items-center gap-1">
                      {canApprove && (
                        <button
                          title="批准并启用"
                          disabled={busy === trigger.id}
                          onClick={() =>
                            void triggerAction(trigger.id, 'approve')
                          }
                          className="rounded-lg p-2 text-muted-foreground transition-all hover:bg-[#00ff88]/10 hover:text-[#00ff88] disabled:opacity-40"
                        >
                          <Check className="w-4 h-4" />
                        </button>
                      )}
                      <button
                        title="立即执行一次（不推送）"
                        disabled={busy === trigger.id}
                        onClick={() => void triggerAction(trigger.id, 'run')}
                        className="rounded-lg p-2 text-muted-foreground transition-all hover:bg-primary/10 hover:text-primary disabled:opacity-40"
                      >
                        <Play className="w-4 h-4" />
                      </button>
                      {canCancel && (
                        <button
                          title="取消触发器"
                          disabled={busy === trigger.id}
                          onClick={() => void triggerAction(trigger.id, 'cancel')}
                          className="rounded-lg p-2 text-muted-foreground transition-all hover:bg-[#ff4757]/15 hover:text-[#ff4757] disabled:opacity-40"
                        >
                          <Trash2 className="w-4 h-4" />
                        </button>
                      )}
                    </div>
                  </div>

                  {trigger.message && (
                    <p className="mt-2 text-sm text-foreground">
                      {trigger.message}
                    </p>
                  )}
                  <p className="mt-1.5 text-xs text-muted-foreground">
                    上次结果：{resultText(trigger.last_result)}
                  </p>
                  {run && (
                    <p
                      className={`mt-1 text-xs ${
                        run.ok ? 'text-[#00ff88]' : 'text-[#ff4757]'
                      }`}
                    >
                      本次执行：{resultText(run)}
                    </p>
                  )}
                  {trigger.last_error && (
                    <p className="mt-1 break-all text-xs text-[#ff4757]">
                      {trigger.last_error}
                    </p>
                  )}

                  {trigger.code && (
                    <details className="mt-3">
                      <summary className="cursor-pointer text-xs text-muted-foreground hover:text-primary">
                        查看脚本
                      </summary>
                      <pre className="mt-2 max-h-56 overflow-auto rounded-lg bg-black/30 p-3 text-xs whitespace-pre-wrap text-muted-foreground">
                        {trigger.code}
                      </pre>
                    </details>
                  )}
                </article>
              );
            })}
          </div>
        </>
      )}
    </div>
  );
}
