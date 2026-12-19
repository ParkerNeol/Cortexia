'use client';

import { FolderTree } from 'lucide-react';
import { useEffect, useState } from 'react';
import type { SettingsData } from '@/lib/cortexia';
import { desktop } from '@/lib/runtime';
import { Breadcrumbs } from '@/components/Breadcrumbs';

export default function SystemSettingsPage() {
  const [system, setSystem] = useState<SettingsData | null>(null);

  useEffect(() => {
    void (async () => {
      try {
        const res = await fetch('/api/settings', { cache: 'no-store' });
        if (res.ok) setSystem((await res.json()) as SettingsData);
      } catch {
        // 读取失败保持空态
      }
    })();
  }, []);

  return (
    <div className="p-8">
      <Breadcrumbs items={[{ label: '设置', href: '/settings' }, { label: '系统信息' }]} />

      <div className="mb-6 flex items-center gap-4">
        <FolderTree className="w-8 h-8 text-primary" />
        <div>
          <h1 className="text-2xl font-bold text-foreground">系统信息</h1>
          <p className="text-sm text-muted-foreground">项目路径、配置位置与用户偏好</p>
        </div>
      </div>

      <div className="neural-card p-6">
        <div className="space-y-3">
          <div className="flex items-center justify-between gap-6">
            <span className="text-sm text-muted-foreground">项目根目录</span>
            <span className="flex items-center gap-3">
              <span className="break-all text-right font-mono text-sm text-foreground">
                {system?.root ?? '—'}
              </span>
              {system?.root && (
                <button
                  onClick={() => void desktop()?.openPath(system.root)}
                  className="flex shrink-0 items-center gap-1 rounded-lg border border-border px-2 py-1 text-xs text-foreground hover:border-primary hover:text-primary"
                >
                  <FolderTree className="h-3.5 w-3.5" />
                  打开
                </button>
              )}
            </span>
          </div>
          <div className="flex items-center justify-between gap-6">
            <span className="text-sm text-muted-foreground">主配置</span>
            <span className="font-mono text-sm text-foreground">
              {system?.configPath ?? '—'}
            </span>
          </div>
          <div className="flex items-center justify-between gap-6">
            <span className="text-sm text-muted-foreground">链图</span>
            <span className="font-mono text-sm text-foreground">
              {system?.chainPath ?? '—'}
            </span>
          </div>
          <div className="flex items-center justify-between gap-6">
            <span className="text-sm text-muted-foreground">项目产物</span>
            <span className="font-mono text-sm text-foreground">
              {system?.projectPath ?? '—'}
            </span>
          </div>
          <div className="flex items-center justify-between gap-6">
            <span className="text-sm text-muted-foreground">版本</span>
            <span className="text-sm font-medium text-foreground">
              v{system?.version ?? '—'}
            </span>
          </div>
        </div>

        <div className="mt-5 border-t border-border pt-4">
          <p className="mb-2 text-sm font-medium text-foreground">用户偏好（摘录）</p>
          <pre className="max-h-60 overflow-auto whitespace-pre-wrap rounded-lg bg-background p-4 text-xs text-muted-foreground">
            {system?.preferences || '（未找到 user_preferences.yml）'}
          </pre>
        </div>
      </div>
    </div>
  );
}
