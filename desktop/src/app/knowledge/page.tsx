'use client';

import {
  BookOpen,
  Search,
  FileText,
  Network,
  Sparkles,
  Folder,
  FolderInput,
  Loader2,
  RefreshCw,
  Upload,
} from 'lucide-react';
import { useCallback, useMemo, useState } from 'react';
import { useApi } from '@/hooks/use-api';
import { IngestJobs, useIngestJobs } from '@/hooks/use-ingest-jobs';
import { useUpload } from '@/hooks/use-upload';
import type { ExtractionJob } from '@/components/extraction-panel';
import type { IngestData, KnowledgeData, KnowledgeItem } from '@/lib/cortexia';
import { desktop } from '@/lib/runtime';

function isEssay(item: KnowledgeItem): boolean {
  const parts = item.dir.replace(/\\/g, '/').split('/').filter(Boolean);
  return parts[parts.length - 1] === '随笔';
}

function fmtSize(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
}

function fmtDate(iso: string): string {
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? '' : d.toLocaleString('zh-CN', { hour12: false });
}

export default function KnowledgePage() {
  const { data, error, loading, reload } = useApi<KnowledgeData>('/api/knowledge?limit=1200');
  const ingest = useApi<IngestData>('/api/knowledge/ingest');
  const [searchTerm, setSearchTerm] = useState('');
  const [visible, setVisible] = useState(24);
  const [backend, setBackend] = useState('');
  const [starting, setStarting] = useState<string | null>(null);
  const [notice, setNotice] = useState<{ text: string; error?: boolean } | null>(null);

  const ingestReload = ingest.reload;
  const onIngestFinished = useCallback(
    (job: ExtractionJob) => {
      if (job.status === 'done') {
        setNotice({ text: `「${job.label}」摄入完成，笔记已入库并挂进链图` });
      } else {
        setNotice({ text: `「${job.label}」摄入失败：${job.error ?? '未知错误'}`, error: true });
      }
      void reload();
      void ingestReload();
    },
    [reload, ingestReload]
  );

  const { jobs, start, dismiss } = useIngestJobs(onIngestFinished);
  const uploader = useUpload('/api/knowledge/upload');

  /** Desktop：选本机文件直接复制进 待处理/，大文件不用走浏览器上传 */
  async function importLocalFiles() {
    const bridge = desktop();
    if (!bridge) return;
    setNotice(null);
    try {
      const picked = await bridge.openFiles({
        title: '选择知识文件',
        filters: [{ name: '知识文件', extensions: ['md', 'txt', 'pdf', 'docx'] }],
      });
      if (picked.canceled || picked.paths.length === 0) return;
      const res = await fetch('/api/knowledge/import-local', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ paths: picked.paths }),
      });
      const json = (await res.json()) as { files?: { name: string }[]; error?: string };
      if (!res.ok) throw new Error(json.error ?? `导入失败 (${res.status})`);
      const files = json.files ?? [];
      setNotice({ text: `已导入 ${files.length} 个文件到 待处理/：${files.map((f) => f.name).join('、')}` });
      void ingest.reload();
    } catch (err) {
      setNotice({ text: err instanceof Error ? err.message : String(err), error: true });
    }
  }

  async function uploadFiles() {
    setNotice(null);
    try {
      const saved = await uploader.pickAndUpload('.md,.txt,.pdf,.docx');
      if (saved.length === 0) return;
      setNotice({
        text: `已上传 ${saved.length} 个文件到 待处理/：${saved.map((f) => f.name).join('、')}`,
      });
      void ingest.reload();
    } catch (err) {
      setNotice({ text: err instanceof Error ? err.message : String(err), error: true });
    }
  }

  async function ingestFile(file: { path: string; name: string; structured: boolean }) {
    setStarting(file.path);
    setNotice(null);
    try {
      await start({ path: file.path, backend: backend || undefined });
      setNotice({
        text: file.structured
          ? `「${file.name}」已有 frontmatter，直接归入知识库`
          : `已开始摄入「${file.name}」，可以切到其他页面，摄入不会中断`,
      });
    } catch (err) {
      setNotice({ text: err instanceof Error ? err.message : String(err), error: true });
    } finally {
      setStarting(null);
    }
  }

  async function ingestAll() {
    const files = ingest.data?.files ?? [];
    if (files.length === 0) return;
    if (!window.confirm(`把 待处理/ 里的 ${files.length} 个文件依次摄入？会调用 LLM，可能耗时较长。`)) return;
    for (const file of files) {
      await ingestFile(file);
    }
  }

  const filtered = useMemo(() => {
    const items = data?.items ?? [];
    const term = searchTerm.trim().toLowerCase();
    if (!term) return items;
    return items.filter((item) =>
      [item.title, item.dir, item.summary, ...item.concepts, ...item.tags]
        .join(' ')
        .toLowerCase()
        .includes(term)
    );
  }, [data, searchTerm]);

  const essays = useMemo(() => filtered.filter(isEssay), [filtered]);
  const notes = useMemo(() => filtered.filter((item) => !isEssay(item)), [filtered]);
  const shown = notes.slice(0, visible);

  return (
    <div className="p-8">
      <div className="mb-6 flex items-center justify-between">
        <div className="flex items-center gap-4">
          <BookOpen className="w-8 h-8 text-primary" />
          <div>
            <h1 className="text-2xl font-bold text-foreground">知识管理</h1>
            <p className="text-sm text-muted-foreground">
              读取 .cortexia/note_abstracts.json 与 知识/ 目录
            </p>
          </div>
        </div>
      </div>

      <div className="mb-6 neural-card p-4">
        <div className="flex items-center gap-4">
          <Search className="w-5 h-5 text-muted-foreground" />
          <input
            type="text"
            value={searchTerm}
            onChange={(e) => {
              setSearchTerm(e.target.value);
              setVisible(24);
            }}
            placeholder="搜索笔记（标题、摘要、概念、目录）..."
            className="flex-1 bg-background border-2 border-border rounded-lg px-4 py-2 text-foreground focus:border-primary focus:outline-none"
          />
          <span className="text-sm text-muted-foreground whitespace-nowrap">
            {loading ? '读取中…' : `${filtered.length} 条`}
          </span>
        </div>
      </div>

      {error && (
        <div className="neural-card p-4 mb-4 border-[#ff4757]">
          <p className="text-sm text-[#ff4757]">读取知识库失败：{error}</p>
        </div>
      )}

      <div className="mb-6 grid grid-cols-1 md:grid-cols-3 gap-4">
        <div className="neural-card p-4 text-center">
          <p className="text-2xl font-bold text-primary">{data?.totalNotes ?? '—'}</p>
          <p className="text-sm text-muted-foreground">Markdown 笔记</p>
        </div>
        <div className="neural-card p-4 text-center">
          <p className="text-2xl font-bold text-[#00ff88]">{data?.abstractCount ?? '—'}</p>
          <p className="text-sm text-muted-foreground">摘要条目</p>
        </div>
        <div className="neural-card p-4 text-center">
          <p className="text-2xl font-bold text-[#ff6b35]">{data?.byDir.length ?? '—'}</p>
          <p className="text-sm text-muted-foreground">知识目录</p>
        </div>
      </div>

      {data && data.byDir.length > 0 && (
        <div className="mb-6 neural-card p-4">
          <p className="text-xs text-muted-foreground mb-3">按目录分布（前 12）</p>
          <div className="flex flex-wrap gap-2">
            {data.byDir.slice(0, 12).map((entry) => (
              <span
                key={entry.dir}
                className="px-2 py-1 rounded bg-primary/10 text-primary text-xs"
              >
                {entry.dir} · {entry.count}
              </span>
            ))}
          </div>
        </div>
      )}

      {essays.length > 0 && (
        <section className="mb-8">
          <div className="mb-4 flex items-center gap-3">
            <Sparkles className="h-6 w-6 text-[#f472b6]" />
            <h2 className="text-xl font-semibold text-foreground">随笔</h2>
            <span className="text-sm text-muted-foreground">
              {essays.length} 条 · 灵光一现，status: 待验证
            </span>
          </div>
          <div className="grid grid-cols-1 gap-6 md:grid-cols-2">
            {essays.map((item) => (
              <div
                key={item.path}
                className="neural-card border-l-2 border-[#f472b6] p-6"
              >
                <div className="mb-3 flex items-start justify-between gap-4">
                  <div className="flex min-w-0 items-center gap-3">
                    <Folder className="h-5 w-5 shrink-0 text-[#f472b6]" />
                    <span className="truncate text-sm text-muted-foreground">
                      {item.dir}
                    </span>
                  </div>
                  <span className="shrink-0 text-xs text-muted-foreground">
                    {item.hasAbstract ? '已摘要' : '仅索引'}
                  </span>
                </div>
                <h3 className="mb-3 text-lg font-semibold text-foreground">
                  {item.title}
                </h3>
                <p className="mb-4 text-sm text-muted-foreground">
                  {item.summary ||
                    '还没生成摘要，原文已挂在链图上；20:30 后会提醒久未推进的想法。'}
                </p>
                <div className="flex items-center gap-2 text-xs text-muted-foreground">
                  <Network className="h-3 w-3 text-[#f472b6]" />
                  <span className="truncate">{item.path}</span>
                </div>
              </div>
            ))}
          </div>
        </section>
      )}

      <div className="grid grid-cols-1 md:grid-cols-2 gap-6">
        {shown.map((item) => (
          <div key={item.path} className="neural-card p-6 group">
            <div className="flex items-start justify-between mb-4 gap-4">
              <div className="flex items-center gap-3 min-w-0">
                <Folder className="w-5 h-5 text-[#ffb347] shrink-0" />
                <span className="text-sm text-muted-foreground truncate">{item.dir}</span>
              </div>
              <span className="text-xs text-muted-foreground shrink-0">
                {item.hasAbstract ? '已摘要' : '仅索引'}
              </span>
            </div>

            <h3 className="text-lg font-semibold text-foreground mb-3 group-hover:text-primary transition-colors">
              {item.title}
            </h3>

            {item.summary && (
              <p className="text-sm text-muted-foreground mb-4 line-clamp-3">{item.summary}</p>
            )}

            {item.concepts.length > 0 && (
              <div className="mb-3">
                <p className="text-xs text-muted-foreground mb-2">概念：</p>
                <div className="flex flex-wrap gap-2">
                  {item.concepts.slice(0, 6).map((concept) => (
                    <span
                      key={concept}
                      className="px-2 py-1 rounded bg-primary/10 text-primary text-sm"
                    >
                      {concept}
                    </span>
                  ))}
                </div>
              </div>
            )}

            <div className="flex items-center gap-2 text-xs text-muted-foreground">
              <Network className="w-3 h-3 text-[#00ff88]" />
              <span className="truncate">{item.path}</span>
            </div>
          </div>
        ))}
      </div>

      {!loading && filtered.length === 0 && (
        <div className="neural-card p-12 text-center text-muted-foreground">
          没有匹配的笔记
        </div>
      )}

      {visible < notes.length && (
        <div className="mt-6 flex justify-center">
          <button
            onClick={() => setVisible((v) => v + 24)}
            className="px-6 py-3 rounded-lg bg-muted text-muted-foreground hover:bg-primary hover:text-primary-foreground transition-all"
          >
            加载更多（剩余 {notes.length - visible} 条）
          </button>
        </div>
      )}

      <div className="mt-8 neural-card p-6">
        <div className="flex flex-wrap items-center gap-3 mb-2">
          <FileText className="w-6 h-6 text-primary" />
          <h2 className="text-xl font-semibold text-foreground">知识摄入</h2>
          <span className="text-xs text-muted-foreground">
            读取 {ingest.data?.pendingDir ?? '待处理/'} 目录，走 python cortexia-ai.py ingest 管线
          </span>
          <button
            onClick={() => {
              void ingest.reload();
              void reload();
            }}
            className="ml-auto flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-muted text-muted-foreground hover:text-foreground text-xs"
          >
            <RefreshCw className={`w-3.5 h-3.5 ${ingest.loading ? 'animate-spin' : ''}`} />
            刷新
          </button>
        </div>
        <p className="text-sm text-muted-foreground mb-4">
          直接上传或把 .md / .txt / .pdf / .docx 放进 待处理/ 目录，这里会列出来。摄入时 LLM 把文件拆成知识原子写进
          知识/，自动挂进链图并更新摘要缓存；已有 frontmatter 的 .md 直接归库，不调 LLM。
        </p>

        <div className="mb-4 flex flex-wrap items-center gap-3">
          <label className="text-sm text-muted-foreground">使用后端</label>
          <select
            value={backend}
            onChange={(e) => setBackend(e.target.value)}
            className="bg-background border-2 border-border rounded-lg px-3 py-1.5 text-sm text-foreground focus:border-primary focus:outline-none"
          >
            <option value="">自动（按 tier 失败切换）</option>
            {(ingest.data?.backends ?? []).map((b) => (
              <option key={b.name} value={b.name}>
                {b.name} · {b.tier} · {b.model || '默认模型'}
              </option>
            ))}
          </select>
          {(ingest.data?.files.length ?? 0) > 1 && (
            <button
              onClick={() => void ingestAll()}
              disabled={starting !== null}
              className="flex items-center gap-2 px-4 py-1.5 rounded-lg bg-primary text-primary-foreground text-sm font-medium disabled:opacity-50"
            >
              <Upload className="w-4 h-4" />
              全部摄入（{ingest.data?.files.length}）
            </button>
          )}
          <span className="text-xs text-muted-foreground">
            已处理 {ingest.data?.processedCount ?? 0} 个文件
          </span>
        </div>

        {notice && (
          <div
            className={`mb-4 rounded-lg px-3 py-2 text-sm ${
              notice.error ? 'bg-[#ff4757]/10 text-[#ff4757]' : 'bg-[#00ff88]/10 text-[#00ff88]'
            }`}
          >
            {notice.text}
          </div>
        )}

        <IngestJobs jobs={jobs} onDismiss={(id) => void dismiss(id)} />

        {ingest.error && (
          <p className="text-sm text-[#ff4757] mb-3">读取待处理目录失败：{ingest.error}</p>
        )}

        {(ingest.data?.files.length ?? 0) === 0 ? (
          <div className="rounded-lg border border-dashed border-border p-8 text-center text-sm text-muted-foreground">
            待处理/ 目录为空。把要摄入的知识文件放进去，点「刷新」就会出现在这里。
          </div>
        ) : (
          <div className="space-y-2">
            {ingest.data!.files.map((file) => {
              const busy = starting === file.path;
              return (
                <div
                  key={file.path}
                  className="flex flex-wrap items-center gap-3 rounded-lg bg-black/20 px-4 py-3"
                >
                  <FolderInput className="w-4 h-4 text-[#00d4ff] shrink-0" />
                  <div className="min-w-0 flex-1">
                    <p className="truncate text-sm text-foreground">{file.name}</p>
                    <p className="text-xs text-muted-foreground">
                      {file.ext.toUpperCase()} · {fmtSize(file.size)} · {fmtDate(file.modifiedAt)}
                      {file.structured && <span className="ml-2 text-[#00ff88]">已有 frontmatter</span>}
                    </p>
                  </div>
                  <button
                    onClick={() => void ingestFile(file)}
                    disabled={starting !== null}
                    className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-primary/15 text-primary text-xs font-medium hover:bg-primary hover:text-primary-foreground disabled:opacity-50"
                  >
                    {busy ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Sparkles className="w-3.5 h-3.5" />}
                    {busy ? '启动中…' : file.structured ? '归入知识库' : '摄入'}
                  </button>
                </div>
              );
            })}
          </div>
        )}

        <div className="mt-6 flex flex-wrap items-center gap-4">
          <button
            onClick={() => void uploadFiles()}
            disabled={uploader.uploading}
            className="flex items-center gap-2 px-4 py-2 rounded-lg bg-primary/15 text-primary hover:bg-primary hover:text-primary-foreground transition-all disabled:opacity-50"
          >
            {uploader.uploading ? <Loader2 className="w-4 h-4 animate-spin" /> : <Upload className="w-4 h-4" />}
            <span className="font-medium">{uploader.uploading ? '上传中…' : '上传文件'}</span>
          </button>
          {uploader.input}
          <button
            onClick={() => void importLocalFiles()}
            className="flex items-center gap-2 px-4 py-2 rounded-lg border border-border text-foreground hover:border-primary hover:text-primary transition-all"
          >
            <FolderInput className="w-4 h-4" />
            <span className="font-medium">导入本机文件</span>
          </button>
          <button
            disabled
            className="flex items-center gap-2 px-4 py-2 rounded-lg bg-muted text-muted-foreground opacity-50 cursor-not-allowed"
          >
            <Network className="w-4 h-4" />
            <span className="font-medium">从 URL 导入</span>
          </button>
          <button
            disabled
            className="flex items-center gap-2 px-4 py-2 rounded-lg bg-muted text-muted-foreground opacity-50 cursor-not-allowed"
          >
            <Sparkles className="w-4 h-4" />
            <span className="font-medium">手动录入</span>
          </button>
        </div>
      </div>
    </div>
  );
}
