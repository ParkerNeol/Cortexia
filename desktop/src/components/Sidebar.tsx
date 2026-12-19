'use client';

import { MessageSquare, History, Network, FolderOpen, Settings, Zap, GraduationCap, PanelLeftClose, PanelLeftOpen, Radio, Brain, Anchor } from 'lucide-react';
import Link from 'next/link';
import { usePathname } from 'next/navigation';
import { cn } from '@/lib/utils';
import { useApi } from '@/hooks/use-api';
import { useSidebar } from '@/lib/sidebar-context';
import { AtomLogo } from '@/components/AtomLogo';
import type { OverviewData } from '@/lib/cortexia';

const navItems = [
  { icon: MessageSquare, label: '会话', href: '/session' },
  { icon: Anchor, label: '锚点', href: '/schedule' },
  { icon: History, label: '历史', href: '/history' },
  { icon: Brain, label: '记忆', href: '/memory' },
  { icon: Network, label: '图谱', href: '/graph' },
  { icon: FolderOpen, label: '项目', href: '/projects' },
  { icon: Radio, label: 'MQTT', href: '/mqtt' },
  { icon: GraduationCap, label: '教程', href: '/tutorial' },
  { icon: Settings, label: '设置', href: '/settings' },
];

export function Sidebar() {
  const pathname = usePathname();
  const { data } = useApi<OverviewData>('/api/overview');
  const { collapsed, toggle } = useSidebar();

  const sessions = data
    ? data.projects.activeSessions + data.projects.pendingSessions
    : null;

  return (
    <div
      className={cn(
        'fixed left-0 top-0 h-screen bg-sidebar border-r border-sidebar-border flex flex-col transition-[width] duration-200',
        collapsed ? 'w-14' : 'w-56'
      )}
    >
      <div
        className={cn('border-b border-sidebar-border', collapsed ? 'px-1 py-1' : 'px-2.5 py-1')}
        style={{ WebkitAppRegion: 'drag' } as React.CSSProperties}
      >
        <div className={cn('flex items-center', collapsed ? 'justify-center' : 'gap-1.5')}>
          {collapsed ? (
            <button
              onClick={toggle}
              title="展开侧边栏"
              style={{ WebkitAppRegion: 'no-drag' } as React.CSSProperties}
              className="rounded-md p-1.5 text-muted-foreground hover:bg-sidebar-accent hover:text-primary"
            >
              <PanelLeftOpen className="w-4 h-4" />
            </button>
          ) : (
            <>
              <div className="relative shrink-0">
                <AtomLogo className="w-6 h-6" />
              </div>
              <div className="min-w-0 flex-1">
                <h1 className="text-base font-bold leading-tight text-sidebar-foreground">Cortexia</h1>
                <p className="truncate text-[11px] leading-tight text-muted-foreground">
                  本机全权限
                </p>
              </div>
              <button
                onClick={toggle}
                title="折叠侧边栏"
                style={{ WebkitAppRegion: 'no-drag' } as React.CSSProperties}
                className="shrink-0 rounded-md p-1 text-muted-foreground hover:bg-sidebar-accent hover:text-primary"
              >
                <PanelLeftClose className="w-3.5 h-3.5" />
              </button>
            </>
          )}
        </div>
      </div>

      <nav className={cn('flex-1 overflow-y-auto space-y-1', collapsed ? 'px-1.5 py-2' : 'px-2 py-3')}>
        {navItems.map((item) => {
          const isActive = pathname === item.href || pathname.startsWith(item.href + '/');
          return (
            <Link
              key={item.href}
              href={item.href}
              title={collapsed ? item.label : undefined}
              className={cn(
                'flex items-center rounded-lg transition-colors',
                collapsed ? 'justify-center px-0 py-2.5' : 'gap-3 px-3 py-2',
                'border border-transparent hover:border-primary hover:bg-sidebar-accent',
                isActive && 'bg-primary text-primary-foreground border-primary'
              )}
            >
              <item.icon className="w-5 h-5 shrink-0" />
              {!collapsed && <span className="text-sm font-medium">{item.label}</span>}
            </Link>
          );
        })}
      </nav>

      {collapsed ? (
        <div className="border-t border-sidebar-border py-2">
          <div
            title={`链图${data ? (data.chain.tailsCount > 0 ? '活跃' : '空') : '…'} · 链尾 ${data?.chain.tailsCount ?? '—'} · 会话 ${sessions ?? '—'} · 笔记 ${data?.knowledge.totalNotes ?? '—'}`}
            className="flex justify-center"
          >
            <Zap className="w-4 h-4 text-primary" />
          </div>
        </div>
      ) : (
        <div className="border-t border-sidebar-border px-3 py-2.5">
          <div className="space-y-1.5">
            <div className="flex items-center gap-2">
              <Zap className="w-3.5 h-3.5 text-primary" />
              <span className="text-xs text-muted-foreground">链图状态</span>
              <span className="ml-auto text-xs font-medium text-primary">
                {data ? (data.chain.tailsCount > 0 ? '活跃' : '空') : '…'}
              </span>
            </div>
            <div className="flex items-center justify-between text-xs">
              <span className="text-muted-foreground">链尾项目</span>
              <span className="font-medium">{data?.chain.tailsCount ?? '—'}</span>
            </div>
            <div className="flex items-center justify-between text-xs">
              <span className="text-muted-foreground">会话日志</span>
              <span className="font-medium">{sessions ?? '—'}</span>
            </div>
            <div className="flex items-center justify-between text-xs">
              <span className="text-muted-foreground">知识笔记</span>
              <span className="font-medium">{data?.knowledge.totalNotes ?? '—'}</span>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
