'use client';

import { Activity, AlertTriangle, CheckCircle2, Zap, RefreshCw, Network } from 'lucide-react';
import { useApi } from '@/hooks/use-api';
import type { HealthData, HealthStatus } from '@/lib/cortexia';

const statusConfig: Record<
  HealthStatus,
  {
    icon: typeof CheckCircle2;
    color: string;
    bg: string;
    border: string;
    label: string;
  }
> = {
  healthy: {
    icon: CheckCircle2,
    color: 'text-[#00ff88]',
    bg: 'bg-[#00ff88]/10',
    border: 'border-[#00ff88]',
    label: '健康',
  },
  warning: {
    icon: AlertTriangle,
    color: 'text-[#ffb347]',
    bg: 'bg-[#ffb347]/10',
    border: 'border-[#ffb347]',
    label: '警告',
  },
  error: {
    icon: AlertTriangle,
    color: 'text-[#ff4757]',
    bg: 'bg-[#ff4757]/10',
    border: 'border-[#ff4757]',
    label: '异常',
  },
};

function fmtDate(iso: string): string {
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? '未知' : d.toLocaleString('zh-CN');
}

export default function HealthPage() {
  const { data, error, loading, reload } = useApi<HealthData>('/api/health');
  const score = data?.score ?? 0;
  const scoreColor = score >= 80 ? 'text-[#00ff88]' : score >= 50 ? 'text-[#ffb347]' : 'text-[#ff4757]';

  return (
    <div className="p-8">
      <div className="mb-6 flex items-center justify-between">
        <div className="flex items-center gap-4">
          <Activity className={`w-8 h-8 text-primary ${loading ? 'animate-pulse' : ''}`} />
          <div>
            <h1 className="text-2xl font-bold text-foreground">健康检查</h1>
            <p className="text-sm text-muted-foreground">
              基于本地链图与文件状态推导，不调用 LLM
            </p>
          </div>
        </div>

        <button
          onClick={() => void reload()}
          disabled={loading}
          className="flex items-center gap-2 px-4 py-2 rounded-lg bg-primary text-primary-foreground hover:bg-primary/90 transition-all disabled:opacity-50"
        >
          <RefreshCw className={`w-4 h-4 ${loading ? 'animate-spin' : ''}`} />
          <span className="font-medium">{loading ? '检查中…' : '重新检查'}</span>
        </button>
      </div>

      {error && (
        <div className="neural-card p-4 mb-4 border-[#ff4757]">
          <p className="text-sm text-[#ff4757]">健康检查失败：{error}</p>
        </div>
      )}

      <div className="mb-6 neural-card p-6">
        <div className="flex items-center justify-between mb-4">
          <div className="flex items-center gap-3">
            <Network className="w-6 h-6 text-primary" />
            <h2 className="text-xl font-semibold text-foreground">整体健康度</h2>
          </div>
          <div className={`text-4xl font-bold ${scoreColor}`}>{data ? `${score}%` : '—'}</div>
        </div>

        <div className="flex items-center justify-center mb-4">
          <div className="relative w-32 h-32">
            <svg className="w-32 h-32 transform -rotate-90">
              <circle
                cx="64"
                cy="64"
                r="56"
                stroke="currentColor"
                strokeWidth="8"
                fill="transparent"
                className="text-muted"
              />
              <circle
                cx="64"
                cy="64"
                r="56"
                stroke="currentColor"
                strokeWidth="8"
                fill="transparent"
                strokeDasharray={`${2 * Math.PI * 56}`}
                strokeDashoffset={`${2 * Math.PI * 56 * (1 - score / 100)}`}
                className={scoreColor}
              />
            </svg>
            <div className="absolute inset-0 flex items-center justify-center">
              <Activity className={`w-12 h-12 ${scoreColor}`} />
            </div>
          </div>
        </div>

        <div className="grid grid-cols-3 gap-4">
          <div className="text-center">
            <p className="text-xl font-bold text-[#00ff88]">{data?.counts.healthy ?? '—'}</p>
            <p className="text-sm text-muted-foreground">健康项</p>
          </div>
          <div className="text-center">
            <p className="text-xl font-bold text-[#ffb347]">{data?.counts.warning ?? '—'}</p>
            <p className="text-sm text-muted-foreground">警告项</p>
          </div>
          <div className="text-center">
            <p className="text-xl font-bold text-[#ff4757]">{data?.counts.error ?? '—'}</p>
            <p className="text-sm text-muted-foreground">异常项</p>
          </div>
        </div>
      </div>

      <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-6">
        {(data?.checks ?? []).map((check) => {
          const config = statusConfig[check.status];
          const Icon = config.icon;
          return (
            <div
              key={check.id}
              className={`neural-card p-6 ${config.border} border-2 ${config.bg}`}
            >
              <div className="flex items-start justify-between mb-3">
                <div className="flex items-center gap-2">
                  <Icon className={`w-5 h-5 ${config.color}`} />
                  <span className={`text-sm font-medium ${config.color}`}>{config.label}</span>
                </div>
              </div>

              <h3 className="text-lg font-semibold text-foreground mb-2">{check.name}</h3>
              <p className="text-sm text-muted-foreground mb-4">{check.description}</p>

              <div className="flex items-start gap-2">
                <Zap className="w-4 h-4 text-primary shrink-0 mt-0.5" />
                <span className="text-sm text-muted-foreground">{check.details}</span>
              </div>
            </div>
          );
        })}
      </div>

      <div className="mt-8 flex items-center justify-center gap-2 text-sm text-muted-foreground">
        <Zap className="w-4 h-4 text-primary" />
        <span>检查时间: {data ? fmtDate(data.generatedAt) : '—'}</span>
      </div>
    </div>
  );
}
