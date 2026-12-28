'use client';

import Link from 'next/link';
import { Settings, Server, Puzzle, FolderTree, ChevronRight, Bot, KeyRound, Cpu, ShieldCheck } from 'lucide-react';

interface Category {
  href: string;
  title: string;
  description: string;
  icon: typeof Server;
}

const CATEGORIES: Category[] = [
  {
    href: '/settings/llm/model',
    title: 'LLM 配置',
    description: '供应商、模型映射、调度参数',
    icon: Server,
  },
  {
    href: '/settings/llm/verify',
    title: '接口验真',
    description: '主动监测 LLM 供应商是否被换模型/降级/套壳，按需完整验真',
    icon: ShieldCheck,
  },
  {
    href: '/settings/plugins',
    title: '插件配置',
    description: '管理插件与工具，启用或禁用',
    icon: Puzzle,
  },
  {
    href: '/settings/apis',
    title: 'API 与插件配置',
    description: '高德、企业微信、立创商城、硬件 MQTT、嘉立创 EDA、学术搜索的密钥与地址',
    icon: KeyRound,
  },
  {
    href: '/settings/agents',
    title: '外部智能体',
    description: '配置其他智能体的 CLI / SDK（WorkBuddy 等），让 Cortexia 派发任务并监督验收',
    icon: Bot,
  },
  {
    href: '/settings/worker',
    title: '空闲后台工作者',
    description: '空闲时自主搜索、阅读并整理研究笔记，审阅待确认草稿与预算',
    icon: Cpu,
  },
  {
    href: '/settings/system',
    title: '系统信息',
    description: '项目路径、配置位置与用户偏好',
    icon: FolderTree,
  },
];

export default function SettingsPage() {
  return (
    <div className="p-8">
      <div className="mb-8 flex items-center gap-4">
        <Settings className="w-8 h-8 text-primary" />
        <div>
          <h1 className="text-2xl font-bold text-foreground">设置</h1>
          <p className="text-sm text-muted-foreground">选择一个分类进行配置</p>
        </div>
      </div>

      <div className="max-w-3xl space-y-3">
        {CATEGORIES.map((category) => {
          const Icon = category.icon;
          return (
            <Link
              key={category.href}
              href={category.href}
              className="neural-card flex items-center gap-4 p-5 transition-all hover:border-primary"
            >
              <div className="flex h-11 w-11 shrink-0 items-center justify-center rounded-lg bg-primary/10">
                <Icon className="h-5 w-5 text-primary" />
              </div>
              <div className="min-w-0 flex-1">
                <p className="font-medium text-foreground">{category.title}</p>
                <p className="text-sm text-muted-foreground">{category.description}</p>
              </div>
              <ChevronRight className="h-5 w-5 shrink-0 text-muted-foreground" />
            </Link>
          );
        })}
      </div>
    </div>
  );
}
