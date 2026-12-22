'use client';

import {
  AlertTriangle,
  Check,
  CheckCircle2,
  Cpu,
  Pause,
  Play,
  RefreshCw,
  Save,
  X,
} from 'lucide-react';
import { useCallback, useEffect, useState } from 'react';
import type { WorkerConfig, WorkerStatus, WorkerTaskView } from '@/lib/cortexia';
import { Breadcrumbs } from '@/components/Breadcrumbs';

const STATUS_LABELS: Record<string, string> = {
  queued: '排队中',
  running: '进行中',
  done: '已完成',
  needs_review: '待审',
  failed: '失败',
  cancelled: '已丢弃',
};

export default function WorkerSettingsPage() {
  const [status, setStatus] = useState<WorkerStatus | null>(null);
  const [form, setForm] = useState<WorkerConfig | null>(null);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [acting, setActing] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);

  const applyStatus = useCallback((data: WorkerStatus) => {
    setStatus(data);
    setForm(data.config);
  }, []);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const res = await fetch('/api/settings/worker', { cache: 'no-store' });
      const data = (await res.json()) as WorkerStatus & { error?: string };
      if (!res.ok) throw new Error(data.error || '读取后台工作者状态失败');
      applyStatus(data);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setLoading(false);
    }
  }, [applyStatus]);

  useEffect(() => {
    void load();
  }, [load]);

  function updateField(key: keyof WorkerConfig, value: boolean | number | string) {
    setForm((prev) => (prev ? ({ ...prev, [key]: value } as WorkerConfig) : prev));
  }

  async function save() {
    if (!form) return;
    setSaving(true);
    setError(null);
    setMessage(null);
    try {
      const res = await fetch('/api/settings/worker', {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(form),
      });
      const data = (await res.json()) as WorkerStatus & { error?: string };
      if (!res.ok) throw new Error(data.error || '保存失败');
      applyStatus(data);
      setMessage('配置已保存');
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setSaving(false);
    }
  }

  async function act(
    action: 'accept' | 'dismiss' | 'pause' | 'resume' | 'feedback',
    taskId?: string,
    vote?: 'up' | 'down'
  ) {
    setActing(`${action}:${taskId ?? ''}`);
    setError(null);
    setMessage(null);
    try {
      const res = await fetch('/api/settings/worker', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ action, task_id: taskId, vote }),
      });
      const data = (await res.json()) as WorkerStatus & { error?: string };
      if (!res.ok) throw new Error(data.error || '操作失败');
      applyStatus(data);
      const labels: Record<string, string> = {
        accept: '已确认并移入 知识/研究/',
        dismiss: '已丢弃该结果',
        feedback: vote === 'down' ? '已记录：降低该来源权重' : '已记录：提升该来源权重',
        pause: '已暂停后台工作者',
        resume: '已恢复后台工作者',
      };
      setMessage(labels[action] || '已完成');
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setActing(null);
    }
  }

  const inputClass =
    'w-full rounded-lg border border-border bg-background px-3 py-2 text-sm text-foreground focus:border-primary focus:outline-none';

  const checkbox = (
    key: keyof WorkerConfig,
    label: string,
    hint?: string
  ) => (
    <label className="flex cursor-pointer items-start gap-3 rounded-lg border border-border p-3">
      <input
        type="checkbox"
        className="mt-0.5 h-4 w-4 accent-[var(--primary)]"
        checked={Boolean(form?.[key])}
        onChange={(e) => updateField(key, e.target.checked)}
      />
      <span className="min-w-0">
        <span className="block text-sm font-medium text-foreground">{label}</span>
        {hint && <span className="mt-0.5 block text-xs text-muted-foreground">{hint}</span>}
      </span>
    </label>
  );

  const numberField = (
    key: keyof WorkerConfig,
    label: string,
    hint?: string
  ) => (
    <label className="block">
      <span className="mb-1 block text-sm font-medium text-foreground">{label}</span>
      <input
        type="number"
        min={0}
        className={inputClass}
        value={Number(form?.[key] ?? 0)}
        onChange={(e) => updateField(key, Number(e.target.value) || 0)}
      />
      {hint && <span className="mt-1 block text-xs text-muted-foreground">{hint}</span>}
    </label>
  );

  const recentRow = (item: WorkerTaskView) => {
    const review = item.status === 'needs_review';
    const busy = acting !== null;
    return (
      <div key={item.id} className="rounded-lg border border-border p-4">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div className="min-w-0 flex-1">
            <div className="flex flex-wrap items-center gap-2">
              <span
                className={`rounded-full px-2 py-0.5 text-[11px] ${
                  review
                    ? 'bg-amber-500/15 text-amber-500'
                    : item.status === 'done'
                      ? 'bg-[#00ff88]/15 text-[#00ff88]'
                      : item.status === 'failed'
                        ? 'bg-[#ff4757]/15 text-[#ff4757]'
                        : 'bg-muted text-muted-foreground'
                }`}
              >
                {STATUS_LABELS[item.status || ''] || item.status || '未知'}
              </span>
              <p className="font-medium text-foreground">{item.title}</p>
            </div>
            {item.summary && (
              <p className="mt-1 text-sm text-muted-foreground">{item.summary}</p>
            )}
            <p className="mt-1 break-all font-mono text-xs text-muted-foreground">
              {item.id} · 来源 {item.source || '-'} · 置信度 {item.confidence || '-'}
              {item.note_path ? ` · ${item.note_path}` : ''}
            </p>
          </div>
          <div className="flex shrink-0 flex-wrap items-center gap-2">
            {review && (
              <>
                <button
                  onClick={() => void act('accept', item.id)}
                  disabled={busy}
                  className="flex items-center gap-1 rounded-lg bg-[#00ff88]/15 px-3 py-1.5 text-xs font-medium text-[#00ff88] hover:bg-[#00ff88]/25 disabled:opacity-50"
                >
                  <Check className="h-3.5 w-3.5" />
                  确认入库
                </button>
                <button
                  onClick={() => void act('dismiss', item.id)}
                  disabled={busy}
                  className="flex items-center gap-1 rounded-lg bg-[#ff4757]/15 px-3 py-1.5 text-xs font-medium text-[#ff4757] hover:bg-[#ff4757]/25 disabled:opacity-50"
                >
                  <X className="h-3.5 w-3.5" />
                  丢弃
                </button>
              </>
            )}
            <button
              onClick={() => void act('feedback', item.id, 'up')}
              disabled={busy}
              className="rounded-lg border border-border px-2.5 py-1.5 text-xs text-muted-foreground hover:border-primary hover:text-primary disabled:opacity-50"
              title="提升该来源的后续任务优先级"
            >
              有用
            </button>
            <button
              onClick={() => void act('feedback', item.id, 'down')}
              disabled={busy}
              className="rounded-lg border border-border px-2.5 py-1.5 text-xs text-muted-foreground hover:border-primary hover:text-primary disabled:opacity-50"
              title="降低该来源的后续任务优先级"
            >
              没用
            </button>
          </div>
        </div>
      </div>
    );
  };

  return (
    <div className="p-8">
      <Breadcrumbs items={[{ label: '设置', href: '/settings' }, { label: '空闲后台工作者' }]} />

      <div className="mb-6 flex flex-wrap items-center justify-between gap-4">
        <div className="flex items-center gap-4">
          <Cpu className="h-8 w-8 text-primary" />
          <div>
            <h1 className="text-2xl font-bold text-foreground">空闲后台工作者</h1>
            <p className="text-sm text-muted-foreground">
              没在对话时空闲时自主搜索、阅读资料并整理研究笔记草稿
            </p>
          </div>
        </div>
        <div className="flex items-center gap-2">
          {status && (
            <button
              onClick={() => void act(status.paused ? 'resume' : 'pause')}
              disabled={acting !== null}
              className="flex items-center gap-2 rounded-lg bg-muted px-4 py-2 text-muted-foreground transition-all hover:bg-primary hover:text-primary-foreground disabled:opacity-50"
            >
              {status.paused ? <Play className="h-4 w-4" /> : <Pause className="h-4 w-4" />}
              <span className="font-medium">{status.paused ? '恢复' : '暂停'}</span>
            </button>
          )}
          <button
            onClick={() => void load()}
            disabled={loading}
            className="flex items-center gap-2 rounded-lg bg-muted px-4 py-2 text-muted-foreground transition-all hover:bg-primary hover:text-primary-foreground disabled:opacity-50"
          >
            <RefreshCw className={`h-4 w-4 ${loading ? 'animate-spin' : ''}`} />
            <span className="font-medium">刷新</span>
          </button>
        </div>
      </div>

      {message && (
        <div className="mb-4 flex items-start gap-2 rounded-xl border border-[#00ff88] bg-[#00ff88]/10 p-4">
          <CheckCircle2 className="mt-0.5 h-4 w-4 text-[#00ff88]" />
          <p className="text-sm text-[#00ff88]">{message}</p>
        </div>
      )}
      {error && (
        <div className="mb-4 flex items-start gap-2 rounded-xl border border-[#ff4757] bg-[#ff4757]/10 p-4">
          <AlertTriangle className="mt-0.5 h-4 w-4 text-[#ff4757]" />
          <p className="text-sm text-[#ff4757]">{error}</p>
        </div>
      )}

      {!form ? (
        <div className="neural-card p-10 text-center text-muted-foreground">
          {loading ? '正在读取工作者状态…' : '无法读取后台工作者配置'}
        </div>
      ) : (
        <div className="max-w-5xl space-y-4">
          <div className="neural-card p-6">
            <div className="mb-4 flex flex-wrap items-center gap-3">
              <h2 className="text-lg font-semibold text-foreground">运行状态</h2>
              <span
                className={`rounded-full px-2 py-0.5 text-[11px] ${
                  !status?.enabled
                    ? 'bg-muted text-muted-foreground'
                    : status?.paused
                      ? 'bg-amber-500/15 text-amber-500'
                      : 'bg-[#00ff88]/15 text-[#00ff88]'
                }`}
              >
                {!status?.enabled ? '已关闭' : status?.paused ? '已暂停' : '待命'}
              </span>
            </div>
            <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
              <div className="rounded-lg border border-border p-3">
                <p className="text-xs text-muted-foreground">任务统计</p>
                <p className="mt-1 text-sm text-foreground">
                  {Object.entries(status?.counts || {})
                    .map(([k, v]) => `${STATUS_LABELS[k] || k} ${v}`)
                    .join(' · ') || '暂无任务'}
                </p>
              </div>
              <div className="rounded-lg border border-border p-3">
                <p className="text-xs text-muted-foreground">今日 token</p>
                <p className="mt-1 text-sm text-foreground">
                  {status?.days_usage ?? 0}
                  {form.daily_token_budget > 0 ? ` / ${form.daily_token_budget}` : ' / 不限'}
                </p>
              </div>
              <div className="rounded-lg border border-border p-3">
                <p className="text-xs text-muted-foreground">最近检查</p>
                <p className="mt-1 font-mono text-xs text-foreground">
                  {status?.state.last_tick || '尚未运行'}
                </p>
              </div>
              <div className="rounded-lg border border-border p-3">
                <p className="text-xs text-muted-foreground">来源权重</p>
                <p className="mt-1 text-xs text-foreground">
                  {Object.entries(status?.state.source_scores || {})
                    .map(([k, v]) => `${k} ${v > 0 ? '+' : ''}${v}`)
                    .join(' · ') || '暂无反馈'}
                </p>
              </div>
            </div>
            <p className="mt-3 text-xs text-muted-foreground">
              只有在没有活跃对话任务、最近没聊天、桌面输入空闲、不在静默时段且电量/CPU
              允许时才会运行；用户一发消息就会让路。结果默认进入「待处理/研究/」待审，
              确认后才进入「知识/研究/」并挂链图。
            </p>
          </div>

          <div className="neural-card p-6">
            <div className="mb-4 flex items-center justify-between">
              <h2 className="text-lg font-semibold text-foreground">开关与权限</h2>
              <button
                onClick={() => void save()}
                disabled={saving}
                className="flex items-center gap-2 rounded-lg bg-primary px-4 py-2 font-medium text-primary-foreground disabled:opacity-50"
              >
                <Save className="h-4 w-4" />
                {saving ? '保存中…' : '保存配置'}
              </button>
            </div>
            <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
              {checkbox('enabled', '启用后台工作者', '总开关；关闭后守护进程不再执行任务')}
              {checkbox('auto_confirm', '自动确认研究笔记', '默认关闭；开启后高置信度且有足够来源的调研直接入库')}
              {checkbox('push_results', '结果推送', '完成后进入主动消息队列（受每日配额与静默时段限制）')}
              {checkbox('allow_web', '允许联网搜索/抓页', '纯 HTTP 搜索与抓页，走隐私遮罩')}
              {checkbox('allow_local', '允许读取本机允许目录', '知识/准知识/专家知识/memory/project/待处理/笔记/workspace')}
              {checkbox('respect_quiet_hours', '遵守静默时段', '随主动式设置里的 quiet_hours')}
            </div>
          </div>

          <div className="neural-card p-6">
            <h2 className="mb-4 text-lg font-semibold text-foreground">空闲门控与预算</h2>
            <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-3">
              {numberField('idle_minutes', '聊天空闲阈值（分钟）', '最近一次聊天过去多久才认为空闲')}
              {numberField('desktop_idle_minutes', '桌面无输入阈值（分钟）', '键盘鼠标空闲多久才开工；0 表示不检查')}
              {numberField('window_minutes', '预算窗口（分钟）', '在这个窗口内统计任务数和占用时间')}
              {numberField('max_tasks_per_window', '每窗口最多任务数')}
              {numberField('max_minutes_per_window', '每窗口最多占用分钟')}
              {numberField('daily_token_budget', '每日 token 预算', '0 表示不限')}
              {numberField('max_steps', '单任务最多步数')}
              {numberField('max_tool_calls', '单任务最多工具调用')}
              {numberField('max_searches', '单任务最多搜索次数')}
              {numberField('max_pages', '单任务最多抓页次数')}
              {numberField('task_timeout_seconds', '单任务超时（秒）')}
              {numberField('auto_confirm_min_sources', '自动确认所需来源数')}
              {numberField('inject_recent_hours', '会话注入时间窗（小时）', '只把最近这段时间完成的结果注入下次对话')}
              {numberField('inject_max', '每次会话最多注入条数')}
              {numberField('max_battery_percent', '低电量跳过阈值（%）', '未接电源且低于该值时不开工；0 不检查')}
              {numberField('max_cpu_percent', 'CPU 繁忙跳过阈值（%）', 'CPU 占用超过该值时不开工；0 不检查')}
              {numberField('poll_seconds', '轮询间隔（秒）')}
            </div>
          </div>

          <div className="neural-card p-6">
            <h2 className="mb-4 text-lg font-semibold text-foreground">任务队列</h2>
            {status?.queued?.length ? (
              <div className="space-y-2">
                {status.queued.map((item) => (
                  <div
                    key={item.id}
                    className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-border px-3 py-2 text-sm"
                  >
                    <span className="min-w-0 truncate text-foreground">{item.title}</span>
                    <span className="shrink-0 font-mono text-xs text-muted-foreground">
                      p={item.priority} · {item.source} · 尝试 {item.attempts ?? 0}
                    </span>
                  </div>
                ))}
              </div>
            ) : (
              <p className="text-sm text-muted-foreground">队列是空的，下次空闲扫描会自动补充任务。</p>
            )}
          </div>

          <div className="neural-card p-6">
            <h2 className="mb-4 text-lg font-semibold text-foreground">最近结果</h2>
            {status?.recent?.length ? (
              <div className="space-y-3">{status.recent.map(recentRow)}</div>
            ) : (
              <p className="text-sm text-muted-foreground">还没有完成的后台任务。</p>
            )}
          </div>
        </div>
      )}
    </div>
  );
}
