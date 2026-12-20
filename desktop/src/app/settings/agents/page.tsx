'use client';

import { Bot, RefreshCw, Save, PlugZap, AlertTriangle, CheckCircle2 } from 'lucide-react';
import { useCallback, useEffect, useState } from 'react';
import type {
  ExternalAgentConfig,
  ExternalAgentSettings,
  ExternalAgentTestResult,
} from '@/lib/cortexia';
import { Breadcrumbs } from '@/components/Breadcrumbs';

const MODEL_LABELS: Record<string, string> = {
  '': '默认（不指定）',
  'default-model': 'default-model',
  'deepseek-v4.1-flash': 'deepseek-v4.1-flash',
  'glm-5.3': 'glm-5.3',
  'glm-5.3-flash': 'glm-5.3-flash',
  'kimi-k3': 'kimi-k3',
  'kimi-k2.6': 'kimi-k2.6',
  'kimi-k2.8-preview': 'kimi-k2.8-preview',
  'hy4-preview': 'hy4-preview',
  'hy3': 'hy3',
  'minimax-m3-pay': 'minimax-m3-pay',
  'minimax-m2.7': 'minimax-m2.7',
};

const PERMISSION_LABELS: Record<string, string> = {
  auto: 'auto（自动放行）',
  default: 'default（默认确认）',
  acceptEdits: 'acceptEdits（自动接受编辑）',
  plan: 'plan（只读规划）',
  bypassPermissions: 'bypassPermissions（跳过检查）',
  dontAsk: 'dontAsk（不询问）',
};

export default function ExternalAgentsSettingsPage() {
  const [settings, setSettings] = useState<ExternalAgentSettings | null>(null);
  const [form, setForm] = useState<ExternalAgentConfig | null>(null);
  const [autoAccept, setAutoAccept] = useState(false);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [testing, setTesting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const [testResult, setTestResult] = useState<ExternalAgentTestResult | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const res = await fetch('/api/settings/external-agents', { cache: 'no-store' });
      const data = (await res.json()) as ExternalAgentSettings & { error?: string };
      if (!res.ok) throw new Error(data.error || '读取外部智能体配置失败');
      setSettings(data);
      setForm(data.config);
      setAutoAccept(Boolean(data.autoAccept));
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  function update<K extends keyof ExternalAgentConfig>(key: K, value: ExternalAgentConfig[K]) {
    setForm((prev) => (prev ? { ...prev, [key]: value } : prev));
  }

  async function save() {
    if (!form) return;
    setSaving(true);
    setError(null);
    setMessage(null);
    try {
      const res = await fetch('/api/settings/external-agents', {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ...form, auto_accept: autoAccept }),
      });
      const data = (await res.json()) as ExternalAgentSettings & { error?: string };
      if (!res.ok) throw new Error(data.error || '保存失败');
      setSettings(data);
      setForm(data.config);
      setAutoAccept(Boolean(data.autoAccept));
      setMessage('配置已保存');
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setSaving(false);
    }
  }

  async function test() {
    if (!form) return;
    setTesting(true);
    setTestResult(null);
    setError(null);
    setMessage(null);
    try {
      const res = await fetch('/api/settings/external-agents/test', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(form),
      });
      const data = (await res.json()) as ExternalAgentTestResult & { error?: string };
      if (!res.ok) throw new Error(data.error || '测试失败');
      setTestResult(data);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setTesting(false);
    }
  }

  async function toggleSdk(enabled: boolean) {
    const agentId = settings?.sdk?.agentId;
    if (!agentId) return;
    setSaving(true);
    setError(null);
    setMessage(null);
    try {
      const res = await fetch('/api/settings/external-agents', {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ agent_id: agentId, enabled }),
      });
      const data = (await res.json()) as ExternalAgentSettings & { error?: string };
      if (!res.ok) throw new Error(data.error || '操作失败');
      setSettings(data);
      setForm(data.config);
      setMessage(enabled ? '已启用 SDK 方式' : '已禁用 SDK 方式');
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setSaving(false);
    }
  }

  const inputClass =
    'w-full rounded-lg border border-border bg-background px-3 py-2 text-sm text-foreground focus:border-primary focus:outline-none';

  return (
    <div className="p-8">
      <Breadcrumbs items={[{ label: '设置', href: '/settings' }, { label: '外部智能体' }]} />

      <div className="mb-6 flex flex-wrap items-center justify-between gap-4">
        <div className="flex items-center gap-4">
          <Bot className="w-8 h-8 text-primary" />
          <div>
            <h1 className="text-2xl font-bold text-foreground">外部智能体</h1>
            <p className="text-sm text-muted-foreground">
              配置其他智能体的 CLI / SDK，让 Cortexia 派发任务并监督验收
            </p>
          </div>
        </div>
        <button
          onClick={() => void load()}
          disabled={loading}
          className="flex items-center gap-2 rounded-lg bg-muted px-4 py-2 text-muted-foreground transition-all hover:bg-primary hover:text-primary-foreground disabled:opacity-50"
        >
          <RefreshCw className={`w-4 h-4 ${loading ? 'animate-spin' : ''}`} />
          <span className="font-medium">重新读取</span>
        </button>
      </div>

      {message && (
        <div className="mb-4 flex items-start gap-2 rounded-xl border border-[#00ff88] bg-[#00ff88]/10 p-4">
          <CheckCircle2 className="w-4 h-4 text-[#00ff88] mt-0.5" />
          <p className="text-sm text-[#00ff88]">{message}</p>
        </div>
      )}
      {error && (
        <div className="mb-4 flex items-start gap-2 rounded-xl border border-[#ff4757] bg-[#ff4757]/10 p-4">
          <AlertTriangle className="w-4 h-4 text-[#ff4757] mt-0.5" />
          <p className="text-sm text-[#ff4757]">{error}</p>
        </div>
      )}

      {!form ? (
        <div className="neural-card p-10 text-center text-muted-foreground">
          {loading ? '正在读取配置…' : '没有可配置的外部智能体'}
        </div>
      ) : (
        <div className="max-w-4xl space-y-4">
          <div className="neural-card p-6">
            <div className="mb-4 flex flex-wrap items-start justify-between gap-3">
              <div>
                <div className="flex items-center gap-2">
                  <h2 className="text-lg font-semibold text-foreground">WorkBuddy（CodeBuddy Code CLI）</h2>
                  <span
                    className={`rounded-full px-2 py-0.5 text-[11px] ${
                      settings?.resolved.available
                        ? 'bg-[#00ff88]/15 text-[#00ff88]'
                        : 'bg-[#ff4757]/15 text-[#ff4757]'
                    }`}
                  >
                    {settings?.resolved.available ? 'CLI 可用' : '未找到 CLI'}
                  </span>
                  {settings?.agent && !settings.agent.enabled && (
                    <span className="rounded-full bg-muted px-2 py-0.5 text-[11px] text-muted-foreground">
                      已禁用
                    </span>
                  )}
                  {settings?.specVersion && (
                    <span
                      className="rounded-full bg-muted px-2 py-0.5 text-[11px] text-muted-foreground"
                      title="配置规范版本"
                    >
                      spec v{settings.specVersion}
                    </span>
                  )}
                </div>
                <p className="mt-1 text-sm text-muted-foreground">
                  Cortexia 通过 codebuddy CLI 的 -p 非交互模式派发任务，支持 stream-json 进度与结果验收。
                </p>
              </div>
              <button
                onClick={() => void test()}
                disabled={testing}
                className="flex items-center gap-2 rounded-lg bg-muted px-4 py-2 text-sm font-medium text-muted-foreground transition-all hover:bg-primary hover:text-primary-foreground disabled:opacity-50"
              >
                <PlugZap className="w-4 h-4" />
                {testing ? '测试中…' : '测试连接'}
              </button>
            </div>

            <div className="mb-5 rounded-lg bg-background p-3 text-xs text-muted-foreground">
              <div className="flex flex-wrap gap-x-6 gap-y-1">
                <span>
                  当前 CLI：<code className="font-mono text-foreground">{settings?.resolved.executable || '（未检测到）'}</code>
                </span>
                {settings?.resolved.version && (
                  <span>
                    版本：<span className="font-mono text-foreground">{settings.resolved.version}</span>
                  </span>
                )}
                <span>
                  来源：{settings?.resolved.source === 'config' ? '手动配置' : settings?.resolved.source === 'auto' ? '自动检测' : '—'}
                </span>
              </div>
              <p className="mt-2">{settings?.loginHint}</p>
            </div>

            {testResult && (
              <div
                className={`mb-5 flex items-start gap-2 rounded-lg border p-3 text-sm ${
                  testResult.ok
                    ? 'border-[#00ff88] bg-[#00ff88]/10 text-[#00ff88]'
                    : 'border-[#ff4757] bg-[#ff4757]/10 text-[#ff4757]'
                }`}
              >
                {testResult.ok ? (
                  <CheckCircle2 className="mt-0.5 h-4 w-4 shrink-0" />
                ) : (
                  <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" />
                )}
                <span>
                  {testResult.ok
                    ? `连接正常${testResult.version ? `（v${testResult.version}）` : ''}，已登录；${
                        testResult.duration_ms ? `耗时 ${testResult.duration_ms}ms` : ''
                      }`
                    : testResult.error || '连接失败'}
                </span>
              </div>
            )}

            <div className="grid gap-4 md:grid-cols-2">
              <div className="md:col-span-2">
                <label className="mb-1 block text-sm font-medium text-foreground">CLI 路径</label>
                <input
                  value={form.codebuddy_path}
                  onChange={(e) => update('codebuddy_path', e.target.value)}
                  placeholder="留空自动查找（%LOCALAPPDATA%\\codebuddy\\bin\\codebuddy.exe 或 PATH 里的 codebuddy / cbc）"
                  className={`${inputClass} font-mono`}
                />
              </div>

              <div>
                <label className="mb-1 block text-sm font-medium text-foreground">模型</label>
                <select
                  value={form.model}
                  onChange={(e) => update('model', e.target.value)}
                  className={inputClass}
                >
                  {(settings?.models ?? ['']).map((model) => (
                    <option key={model} value={model}>
                      {MODEL_LABELS[model] ?? model}
                    </option>
                  ))}
                </select>
                <p className="mt-1 text-xs text-muted-foreground">留空则用 CLI 默认模型</p>
              </div>

              <div>
                <label className="mb-1 block text-sm font-medium text-foreground">权限模式</label>
                <select
                  value={form.permission_mode}
                  onChange={(e) => update('permission_mode', e.target.value)}
                  className={inputClass}
                >
                  {(settings?.permissionModes ?? []).map((mode) => (
                    <option key={mode} value={mode}>
                      {PERMISSION_LABELS[mode] ?? mode}
                    </option>
                  ))}
                </select>
                <p className="mt-1 text-xs text-muted-foreground">
                  auto 默认自动放行工具调用；需要严格限制时改成 plan 或 default
                </p>
              </div>

              <div>
                <label className="mb-1 block text-sm font-medium text-foreground">最大轮次</label>
                <input
                  type="number"
                  min={0}
                  max={200}
                  value={form.max_turns}
                  onChange={(e) => update('max_turns', Number(e.target.value) || 0)}
                  className={inputClass}
                />
                <p className="mt-1 text-xs text-muted-foreground">0 表示不限制；对应 CLI 的 --max-turns</p>
              </div>

              <div>
                <label className="mb-1 block text-sm font-medium text-foreground">超时（秒）</label>
                <input
                  type="number"
                  min={10}
                  max={3600}
                  value={form.timeout_seconds}
                  onChange={(e) => update('timeout_seconds', Number(e.target.value) || 600)}
                  className={inputClass}
                />
                <p className="mt-1 text-xs text-muted-foreground">单次任务最长运行时间，超时强制终止</p>
              </div>

              <div className="md:col-span-2">
                <label className="mb-1 block text-sm font-medium text-foreground">额外参数</label>
                <textarea
                  value={form.extra_args.join('\n')}
                  onChange={(e) =>
                    update(
                      'extra_args',
                      e.target.value
                        .split(/\r?\n/)
                        .map((line) => line.trim())
                        .filter(Boolean)
                    )
                  }
                  rows={2}
                  placeholder="每行一个 CLI 参数，例如：--allowedTools Read Edit"
                  className={`${inputClass} font-mono`}
                />
              </div>

              <div className="md:col-span-2">
                <label className="flex cursor-pointer items-start gap-2 rounded-lg bg-background p-3 text-sm">
                  <input
                    type="checkbox"
                    checked={autoAccept}
                    onChange={(e) => setAutoAccept(e.target.checked)}
                    className="mt-0.5"
                  />
                  <span>
                    <span className="font-medium text-foreground">运行结束后自动验收</span>
                    <span className="mt-0.5 block text-xs text-muted-foreground">
                      任务跑完自动做客观检查 / LLM 评审，通过后写回链图。默认关闭，建议先观察几次手动验收结果再打开。
                    </span>
                  </span>
                </label>
              </div>
            </div>

            <div className="mt-5 flex flex-wrap items-center gap-3">
              <button
                onClick={() => void save()}
                disabled={saving || loading}
                className="flex items-center gap-2 rounded-lg bg-primary px-5 py-2.5 text-sm font-medium text-primary-foreground transition-all hover:bg-primary/90 disabled:opacity-50"
              >
                <Save className="w-4 h-4" />
                {saving ? '保存中…' : '保存配置'}
              </button>
              <span className="text-xs text-muted-foreground">
                配置保存在 <code className="font-mono">{settings?.configPath}</code>，Cortexia 不保存账号密码或 token
              </span>
            </div>
          </div>

          {settings?.sdk && (
            <div className="neural-card p-6">
              <div className="mb-3 flex flex-wrap items-start justify-between gap-3">
                <div>
                  <div className="flex items-center gap-2">
                    <h2 className="text-lg font-semibold text-foreground">SDK 方式（推荐）</h2>
                    <span
                      className={`rounded-full px-2 py-0.5 text-[11px] ${
                        settings.sdk.installed
                          ? 'bg-[#00ff88]/15 text-[#00ff88]'
                          : 'bg-[#ffb347]/15 text-[#ffb347]'
                      }`}
                    >
                      {settings.sdk.installed
                        ? `已安装${settings.sdk.version ? ` v${settings.sdk.version}` : ''}`
                        : '未安装'}
                    </span>
                  </div>
                  <p className="mt-1 text-sm text-muted-foreground">
                    一个 pip 包即可：<code className="font-mono">pip install {settings.sdk.package}</code>。
                    包自带 headless 二进制，不需要配置 CLI 路径，复用同一份 <code className="font-mono">~/.codebuddy</code> 登录态。
                  </p>
                </div>
                <button
                  onClick={() => void toggleSdk(!settings.sdk?.enabled)}
                  disabled={saving || !settings.sdk.installed}
                  className={`shrink-0 rounded-lg px-3 py-1.5 text-xs font-medium transition-all disabled:opacity-50 ${
                    settings.sdk.enabled
                      ? 'bg-primary text-primary-foreground hover:opacity-90'
                      : 'bg-muted text-muted-foreground hover:bg-primary hover:text-primary-foreground'
                  }`}
                >
                  {settings.sdk.enabled ? '已启用' : '已禁用'}
                </button>
              </div>
              <div className="rounded-lg bg-background p-3 text-xs text-muted-foreground">
                <p>{settings.sdk.installed ? settings.sdk.note : settings.sdk.missingNote}</p>
                <p className="mt-2">
                  SDK 平台在派发时用 <code className="font-mono">platform=&quot;{settings.sdk.agentId}&quot;</code>；
                  原 CLI 平台（<code className="font-mono">codebuddy</code>）保持不变，两者共用同一份登录态。
                </p>
              </div>
            </div>
          )}

          <div className="neural-card p-6">
            <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
              <h2 className="text-lg font-semibold text-foreground">其他平台与适配器</h2>
              <span className="text-xs text-muted-foreground">
                配置规范见 <code className="font-mono">docs/external-agent-spec.md</code>
              </span>
            </div>
            <div className="space-y-2">
              {(settings?.platforms ?? [])
                .filter((platform) => platform.name !== 'codebuddy')
                .map((platform) => (
                  <div key={platform.name} className="flex items-start justify-between gap-4 text-sm">
                    <div>
                      <p className="font-medium text-foreground">
                        {platform.title}
                        {platform.adapter && (
                          <code className="ml-2 font-mono text-[11px] text-muted-foreground">
                            {platform.adapter}
                          </code>
                        )}
                      </p>
                      <p className="mt-0.5 text-xs text-muted-foreground">{platform.note}</p>
                    </div>
                    <span className="shrink-0 rounded-full bg-muted px-2 py-0.5 text-[11px] text-muted-foreground">
                      {platform.headless ? (platform.available ? '可用' : '未找到') : '暂不支持无头派发'}
                    </span>
                  </div>
                ))}
            </div>
            {(settings?.adapters ?? []).length > 0 && (
              <div className="mt-4 border-t border-border pt-3">
                <p className="mb-2 text-xs font-medium text-muted-foreground">
                  已注册适配器（新平台可以配置里引用这些 adapter，不必改代码）
                </p>
                <div className="space-y-1.5">
                  {(settings?.adapters ?? []).map((adapter) => (
                    <div key={adapter.id} className="flex items-start justify-between gap-3 text-xs">
                      <div className="min-w-0">
                        <code className="font-mono text-foreground">{adapter.id}</code>
                        <span className="ml-2 text-muted-foreground">{adapter.description}</span>
                      </div>
                      <span className="shrink-0 rounded bg-muted px-1.5 py-0.5 text-[10px] text-muted-foreground">
                        {adapter.headless ? 'headless' : '仅 GUI'}
                      </span>
                    </div>
                  ))}
                </div>
              </div>
            )}
          </div>
        </div>
      )}
    </div>
  );
}
