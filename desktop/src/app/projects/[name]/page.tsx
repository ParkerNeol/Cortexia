'use client';

import {
  ArrowLeft,
  ChevronDown,
  ChevronRight,
  ExternalLink,
  FileText,
  Folder,
  FolderOpen,
  RefreshCw,
} from 'lucide-react';
import { useParams, useRouter } from 'next/navigation';
import { useEffect, useMemo, useState } from 'react';
import { Breadcrumbs } from '@/components/Breadcrumbs';
import { useApi } from '@/hooks/use-api';
import { desktop } from '@/lib/runtime';

interface ProjectTreeNode {
  name: string;
  type: 'dir' | 'file';
  relPath: string;
  path: string;
  size: number;
  children?: ProjectTreeNode[];
}

interface ProjectDetail {
  project: {
    name: string;
    title: string;
    description: string;
    path: string;
    relPath: string;
    readmePath: string;
    hasReadme: boolean;
    fileCount: number;
    updatedAt: string;
    readme: string;
  };
  tree: ProjectTreeNode[];
}

function fmtSize(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
}

function TreeNode({
  node,
  depth,
  expanded,
  onToggle,
  onOpen,
}: {
  node: ProjectTreeNode;
  depth: number;
  expanded: Set<string>;
  onToggle: (relPath: string) => void;
  onOpen: (target: string) => void;
}) {
  const isDir = node.type === 'dir';
  const open = isDir && expanded.has(node.relPath);
  const Icon = isDir ? (open ? FolderOpen : Folder) : FileText;
  return (
    <div>
      <div
        className="group flex items-center gap-1.5 rounded px-2 py-1 hover:bg-muted/50"
        style={{ paddingLeft: depth * 16 + 8 }}
      >
        {isDir ? (
          <button
            onClick={() => onToggle(node.relPath)}
            className="flex h-4 w-4 shrink-0 items-center justify-center text-muted-foreground hover:text-foreground"
          >
            {open ? (
              <ChevronDown className="h-3.5 w-3.5" />
            ) : (
              <ChevronRight className="h-3.5 w-3.5" />
            )}
          </button>
        ) : (
          <span className="h-4 w-4 shrink-0" />
        )}
        <Icon
          className={`h-4 w-4 shrink-0 ${isDir ? 'text-[#ffb347]' : 'text-muted-foreground'}`}
        />
        <button
          onClick={() => (isDir ? onToggle(node.relPath) : onOpen(node.path))}
          className="min-w-0 flex-1 truncate text-left font-mono text-sm text-foreground hover:text-primary"
        >
          {node.name}
        </button>
        <span className="shrink-0 font-mono text-[11px] text-muted-foreground">
          {isDir ? `${node.children?.length ?? 0} 项` : fmtSize(node.size)}
        </span>
        <button
          onClick={() => onOpen(node.path)}
          title="用系统默认程序打开"
          className="shrink-0 rounded p-0.5 text-muted-foreground opacity-0 transition-opacity hover:text-primary group-hover:opacity-100"
        >
          <ExternalLink className="h-3.5 w-3.5" />
        </button>
      </div>
      {isDir &&
        open &&
        (node.children ?? []).map((child) => (
          <TreeNode
            key={child.relPath}
            node={child}
            depth={depth + 1}
            expanded={expanded}
            onToggle={onToggle}
            onOpen={onOpen}
          />
        ))}
    </div>
  );
}

export default function ProjectDetailPage() {
  const router = useRouter();
  const params = useParams<{ name: string }>();
  const rawName = Array.isArray(params.name) ? params.name[0] : params.name;
  let name = rawName ?? '';
  try {
    // useParams 给的是编码过的段；名字里本来带 % 时解码会失败，保留原值
    name = decodeURIComponent(name);
  } catch {
    /* 保留原值 */
  }
  const { data, error, loading, reload } = useApi<ProjectDetail>(
    `/api/workspace-projects/${encodeURIComponent(name)}`
  );
  const [expanded, setExpanded] = useState<Set<string>>(new Set());
  const [showReadme, setShowReadme] = useState(false);
  const [message, setMessage] = useState<string | null>(null);

  useEffect(() => {
    if (!data) return;
    setExpanded(
      new Set(
        data.tree
          .filter((node) => node.type === 'dir')
          .map((node) => node.relPath)
      )
    );
  }, [data]);

  const stats = useMemo(() => {
    let files = 0;
    let dirs = 0;
    const walk = (nodes: ProjectTreeNode[]) => {
      for (const node of nodes) {
        if (node.type === 'dir') {
          dirs += 1;
          walk(node.children ?? []);
        } else {
          files += 1;
        }
      }
    };
    if (data) walk(data.tree);
    return { files, dirs };
  }, [data]);

  function toggle(relPath: string) {
    setExpanded((current) => {
      const next = new Set(current);
      if (next.has(relPath)) next.delete(relPath);
      else next.add(relPath);
      return next;
    });
  }

  async function openTarget(target: string) {
    const bridge = desktop();
    if (!bridge) {
      setMessage('打开文件需要在 Desktop 客户端里使用');
      return;
    }
    const result = await bridge.openPath(target);
    if (!result.ok) setMessage(result.error ?? '打开失败');
  }

  async function revealFolder() {
    if (!data) return;
    const bridge = desktop();
    if (!bridge) {
      setMessage('定位文件夹需要在 Desktop 客户端里使用');
      return;
    }
    await bridge.showInFolder(data.project.path);
  }

  return (
    <div className="p-8">
      <Breadcrumbs
        items={[
          { label: '项目', href: '/projects' },
          { label: data?.project.title || name },
        ]}
      />

      <div className="mb-6 flex flex-wrap items-center justify-between gap-4">
        <div className="flex items-center gap-4">
          <button
            onClick={() => router.push('/projects')}
            className="flex h-9 w-9 items-center justify-center rounded-lg border border-border text-muted-foreground hover:text-foreground"
            title="返回项目列表"
          >
            <ArrowLeft className="h-4 w-4" />
          </button>
          <FolderOpen className="h-8 w-8 text-[#ffb347]" />
          <div>
            <h1 className="text-2xl font-bold text-foreground">
              {data?.project.title || name || '项目'}
            </h1>
            <p className="font-mono text-xs text-muted-foreground">
              {data?.project.relPath || ''}
            </p>
          </div>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <button
            onClick={() => void openTarget(data?.project.path ?? '')}
            className="flex items-center gap-1.5 rounded-lg bg-primary px-4 py-2 text-sm font-medium text-primary-foreground hover:bg-primary/90"
          >
            <ExternalLink className="h-4 w-4" />
            打开文件夹
          </button>
          <button
            onClick={() => void revealFolder()}
            className="flex items-center gap-1.5 rounded-lg bg-muted px-4 py-2 text-sm text-muted-foreground hover:text-foreground"
          >
            <FolderOpen className="h-4 w-4" />
            定位
          </button>
          <button
            onClick={() => void reload()}
            disabled={loading}
            className="flex items-center gap-1.5 rounded-lg bg-muted px-4 py-2 text-sm text-muted-foreground hover:text-foreground disabled:opacity-50"
          >
            <RefreshCw className={`h-4 w-4 ${loading ? 'animate-spin' : ''}`} />
            刷新
          </button>
        </div>
      </div>

      {message && (
        <div className="mb-4 rounded-lg border border-[#ff4757]/40 bg-[#ff4757]/10 px-4 py-2.5 text-sm text-[#ff4757]">
          {message}
        </div>
      )}

      {error && (
        <div className="neural-card mb-4 border-[#ff4757] p-4">
          <p className="text-sm text-[#ff4757]">读取项目失败：{error}</p>
        </div>
      )}

      {data && (
        <div className="mb-4 grid grid-cols-3 gap-4">
          <div className="neural-card no-hover p-4">
            <p className="text-2xl font-bold text-primary">{stats.files}</p>
            <p className="text-xs text-muted-foreground">文件</p>
          </div>
          <div className="neural-card no-hover p-4">
            <p className="text-2xl font-bold text-[#ffb347]">{stats.dirs}</p>
            <p className="text-xs text-muted-foreground">文件夹</p>
          </div>
          <div className="neural-card no-hover p-4">
            <p className="text-2xl font-bold text-[#00ff88]">
              {data.project.hasReadme ? '有' : '无'}
            </p>
            <p className="text-xs text-muted-foreground">README</p>
          </div>
        </div>
      )}

      {loading && !data ? (
        <p className="py-10 text-center text-sm text-muted-foreground">读取目录中…</p>
      ) : data ? (
        <>
          <div className="neural-card no-hover p-4">
            <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
              <h2 className="text-sm font-semibold text-foreground">目录</h2>
              <div className="flex items-center gap-3">
                <span className="text-[11px] text-muted-foreground">
                  点击文件用系统默认程序打开
                </span>
                <button
                  onClick={() => setShowReadme((value) => !value)}
                  className="text-xs text-muted-foreground underline-offset-2 hover:text-primary hover:underline"
                >
                  {showReadme ? '收起 README' : '查看 README'}
                </button>
              </div>
            </div>
            <div className="max-h-[65vh] overflow-auto rounded-lg border border-border/50 bg-background/40 p-1">
              {data.tree.length === 0 ? (
                <p className="p-4 text-center text-sm text-muted-foreground">空目录</p>
              ) : (
                data.tree.map((node) => (
                  <TreeNode
                    key={node.relPath}
                    node={node}
                    depth={0}
                    expanded={expanded}
                    onToggle={toggle}
                    onOpen={(target) => void openTarget(target)}
                  />
                ))
              )}
            </div>
          </div>

          {showReadme && (
            <div className="neural-card no-hover mt-4 p-4">
              <pre className="whitespace-pre-wrap font-mono text-xs leading-relaxed text-foreground">
                {data.project.readme || '（没有 README）'}
              </pre>
            </div>
          )}
        </>
      ) : null}
    </div>
  );
}
