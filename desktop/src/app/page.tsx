'use client';

import {
  MessageSquare,
  Network,
  FolderOpen,
  Sparkles,
  Zap,
  GraduationCap,
} from 'lucide-react';
import Link from 'next/link';
import { useApi } from '@/hooks/use-api';
import { AtomLogo } from '@/components/AtomLogo';
import type { OverviewData } from '@/lib/cortexia';

const features = [
  {
    icon: MessageSquare,
    title: '三层会话提取',
    description: '会话结束后自动执行三层沉降：清洁会话记录(L3)→尾链摘要(L2)→云团节点(L1)',
    color: 'text-primary',
    href: '/session',
  },
  {
    icon: Network,
    title: '链式记忆',
    description: '每次会话提取5个专业术语（链首），自动关联历史项目（链尾），构建引力网络',
    color: 'text-[#00ff88]',
    href: '/graph',
  },
  {
    icon: FolderOpen,
    title: '项目工作区',
    description: '查看、新建、打开 workspace/项目 下的本地项目',
    color: 'text-[#ff6b35]',
    href: '/projects',
  },
  {
    icon: Sparkles,
    title: '头脑风暴',
    description: '/build模式解除约束发散思维，退出时自动提取为项目',
    color: 'text-[#ffb347]',
    href: '/session',
  },
  {
    icon: GraduationCap,
    title: '新手教程',
    description: '10 章分步操作手册，从第一次打开到文件读写、脚本执行和命令行进阶',
    color: 'text-[#00d4ff]',
    href: '/tutorial',
  },
];

function fmtDate(iso: string | null | undefined): string {
  if (!iso) return '尚无记录';
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? '尚无记录' : d.toLocaleString('zh-CN');
}

export default function Home() {
  const { data, error, loading } = useApi<OverviewData>('/api/overview');

  const stats = [
    {
      label: '链尾项目',
      value: data ? String(data.chain.tailsCount) : '—',
      color: 'text-[#00ff88]',
    },
    {
      label: '链首关键词',
      value: data ? String(data.chain.headsCount) : '—',
      color: 'text-[#ff6b35]',
    },
    {
      label: '知识笔记',
      value: data ? String(data.knowledge.totalNotes) : '—',
      color: 'text-primary',
    },
    {
      label: '健康度',
      value: data ? `${data.health.score}%` : '—',
      color: 'text-[#ffb347]',
    },
  ];

  return (
    <div className="p-8">
      <div className="mb-8">
        <div className="flex items-center gap-4 mb-6">
          <div className="relative">
            <AtomLogo className="w-16 h-16" />
          </div>
          <div>
            <h1 className="text-4xl font-bold text-foreground mb-2">Cortexia</h1>
            <p className="text-lg text-muted-foreground">个人第二大脑 - 认知伙伴</p>
          </div>
        </div>

        <div className="neural-card p-6 mb-6">
          <p className="text-muted-foreground leading-relaxed">
            一个融合<span className="text-primary font-medium">链式记忆</span>、
            <span className="text-[#00ff88] font-medium">对抗决策</span>、
            <span className="text-[#ff6b35] font-medium">脑手闭环</span>、
            <span className="text-[#ffb347] font-medium">三层会话提取</span>的个人认知伙伴。
          </p>
          <p className="text-muted-foreground mt-4 leading-relaxed">
            核心隐喻：<span className="text-primary font-medium">链图 (Chain Graph)</span> = 情景记忆（会话项目关键词互联），
            <span className="text-[#00ff88] font-medium">三层提取</span> = 海马体（清洁会话→尾链摘要→云团节点），
            <span className="text-[#ff6b35] font-medium">AI</span> = 新皮层（推理、对抗质疑），
            <span className="text-[#ffb347] font-medium">你</span> = 前额叶（决策、方向）。
          </p>
        </div>
      </div>

      <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-6">
        {features.map((feature, index) => (
          <Link key={index} href={feature.href} className="neural-card p-6 group cursor-pointer">
            <div className="flex items-start gap-4 mb-4">
              <div className={`p-3 rounded-lg bg-muted/50 ${feature.color}`}>
                <feature.icon className="w-6 h-6" />
              </div>
              <h3 className="text-lg font-semibold text-foreground group-hover:text-primary transition-colors">
                {feature.title}
              </h3>
            </div>
            <p className="text-muted-foreground leading-relaxed">{feature.description}</p>
            <div className="mt-4 flex items-center gap-2 text-primary opacity-0 group-hover:opacity-100 transition-opacity">
              <Zap className="w-4 h-4" />
              <span className="text-sm font-medium">点击进入</span>
            </div>
          </Link>
        ))}
      </div>

      <div className="mt-8 grid grid-cols-2 lg:grid-cols-4 gap-4">
        {stats.map((stat) => (
          <div key={stat.label} className="neural-card p-4 text-center">
            <p className={`text-2xl font-bold ${stat.color}`}>{stat.value}</p>
            <p className="text-sm text-muted-foreground">{stat.label}</p>
          </div>
        ))}
      </div>

      <div className="mt-6 neural-card p-5">
        {error ? (
          <p className="text-sm text-[#ff4757]">读取 Cortexia 数据失败：{error}</p>
        ) : (
          <div className="flex flex-wrap items-center gap-x-8 gap-y-2 text-sm text-muted-foreground">
            <span>
              数据源 <span className="text-foreground">{loading ? '读取中…' : '本地 .cortexia / project'}</span>
            </span>
            <span>
              链图最近更新 <span className="text-foreground">{fmtDate(data?.lastUpdated)}</span>
            </span>
            <span>
              运行中会话 <span className="text-foreground">{data?.projects.activeSessions ?? '—'}</span>
            </span>
            <span>
              待提取 <span className="text-foreground">{data?.projects.pendingSessions ?? '—'}</span>
            </span>
            <span>
              旧管线待处理 <span className="text-foreground">{data?.projects.oldPending ?? '—'}</span>
            </span>
          </div>
        )}
      </div>
    </div>
  );
}
