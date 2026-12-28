'use client';

import { ShieldCheck, RefreshCw, Radar, ScanSearch, AlertTriangle, CheckCircle2, MinusCircle } from 'lucide-react';
import { useCallback, useEffect, useState } from 'react';
import type { LlmDriftStatus, LlmDriftProviderStatus } from '@/lib/cortexia';
import { Breadcrumbs } from '@/components/Breadcrumbs';

const VERDICT_LABEL: Record<string, string> = {
  calibrated: '已建档',
  consistent: '一致',
  drift: '漂移',
  unreachable: '探针失败',
};

function VerdictBadge({ verdict }: { verdict: string | null }) {
  if (!verdict) {
    return (
      <span className="inline-flex items-center gap-1 text-xs text-muted-foreground">
        <MinusCircle className="h-3.5 w-3.5" /> 未检
      </span>
    );
  }
  const label = VERDICT_LABEL[verdict] || verdict;
  if (verdict === 'drift') {
    return (
      <span className="inline-flex items-center gap-1 text-xs font-medium text-destructive">
        <AlertTriangle className="h-3.5 w-3.5" /> {label}
      </span>
    );
  }
  if (verdict === 'consistent' || verdict === 'calibrated') {
    return (
      <span className="inline-flex items-center gap-1 text-xs font-medium text-emerald-400">
        <CheckCircle2 className="h-3.5 w-3.5" /> {label}
      </span>
    );
  }
  return (
    <span className="inline-flex items-center gap-1 text-xs font-medium text-amber-400">
      <AlertTriangle className="h-3.5 w-3.5" /> {label}
    </span>
  );
}

function VerifyLine({ p }: { p: LlmDriftProviderStatus }) {
  const v = p.last_verify;
  if (!v) return null;
  return (
    <p className="mt-1 text-xs text-muted-foreground">
      最近验真：{v.verdict || '-'}
      {v.matched ? ` · 命中 ${v.matched}` : ''}
      {v.at ? ` · ${v.at}` : ''}
    </p>
  );
}

export default function LlmVerifyPanel() {
  const [status, setStatus] = useState<LlmDriftStatus | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState<string>('');
  const [notice, setNotice] = useState('');

  const load = useCallback(async () => {
    setLoading(true);
    setError('');
    try {
      const res = await fetch('/api/settings/llm-drift', { cache: 'no-store' });
      const data = await res.json();
      if (!res.ok) throw new Error(data?.error || '读取状态失败');
      setStatus(data as LlmDriftStatus);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const run = useCallback(
    async (action: 'probe' | 'verify', provider: string) => {
      const key = `${action}:${provider}`;
      setBusy(key);
      setNotice('');
      setError('');
      try {
        const res = await fetch('/api/settings/llm-drift', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ action, provider }),
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data?.error || '操作失败');
        if (action === 'probe') {
          setNotice(
            `${provider} 巡检结果：${data?.verdict || data?.error || '完成'}` +
              (Array.isArray(data?.reasons) && data.reasons.length ? `（${data.reasons.join('；')}）` : '')
          );
        } else {
          setNotice(
            `${provider} 验真结果：${data?.verdict || '-'}` +
              (data?.matched ? ` · 命中 ${data.matched}` : '') +
              (data?.ok === false && data?.error ? `（${data.error}）` : '')
          );
        }
        await load();
      } catch (e) {
        setError(e instanceof Error ? e.message : String(e));
      } finally {
        setBusy('');
      }
    },
    [load]
  );

  return (
    <div className="p-8">
      <Breadcrumbs items={[{ label: '设置', href: '/settings' }, { label: 'LLM 配置', href: '/settings/llm/model' }, { label: '接口验真' }]} />

      <div className="mb-6 flex items-center gap-3">
        <ShieldCheck className="h-7 w-7 text-primary" />
        <div>
          <h1 className="text-xl font-bold text-foreground">接口验真 · 供应商漂移监测</h1>
          <p className="text-sm text-muted-foreground">
            轻量巡检只判「变没变」，一个请求即可、便宜频繁；完整验真慢，但会点名到底变成了谁。
          </p>
        </div>
      </div>

      <div className="mb-4 flex items-center gap-3">
        <button
          onClick={() => void load()}
          disabled={loading}
          className="inline-flex items-center gap-1.5 rounded-md border border-border px-3 py-1.5 text-sm hover:border-primary disabled:opacity-50"
        >
          <RefreshCw className={`h-4 w-4 ${loading ? 'animate-spin' : ''}`} /> 刷新状态
        </button>
        {status && (
          <span className="text-sm text-muted-foreground">
            监测 {status.targets} 个 OpenAI 兼容供应商 · 间隔 {status.interval_hours}h
            {status.drifted.length > 0 && (
              <span className="ml-2 text-destructive">发现漂移 {status.drifted.length} 个：{status.drifted.join('、')}</span>
            )}
          </span>
        )}
      </div>

      {error && (
        <div className="mb-3 rounded-md border border-destructive/40 bg-destructive/10 px-3 py-2 text-sm text-destructive">{error}</div>
      )}
      {notice && (
        <div className="mb-3 rounded-md border border-primary/40 bg-primary/10 px-3 py-2 text-sm text-foreground">{notice}</div>
      )}

      <div className="max-w-4xl space-y-2">
        {(status?.providers || []).map((p) => {
          const probing = busy === `probe:${p.name}`;
          const verifying = busy === `verify:${p.name}`;
          return (
            <div key={p.name} className="neural-card flex items-center gap-4 p-4">
              <div className="min-w-0 flex-1">
                <div className="flex items-center gap-2">
                  <span className="font-medium text-foreground">{p.name}</span>
                  <VerdictBadge verdict={p.last_verdict} />
                  {p.drift_count > 0 && (
                    <span className="text-xs text-destructive">漂移 {p.drift_count} 次</span>
                  )}
                </div>
                <p className="mt-1 text-xs text-muted-foreground">
                  基线 {p.baseline_model || '-'} · 当前识别 {p.last_model_guess || '-'} · 最近巡检 {p.last_probe_at || '-'}
                </p>
                {p.last_reasons.length > 0 && (
                  <p className="mt-0.5 text-xs text-muted-foreground">{p.last_reasons.join('；')}</p>
                )}
                <VerifyLine p={p} />
              </div>
              <div className="flex shrink-0 flex-col gap-1.5">
                <button
                  onClick={() => void run('probe', p.name)}
                  disabled={!!busy}
                  className="inline-flex items-center gap-1.5 rounded-md border border-border px-3 py-1.5 text-xs hover:border-primary disabled:opacity-50"
                >
                  <Radar className={`h-3.5 w-3.5 ${probing ? 'animate-pulse' : ''}`} />
                  {probing ? '巡检中…' : '轻量巡检'}
                </button>
                <button
                  onClick={() => void run('verify', p.name)}
                  disabled={!!busy}
                  className="inline-flex items-center gap-1.5 rounded-md border border-border px-3 py-1.5 text-xs hover:border-primary disabled:opacity-50"
                >
                  <ScanSearch className={`h-3.5 w-3.5 ${verifying ? 'animate-pulse' : ''}`} />
                  {verifying ? '验真中…(可数分钟)' : '完整验真'}
                </button>
              </div>
            </div>
          );
        })}
        {!loading && status && status.providers.length === 0 && (
          <p className="text-sm text-muted-foreground">没有可监测的 OpenAI 兼容供应商。</p>
        )}
      </div>
    </div>
  );
}
