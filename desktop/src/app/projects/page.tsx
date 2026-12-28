'use client';

import {
  ChevronDown,
  ChevronRight,
  ExternalLink,
  FolderOpen,
  Pencil,
  Plus,
  RefreshCw,
  Sparkles,
  Trash2,
} from 'lucide-react';
import { useEffect, useMemo, useState, type FormEvent } from 'react';
import { useRouter } from 'next/navigation';
import { useApi } from '@/hooks/use-api';
import { desktop } from '@/lib/runtime';
import type { SparkSaved } from '@/lib/spark';

interface WorkspaceProject {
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
}

interface WorkspaceProjectsData {
  projects: WorkspaceProject[];
}

export default function ProjectsPage() {
  const router = useRouter();
  const { data, error, loading, reload } = useApi<WorkspaceProjectsData>(
    '/api/workspace-projects'
  );
  const [name, setName] = useState('');
  const [description, setDescription] = useState('');
  const [creating, setCreating] = useState(false);
  const [busy, setBusy] = useState<string | null>(null);
  const [renaming, setRenaming] = useState<string | null>(null);
  const [renameDraft, setRenameDraft] = useState('');
  const [openReadme, setOpenReadme] = useState<Set<string>>(new Set());
  const [message, setMessage] = useState<{ text: string; error?: boolean } | null>(null);
  const [savedSparks, setSavedSparks] = useState<SparkSaved[]>([]);
  const [openSparks, setOpenSparks] = useState<Set<string>>(new Set());
  const [sparkBusy, setSparkBusy] = useState<string | null>(null);

  const loadSparks = async () => {
    try {
      const res = await fetch('/api/spark', { cache: 'no-store' });
      if (!res.ok) return;
      const json = (await res.json()) as { saved?: SparkSaved[] };
      setSavedSparks(Array.isArray(json.saved) ? json.saved : []);
    } catch {
      // 忽略
    }
  };

  useEffect(() => {
    void loadSparks();
  }, []);

  function toggleSpark(saveId: string) {
    setOpenSparks((current) => {
      const next = new Set(current);
      if (next.has(saveId)) next.delete(saveId);
      else next.add(saveId);
      return next;
    });
  }

  async function removeSpark(spark: SparkSaved) {
    setSparkBusy(spark.save_id);
    try {
      const res = await fetch('/api/spark', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ action: 'unsave', ref: spark.save_id }),
      });
      if (res.ok) setSavedSparks((prev) => prev.filter((s) => s.save_id !== spark.save_id));
    } finally {
      setSparkBusy(null);
    }
  }

  const projects = data?.projects ?? [];
  const totals = useMemo(
    () => ({
      count: projects.length,
      files: projects.reduce((sum, project) => sum + project.fileCount, 0),
    }),
    [projects]
  );

  function toggleReadme(key: string) {
    setOpenReadme((current) => {
      const next = new Set(current);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  }

  async function post(method: 'POST' | 'PATCH', body: Record<string, unknown>) {
    const res = await fetch('/api/workspace-projects', {
      method,
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    const json = (await res.json()) as { error?: string };
    if (!res.ok) throw new Error(json.error ?? `请求失败 (${res.status})`);
    return json;
  }

  async function createProject(event: FormEvent) {
    event.preventDefault();
    if (!name.trim()) {
      setMessage({ text: '项目名不能为空', error: true });
      return;
    }
    setCreating(true);
    setMessage(null);
    try {
      await post('POST', { name, description });
      setMessage({ text: `已创建「${name.trim()}」` });
      setName('');
      setDescription('');
      await reload();
    } catch (err) {
      setMessage({ text: err instanceof Error ? err.message : String(err), error: true });
    } finally {
      setCreating(false);
    }
  }

  async function openProject(project: WorkspaceProject) {
    const bridge = desktop();
    if (!bridge) {
      setMessage({ text: '打开文件夹需要在 Desktop 客户端里使用', error: true });
      return;
    }
    const result = await bridge.openPath(project.path);
    if (!result.ok) setMessage({ text: result.error ?? '打开失败', error: true });
  }

  async function revealProject(project: WorkspaceProject) {
    const bridge = desktop();
    if (!bridge) {
      setMessage({ text: '定位文件夹需要在 Desktop 客户端里使用', error: true });
      return;
    }
    await bridge.showInFolder(project.path);
  }

  async function renameProject(project: WorkspaceProject) {
    const newName = renameDraft.trim();
    if (!newName || newName === project.name) {
      setRenaming(null);
      return;
    }
    setBusy(project.name);
    setMessage(null);
    try {
      await post('PATCH', { action: 'rename', name: project.name, newName });
      setOpenReadme(new Set());
      setRenaming(null);
      setMessage({ text: `已重命名为「${newName}」` });
      await reload();
    } catch (err) {
      setMessage({ text: err instanceof Error ? err.message : String(err), error: true });
    } finally {
      setBusy(null);
    }
  }

  async function deleteProject(project: WorkspaceProject) {
    if (
      !window.confirm(
        `删除项目「${project.title}」？\n\n${project.relPath}\n整个文件夹会被删除，不能恢复。`
      )
    ) {
      return;
    }
    setBusy(project.name);
    setMessage(null);
    try {
      await post('PATCH', { action: 'delete', name: project.name });
      setOpenReadme((current) => {
        const next = new Set(current);
        next.delete(project.name);
        return next;
      });
      setMessage({ text: `已删除「${project.title}」` });
      await reload();
    } catch (err) {
      setMessage({ text: err instanceof Error ? err.message : String(err), error: true });
    } finally {
      setBusy(null);
    }
  }

  return (
    <div className="p-8">
      <div className="mb-6 flex flex-wrap items-center justify-between gap-4">
        <div className="flex items-center gap-4">
          <FolderOpen className={`h-8 w-8 text-[#ffb347] ${loading ? 'animate-pulse' : ''}`} />
          <div>
            <h1 className="text-2xl font-bold text-foreground">项目</h1>
            <p className="text-sm text-muted-foreground">
              workspace/项目 下的本地项目，可以新建、查看 README、用系统打开
            </p>
          </div>
        </div>
        <div className="flex items-center gap-3">
          <span className="text-xs text-muted-foreground">
            {totals.count} 个项目 · {totals.files} 个文件
          </span>
          <button
            onClick={() => {
              void reload();
              void loadSparks();
            }}
            disabled={loading}
            className="flex items-center gap-2 rounded-lg bg-muted px-4 py-2 text-muted-foreground transition-all hover:bg-primary hover:text-primary-foreground disabled:opacity-50"
          >
            <RefreshCw className={`h-4 w-4 ${loading ? 'animate-spin' : ''}`} />
            <span className="font-medium">刷新</span>
          </button>
        </div>
      </div>

      {error && (
        <div className="neural-card mb-4 border-[#ff4757] p-4">
          <p className="text-sm text-[#ff4757]">读取项目失败：{error}</p>
        </div>
      )}

      {message && (
        <div
          className={`mb-4 flex items-center justify-between gap-3 rounded-lg border px-4 py-2.5 text-sm ${
            message.error
              ? 'border-[#ff4757]/40 bg-[#ff4757]/10 text-[#ff4757]'
              : 'border-[#00ff88]/40 bg-[#00ff88]/10 text-[#00ff88]'
          }`}
        >
          <span>{message.text}</span>
          <button onClick={() => setMessage(null)} className="opacity-70 hover:opacity-100">
            ×
          </button>
        </div>
      )}

      <form onSubmit={createProject} className="neural-card no-hover mb-6 p-4">
        <div className="mb-3 flex items-center gap-2">
          <Plus className="h-4 w-4 text-primary" />
          <h2 className="text-sm font-semibold text-foreground">新建项目</h2>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <input
            value={name}
            onChange={(event) => setName(event.target.value)}
            placeholder="项目名，例如：自迭代孵化器"
            className="min-w-[200px] flex-1 rounded-lg border border-border bg-background px-3 py-2 text-sm text-foreground placeholder:text-muted-foreground/60 focus:border-primary focus:outline-none"
          />
          <input
            value={description}
            onChange={(event) => setDescription(event.target.value)}
            placeholder="一句话描述（可选）"
            className="min-w-[240px] flex-[2] rounded-lg border border-border bg-background px-3 py-2 text-sm text-foreground placeholder:text-muted-foreground/60 focus:border-primary focus:outline-none"
          />
          <button
            type="submit"
            disabled={creating || !name.trim()}
            className="rounded-lg bg-primary px-4 py-2 text-sm font-medium text-primary-foreground transition-all hover:bg-primary/90 disabled:opacity-50"
          >
            {creating ? '创建中…' : '创建'}
          </button>
        </div>
      </form>

      <section className="neural-card no-hover mb-6 p-4">
        <div className="mb-3 flex items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <Sparkles className="h-4 w-4 text-primary" />
            <h2 className="text-sm font-semibold text-foreground">火花专区</h2>
            <span className="text-[11px] text-muted-foreground">
              {savedSparks.length} 条 · 会话页点「火花」或说「把这个火花存进火花专区」收藏
            </span>
          </div>
        </div>
        {savedSparks.length === 0 ? (
          <p className="py-4 text-center text-sm text-muted-foreground">
            还没有收藏的火花。会话页收到火花推送后点「火花」，或者直接说「把这个火花存进火花专区」。
          </p>
        ) : (
          <div className="grid grid-cols-1 gap-3 xl:grid-cols-2">
            {savedSparks.map((spark) => {
              const expanded = openSparks.has(spark.save_id);
              return (
                <div
                  key={spark.save_id}
                  className="rounded-xl border border-primary/30 bg-primary/5 p-4"
                >
                  <div className="flex items-start justify-between gap-2">
                    <div className="min-w-0">
                      <div className="flex items-center gap-2">
                        <Sparkles className="h-4 w-4 shrink-0 text-primary" />
                        <h3 className="truncate text-sm font-semibold text-foreground">
                          {spark.title || '未命名火花'}
                        </h3>
                      </div>
                      <p className="mt-1 text-[11px] text-muted-foreground">
                        {spark.direction_name || spark.direction || '未分方向'}
                        {typeof spark.composite === 'number' ? ` · 综合 ${spark.composite}` : ''}
                        {spark.saved_at
                          ? ` · ${new Date(spark.saved_at).toLocaleString('zh-CN', { hour12: false })}`
                          : ''}
                      </p>
                    </div>
                    <button
                      onClick={() => void removeSpark(spark)}
                      disabled={sparkBusy === spark.save_id}
                      className="flex shrink-0 items-center gap-1 rounded-md border border-[#ff4757]/40 px-2 py-1 text-[11px] text-[#ff4757] hover:bg-[#ff4757]/10 disabled:opacity-50"
                    >
                      <Trash2 className="h-3 w-3" />
                      移除
                    </button>
                  </div>
                  {spark.one_liner && (
                    <p className="mt-2 text-sm text-foreground">{spark.one_liner}</p>
                  )}
                  {spark.note && (
                    <p className="mt-1 text-xs text-primary">备注：{spark.note}</p>
                  )}
                  {expanded && (
                    <div className="mt-3 space-y-2 rounded-lg border border-border/50 bg-background/40 p-3 text-xs leading-relaxed text-foreground">
                      {spark.pitch && (
                        <p>
                          <span className="text-muted-foreground">机制：</span>
                          {spark.pitch}
                        </p>
                      )}
                      {spark.demo && (
                        <p>
                          <span className="text-muted-foreground">最小 demo：</span>
                          {spark.demo}
                        </p>
                      )}
                      {spark.why_wow && (
                        <p>
                          <span className="text-muted-foreground">亮眼点：</span>
                          {spark.why_wow}
                        </p>
                      )}
                      {spark.critic && (
                        <p>
                          <span className="text-muted-foreground">最容易翻车：</span>
                          {spark.critic}
                        </p>
                      )}
                    </div>
                  )}
                  <button
                    onClick={() => toggleSpark(spark.save_id)}
                    className="mt-2 flex items-center gap-1 text-[11px] text-muted-foreground hover:text-foreground"
                  >
                    {expanded ? (
                      <ChevronDown className="h-3 w-3" />
                    ) : (
                      <ChevronRight className="h-3 w-3" />
                    )}
                    {expanded ? '收起详情' : '展开详情'}
                  </button>
                </div>
              );
            })}
          </div>
        )}
      </section>

      {loading && !data ? (
        <p className="py-10 text-center text-sm text-muted-foreground">读取项目中…</p>
      ) : projects.length === 0 ? (
        <div className="neural-card no-hover p-12 text-center">
          <FolderOpen className="mx-auto mb-3 h-12 w-12 text-muted-foreground/40" />
          <p className="text-sm text-muted-foreground">
            workspace/项目 下还没有项目。上面新建一个，或者在会话里说「新建项目，名字叫…」。
          </p>
        </div>
      ) : (
        <div className="grid grid-cols-1 gap-4 xl:grid-cols-2">
          {projects.map((project) => {
            const expanded = openReadme.has(project.name);
            const href = `/projects/${encodeURIComponent(project.name)}`;
            return (
              <div
                key={project.path}
                role="link"
                tabIndex={0}
                onClick={() => router.push(href)}
                onKeyDown={(event) => {
                  if (event.target !== event.currentTarget) return;
                  if (event.key === 'Enter') router.push(href);
                }}
                className="neural-card no-hover cursor-pointer p-5 transition-colors hover:border-primary/40"
              >
                <div className="flex items-start justify-between gap-3">
                  <div className="min-w-0">
                    <div className="flex items-center gap-2">
                      <FolderOpen className="h-4 w-4 shrink-0 text-[#ffb347]" />
                      <h3 className="truncate text-base font-semibold text-foreground">
                        {project.title}
                      </h3>
                    </div>
                    <p className="mt-1 truncate font-mono text-[11px] text-muted-foreground">
                      {project.relPath}
                    </p>
                  </div>
                  <div className="flex shrink-0 items-center gap-2">
                    <span className="rounded bg-muted px-2 py-0.5 text-[11px] text-muted-foreground">
                      {project.fileCount} 个文件
                    </span>
                    <ChevronRight className="h-4 w-4 text-muted-foreground" />
                  </div>
                </div>

                <p className="mt-2 line-clamp-2 text-sm text-muted-foreground">
                  {project.description ||
                    (project.hasReadme ? 'README 没有简介' : '还没有 README')}
                </p>
                <div className="mt-2 flex flex-wrap items-center gap-2 text-[11px] text-muted-foreground">
                  <span>
                    {project.updatedAt
                      ? new Date(project.updatedAt).toLocaleString('zh-CN', { hour12: false })
                      : '未知时间'}
                  </span>
                  {!project.hasReadme && <span className="text-[#ffb347]">缺少 README</span>}
                </div>

                <div className="mt-4 flex flex-wrap gap-2">
                  <button
                    onClick={(event) => {
                      event.stopPropagation();
                      void openProject(project);
                    }}
                    className="flex items-center gap-1.5 rounded-md bg-primary/15 px-2.5 py-1.5 text-xs text-primary hover:bg-primary hover:text-primary-foreground"
                  >
                    <ExternalLink className="h-3.5 w-3.5" />
                    打开
                  </button>
                  <button
                    onClick={(event) => {
                      event.stopPropagation();
                      void revealProject(project);
                    }}
                    className="flex items-center gap-1.5 rounded-md border border-border px-2.5 py-1.5 text-xs text-muted-foreground hover:text-foreground"
                  >
                    <FolderOpen className="h-3.5 w-3.5" />
                    定位
                  </button>
                  <button
                    onClick={(event) => {
                      event.stopPropagation();
                      toggleReadme(project.name);
                    }}
                    className="flex items-center gap-1.5 rounded-md border border-border px-2.5 py-1.5 text-xs text-muted-foreground hover:text-foreground"
                  >
                    {expanded ? (
                      <ChevronDown className="h-3.5 w-3.5" />
                    ) : (
                      <ChevronRight className="h-3.5 w-3.5" />
                    )}
                    {expanded ? '收起 README' : '查看 README'}
                  </button>
                  <button
                    onClick={(event) => {
                      event.stopPropagation();
                      setRenaming(project.name);
                      setRenameDraft(project.name);
                      setMessage(null);
                    }}
                    disabled={busy === project.name}
                    className="flex items-center gap-1.5 rounded-md border border-border px-2.5 py-1.5 text-xs text-muted-foreground hover:text-foreground disabled:opacity-50"
                  >
                    <Pencil className="h-3.5 w-3.5" />
                    重命名
                  </button>
                  <button
                    onClick={(event) => {
                      event.stopPropagation();
                      void deleteProject(project);
                    }}
                    disabled={busy === project.name}
                    className="flex items-center gap-1.5 rounded-md border border-[#ff4757]/40 px-2.5 py-1.5 text-xs text-[#ff4757] hover:bg-[#ff4757]/10 disabled:opacity-50"
                  >
                    <Trash2 className="h-3.5 w-3.5" />
                    删除
                  </button>
                </div>

                {renaming === project.name && (
                  <div
                    onClick={(event) => event.stopPropagation()}
                    className="mt-3 flex flex-wrap items-center gap-2 rounded-lg border border-primary/30 bg-primary/5 p-2"
                  >
                    <input
                      autoFocus
                      value={renameDraft}
                      onChange={(event) => setRenameDraft(event.target.value)}
                      onKeyDown={(event) => {
                        if (event.key === 'Enter') void renameProject(project);
                        if (event.key === 'Escape') setRenaming(null);
                      }}
                      className="min-w-[180px] flex-1 rounded-md border border-border bg-background px-2.5 py-1.5 text-sm text-foreground focus:border-primary focus:outline-none"
                    />
                    <button
                      onClick={() => void renameProject(project)}
                      disabled={busy === project.name || !renameDraft.trim()}
                      className="rounded-md bg-primary px-3 py-1.5 text-xs font-medium text-primary-foreground disabled:opacity-50"
                    >
                      保存
                    </button>
                    <button
                      onClick={() => setRenaming(null)}
                      className="rounded-md border border-border px-3 py-1.5 text-xs text-muted-foreground hover:text-foreground"
                    >
                      取消
                    </button>
                  </div>
                )}

                {expanded && (
                  <div
                    onClick={(event) => event.stopPropagation()}
                    className="mt-3 max-h-72 overflow-auto rounded-lg border border-border/50 bg-background/40 p-3"
                  >
                    <pre className="whitespace-pre-wrap font-mono text-xs leading-relaxed text-foreground">
                      {project.readme || '（README 为空）'}
                    </pre>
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
