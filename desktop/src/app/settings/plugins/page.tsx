'use client';

import {
  Puzzle,
  RefreshCw,
  AlertTriangle,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
} from 'lucide-react';
import { useCallback, useEffect, useState } from 'react';
import type { PluginView } from '@/lib/cortexia';
import { Breadcrumbs } from '@/components/Breadcrumbs';

export default function PluginsSettingsPage() {
  const [plugins, setPlugins] = useState<PluginView[]>([]);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState<string | null>(null);
  const [expanded, setExpanded] = useState<string | null>(null);
  const [message, setMessage] = useState<{ type: 'ok' | 'err'; text: string } | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const res = await fetch('/api/plugins', { cache: 'no-store' });
      const data = (await res.json()) as { plugins?: PluginView[]; error?: string };
      if (!res.ok) throw new Error(data.error || '读取插件失败');
      setPlugins(data.plugins ?? []);
    } catch (error) {
      setMessage({
        type: 'err',
        text: error instanceof Error ? error.message : String(error),
      });
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  async function toggle(name: string, enabled: boolean) {
    setBusy(name);
    try {
      const res = await fetch('/api/plugins', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ name, enabled }),
      });
      const data = (await res.json()) as { ok?: boolean; error?: string };
      if (!res.ok || !data.ok) throw new Error(data.error || '操作失败');
      setMessage({ type: 'ok', text: `${enabled ? '已启用' : '已禁用'}插件 ${name}` });
      await load();
    } catch (error) {
      setMessage({
        type: 'err',
        text: error instanceof Error ? error.message : String(error),
      });
    } finally {
      setBusy(null);
    }
  }

  return (
    <div className="p-8">
      <Breadcrumbs items={[{ label: '设置', href: '/settings' }, { label: '插件配置' }]} />

      <div className="mb-6 flex flex-wrap items-center justify-between gap-4">
        <div className="flex items-center gap-4">
          <Puzzle className="w-8 h-8 text-primary" />
          <div>
            <h1 className="text-2xl font-bold text-foreground">插件配置</h1>
            <p className="text-sm text-muted-foreground">
              插件放在 plugins/&lt;name&gt;/plugin.json，能注册新工具给模型调用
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
        <div
          className={`mb-4 flex items-start gap-2 rounded-xl border p-4 ${
            message.type === 'ok'
              ? 'border-[#00ff88] bg-[#00ff88]/10'
              : 'border-[#ff4757] bg-[#ff4757]/10'
          }`}
        >
          {message.type === 'ok' ? (
            <CheckCircle2 className="w-4 h-4 text-[#00ff88] mt-0.5" />
          ) : (
            <AlertTriangle className="w-4 h-4 text-[#ff4757] mt-0.5" />
          )}
          <p
            className={`text-sm ${
              message.type === 'ok' ? 'text-[#00ff88]' : 'text-[#ff4757]'
            }`}
          >
            {message.text}
          </p>
        </div>
      )}

      {plugins.length === 0 && !loading ? (
        <div className="neural-card p-10 text-center">
          <Puzzle className="w-14 h-14 text-primary/20 mx-auto mb-4" />
          <p className="text-muted-foreground">
            没有已安装的插件。把插件放到{' '}
            <code className="font-mono">plugins/&lt;name&gt;/plugin.json</code>。
          </p>
        </div>
      ) : (
        <div className="space-y-3">
          <p className="text-xs text-muted-foreground">
            展开插件可查看工具清单。<span className="text-[#00ff88]">readonly</span> 直接放行，
            <span className="text-muted-foreground">normal</span> 在自动模式下放行，
            <span className="text-[#ff4757]">high</span> 任何模式都要审批。
          </p>
          {plugins.map((plugin) => {
            const isExpanded = expanded === plugin.name;
            const isBusy = busy === plugin.name;
            const broken = Boolean(plugin.error);
            return (
              <div
                key={plugin.name}
                className={`neural-card p-4 ${broken ? 'border-[#ff4757]/50' : ''}`}
              >
                <div className="flex items-start justify-between gap-4">
                  <button
                    onClick={() => setExpanded(isExpanded ? null : plugin.name)}
                    className="flex flex-1 items-start gap-2 text-left"
                  >
                    {isExpanded ? (
                      <ChevronDown className="mt-0.5 h-4 w-4 shrink-0 text-muted-foreground" />
                    ) : (
                      <ChevronRight className="mt-0.5 h-4 w-4 shrink-0 text-muted-foreground" />
                    )}
                    <div className="min-w-0">
                      <div className="flex items-center gap-2">
                        <span className="font-medium text-foreground">{plugin.name}</span>
                        {plugin.version && (
                          <span className="text-xs text-muted-foreground">v{plugin.version}</span>
                        )}
                        <span className="rounded-full bg-muted px-2 py-0.5 text-[10px] text-muted-foreground">
                          {plugin.tools.length} 个工具
                        </span>
                      </div>
                      <p className="mt-0.5 text-sm text-muted-foreground">
                        {plugin.description || '（无描述）'}
                      </p>
                      {broken && (
                        <p className="mt-1 text-xs text-[#ff4757]">{plugin.error}</p>
                      )}
                    </div>
                  </button>

                  <button
                    onClick={() => void toggle(plugin.name, !plugin.enabled)}
                    disabled={isBusy || broken}
                    className={`shrink-0 rounded-lg px-3 py-1.5 text-xs font-medium transition-all disabled:opacity-50 ${
                      plugin.enabled
                        ? 'bg-primary text-primary-foreground hover:opacity-90'
                        : 'bg-muted text-muted-foreground hover:bg-primary hover:text-primary-foreground'
                    }`}
                  >
                    {isBusy ? '…' : plugin.enabled ? '已启用' : '已禁用'}
                  </button>
                </div>

                {isExpanded && plugin.tools.length > 0 && (
                  <div className="mt-3 space-y-1.5 border-t border-border pt-3">
                    {plugin.tools.map((tool) => (
                      <div
                        key={tool.name}
                        className="flex items-start justify-between gap-3 text-xs"
                      >
                        <div className="min-w-0">
                          <span className="font-mono text-foreground">{tool.name}</span>
                          <span className="ml-2 text-muted-foreground">{tool.description}</span>
                        </div>
                        <span
                          className={`shrink-0 rounded px-1.5 py-0.5 text-[10px] ${
                            tool.risk === 'high'
                              ? 'bg-[#ff4757]/15 text-[#ff4757]'
                              : tool.risk === 'readonly'
                                ? 'bg-[#00ff88]/15 text-[#00ff88]'
                                : 'bg-muted text-muted-foreground'
                          }`}
                        >
                          {tool.risk}
                        </span>
                      </div>
                    ))}
                  </div>
                )}
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}
