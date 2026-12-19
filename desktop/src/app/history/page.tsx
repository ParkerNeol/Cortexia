'use client';

import {
  History,
  Search,
  RefreshCw,
  MessageSquare,
  User,
  Bot,
  ChevronRight,
  ChevronDown,
  Link2,
  FileText,
  X,
  Trash2,
  AlertTriangle,
  CheckCircle2,
  Loader2,
  Upload,
  FolderInput,
  MessagesSquare,
  Play,
} from 'lucide-react';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useApi } from '@/hooks/use-api';
import type {
  ChatLog,
  ConversationFile,
  HistoryData,
  HistorySession,
  HistoryTurn,
} from '@/lib/cortexia';
import { ExtractionPanel, type ExtractionJob } from '@/components/extraction-panel';
import { useUpload } from '@/hooks/use-upload';
import { desktop } from '@/lib/runtime';

function fmtDate(iso: string | null): string {
  if (!iso) return '未知时间';
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? '未知时间' : d.toLocaleString('zh-CN');
}

function fmtSize(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
}

function preview(session: HistorySession): string {
  const firstUser = session.turns.find((t) => t.role === 'user');
  return firstUser?.content ?? session.turns[0]?.content ?? '';
}

function matchesLog(log: ChatLog, q: string): boolean {
  if (!q) return true;
  if (log.name.toLowerCase().includes(q)) return true;
  if (log.title.toLowerCase().includes(q)) return true;
  return log.turns.some((t) => t.content.toLowerCase().includes(q));
}

function matches(session: HistorySession, q: string): boolean {
  if (!q) return true;
  if (session.title.toLowerCase().includes(q)) return true;
  if (session.description.toLowerCase().includes(q)) return true;
  if (session.project.toLowerCase().includes(q)) return true;
  return session.turns.some((t) => t.content.toLowerCase().includes(q));
}

function matchesConversation(file: ConversationFile, q: string): boolean {
  return !q || file.name.toLowerCase().includes(q);
}

/** 第三方记录导入后的会话 ID：import_<文件名不带扩展名> */
function importSessionId(fileName: string): string {
  return `import_${fileName.replace(/\.md$/i, '')}`;
}

/** 已提取会话是否来自第三方记录（session_ref 指向 第三方会话记录/ 或 ID 是 import_ 开头） */
function isThirdPartySession(session: HistorySession): boolean {
  return (
    session.sessionId.startsWith('import_') ||
    /[\\/]第三方会话记录[\\/]/.test(session.source)
  );
}

type Deleting = { key: string; label: string; tailIds: string[] };

type SectionKey = 'sessions' | 'logs' | 'conversations';

/** 批量选择：每段记录勾选了哪些 key（已提取用 projectDir/sessionId，其余用路径） */
type Selection = Record<SectionKey, Set<string>>;

const EMPTY_SELECTION: Selection = {
  sessions: new Set(),
  logs: new Set(),
  conversations: new Set(),
};

function sessionKey(s: HistorySession): string {
  return `${s.projectDir}/${s.sessionId}`;
}

/** 抽屉里展示的对话：已提取会话、聊天记录或第三方记录 */
interface Viewer {
  key: string;
  badge: string;
  title: string;
  meta: string;
  turns: HistoryTurn[];
  footer?: string;
  /** 有就显示删除按钮 */
  onDelete?: () => void;
}

function TurnList({ turns }: { turns: HistoryTurn[] }) {
  return (
    <div className="flex-1 space-y-4 overflow-auto p-5">
      {turns.map((turn, i) => (
        <div key={i} className={`flex gap-3 ${turn.role === 'user' ? '' : 'flex-row-reverse'}`}>
          <div
            className={`flex h-7 w-7 shrink-0 items-center justify-center rounded-full ${
              turn.role === 'user' ? 'bg-primary/20 text-primary' : 'bg-[#00ff88]/15 text-[#00ff88]'
            }`}
          >
            {turn.role === 'user' ? <User className="h-4 w-4" /> : <Bot className="h-4 w-4" />}
          </div>
          <div
            className={`max-w-[85%] whitespace-pre-wrap rounded-lg p-3 text-sm ${
              turn.role === 'user' ? 'bg-muted text-foreground' : 'bg-primary/10 text-foreground'
            }`}
          >
            {turn.content}
          </div>
        </div>
      ))}
    </div>
  );
}

function SectionHeader({
  icon,
  title,
  meta,
  collapsed,
  onToggle,
  onBatchDelete,
  batchBusy,
  selecting,
  selectedCount,
  totalCount,
  onToggleAll,
  onCancelSelect,
  onConfirmSelect,
}: {
  icon: React.ReactNode;
  title: string;
  meta: string;
  collapsed: boolean;
  onToggle: () => void;
  onBatchDelete: () => void;
  batchBusy: boolean;
  selecting: boolean;
  selectedCount: number;
  totalCount: number;
  onToggleAll: () => void;
  onCancelSelect: () => void;
  onConfirmSelect: () => void;
}) {
  return (
    <div className="mb-3 flex flex-wrap items-center gap-2">
      <button onClick={onToggle} className="flex items-center gap-2 text-left" title="折叠/展开">
        <ChevronDown
          className={`h-4 w-4 text-muted-foreground transition-transform ${collapsed ? '-rotate-90' : ''}`}
        />
        {icon}
        <h2 className="text-lg font-semibold text-foreground">{title}</h2>
      </button>
      <span className="text-xs text-muted-foreground">{meta}</span>
      {selecting ? (
        <div className="ml-auto flex items-center gap-2">
          <button
            onClick={onToggleAll}
            className="rounded-lg bg-muted px-3 py-1.5 text-xs text-muted-foreground hover:text-foreground"
          >
            {selectedCount === totalCount && totalCount > 0 ? '全不选' : '全选'}
          </button>
          <button
            onClick={onCancelSelect}
            className="rounded-lg bg-muted px-3 py-1.5 text-xs text-muted-foreground hover:text-foreground"
          >
            取消
          </button>
          <button
            onClick={onConfirmSelect}
            disabled={selectedCount === 0 || batchBusy}
            className="flex items-center gap-1.5 rounded-lg bg-[#ff4757] px-3 py-1.5 text-xs font-medium text-white hover:opacity-90 disabled:opacity-40"
          >
            <Trash2 className="h-3 w-3" />
            删除选中 {selectedCount}
          </button>
        </div>
      ) : (
        <button
          onClick={onBatchDelete}
          disabled={batchBusy || totalCount === 0}
          className="ml-auto flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs text-muted-foreground transition-all hover:bg-[#ff4757]/15 hover:text-[#ff4757] disabled:opacity-50"
          title="勾选要删除的内容"
        >
          <Trash2 className="h-3 w-3" />
          批量删除
        </button>
      )}
    </div>
  );
}

function CheckBox({
  checked,
  onChange,
  label,
}: {
  checked: boolean;
  onChange: () => void;
  label: string;
}) {
  return (
    <input
      type="checkbox"
      checked={checked}
      onChange={onChange}
      aria-label={label}
      className="mt-1 h-4 w-4 shrink-0 accent-[#ff4757]"
    />
  );
}

export default function HistoryPage() {
  const { data, error, loading, reload } = useApi<HistoryData>('/api/history');
  const [query, setQuery] = useState('');
  const [project, setProject] = useState('');
  const [openId, setOpenId] = useState<string | null>(null);
  const [openLog, setOpenLog] = useState<ChatLog | null>(null);
  const [openConversation, setOpenConversation] = useState<ConversationFile | null>(null);
  const [showAllConversations, setShowAllConversations] = useState(false);
  const [showAllLogs, setShowAllLogs] = useState(false);

  const [collapsed, setCollapsed] = useState<Record<'sessions' | 'logs' | 'conversations', boolean>>({
    sessions: true,
    logs: true,
    conversations: true,
  });

  const [notice, setNotice] = useState<string | null>(null);
  const [noticeError, setNoticeError] = useState(false);
  const conversationUploader = useUpload('/api/sessions/upload');

  // 提取任务跑在 Node 侧，这里只负责轮询和展示
  const [jobs, setJobs] = useState<ExtractionJob[]>([]);
  const [startingKey, setStartingKey] = useState<string | null>(null);
  const jobsRef = useRef<ExtractionJob[]>([]);
  jobsRef.current = jobs;
  const reloadRef = useRef(reload);
  reloadRef.current = reload;
  const doneSeen = useRef<Set<string>>(new Set());

  const [deleting, setDeleting] = useState<Deleting | null>(null);
  const [deleteBusy, setDeleteBusy] = useState(false);
  const [deleteError, setDeleteError] = useState<string | null>(null);

  const [selection, setSelection] = useState<Selection>(EMPTY_SELECTION);
  const [selectingSection, setSelectingSection] = useState<SectionKey | null>(null);
  const [confirmBatch, setConfirmBatch] = useState(false);
  const [batchBusy, setBatchBusy] = useState(false);

  const q = query.trim().toLowerCase();

  // 拉取提取任务列表；有任务刚结束就刷新历史数据
  const refreshJobs = useCallback(async () => {
    try {
      const res = await fetch('/api/sessions/extract', { cache: 'no-store' });
      if (!res.ok) return;
      const json = (await res.json()) as { jobs?: ExtractionJob[] };
      const next = json.jobs ?? [];
      let finished = false;
      for (const job of next) {
        if (job.status === 'running' || doneSeen.current.has(job.id)) continue;
        doneSeen.current.add(job.id);
        finished = true;
        if (job.status === 'done') {
          say(`「${job.label}」提取完成，已归档到历史会话，链图已更新`);
        } else {
          say(`「${job.label}」提取失败：${job.error ?? '未知错误'}`, true);
        }
      }
      setJobs(next);
      if (finished) await reloadRef.current();
    } catch {
      // 轮询失败下次再来
    }
  }, []);

  useEffect(() => {
    void refreshJobs();
    const timer = setInterval(() => {
      if (jobsRef.current.some((j) => j.status === 'running')) void refreshJobs();
    }, 1500);
    return () => clearInterval(timer);
  }, [refreshJobs]);

  async function startExtraction(input: {
    kind: 'chatLog' | 'conversation';
    path: string;
    sessionId: string;
    label: string;
  }) {
    setStartingKey(input.path);
    try {
      const res = await fetch('/api/sessions/extract', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(input),
      });
      const json = (await res.json()) as ExtractionJob & { error?: string };
      if (!res.ok) throw new Error(json.error ?? `启动提取失败 (${res.status})`);
      setJobs((prev) => [json, ...prev.filter((j) => j.id !== json.id)]);
      say(`已开始提取「${input.label}」，可以切到其他页面，提取不会中断`);
    } catch (err) {
      say(err instanceof Error ? err.message : String(err), true);
    } finally {
      setStartingKey(null);
    }
  }

  async function dismissJob(id: string) {
    try {
      await fetch('/api/sessions/extract', {
        method: 'DELETE',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ id }),
      });
      setJobs((prev) => prev.filter((j) => j.id !== id));
    } catch {
      // 忽略
    }
  }

  const sessions = useMemo(
    () => (data?.sessions ?? []).filter((s) => (!project || s.project === project) && matches(s, q)),
    [data, project, q]
  );
  const open = sessions.find((s) => `${s.projectDir}/${s.sessionId}` === openId) ?? null;
  const chatLogs = useMemo(
    () => (data?.chatLogs ?? []).filter((l) => matchesLog(l, q)),
    [data, q]
  );
  const conversations = useMemo(
    () => (data?.conversations ?? []).filter((f) => matchesConversation(f, q)),
    [data, q]
  );

  const viewer: Viewer | null = open
    ? {
        key: `${open.projectDir}/${open.sessionId}`,
        badge: open.project,
        title: open.description,
        meta:
          open.sessionId +
          (open.confidence !== null ? ` · 置信度 ${open.confidence.toFixed(2)}` : '') +
          ` · ${fmtDate(open.createdAt)}`,
        turns: open.turns,
        footer: open.source ? `来源：${open.source}` : undefined,
        onDelete: () => requestDeleteSession(open),
      }
    : openLog
      ? {
          key: openLog.path,
          badge: 'Cortexia 聊天',
          title: openLog.title || openLog.name,
          meta: `${openLog.turns.length} 轮 · ${openLog.chars} 字 · ${fmtDate(openLog.startedAt)}`,
          turns: openLog.turns,
          footer: `文件：${openLog.path}`,
          onDelete: () => void deleteChatLog(openLog),
        }
      : openConversation
        ? {
            key: openConversation.path,
            badge: '第三方会话记录',
            title: openConversation.name,
            meta: `${fmtSize(openConversation.size)} · ${fmtDate(openConversation.modifiedAt)}`,
            turns: [],
            footer: `文件：${openConversation.path}`,
          }
        : null;

  function closeViewer() {
    setOpenId(null);
    setOpenLog(null);
    setOpenConversation(null);
  }

  function say(message: string, isError = false) {
    setNotice(message);
    setNoticeError(isError);
  }

  function toggleSection(key: 'sessions' | 'logs' | 'conversations') {
    setCollapsed((prev) => ({ ...prev, [key]: !prev[key] }));
  }

  async function uploadConversations() {
    try {
      const saved = await conversationUploader.pickAndUpload('.md,.txt');
      if (saved.length === 0) return;
      say(`已上传 ${saved.length} 份会话记录：${saved.map((f) => f.name).join('、')}，可以点「导入并提取」了`);
      await reloadRef.current();
    } catch (err) {
      say(err instanceof Error ? err.message : String(err), true);
    }
  }

  /** Desktop：选本机会话记录直接复制进 第三方会话记录/ */
  async function importLocalConversations() {
    const bridge = desktop();
    if (!bridge) return;
    try {
      const picked = await bridge.openFiles({
        title: '选择会话记录',
        filters: [{ name: '会话记录', extensions: ['md', 'txt'] }],
      });
      if (picked.canceled || picked.paths.length === 0) return;
      const res = await fetch('/api/sessions/import-local', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ paths: picked.paths }),
      });
      const json = (await res.json()) as { files?: { name: string }[]; error?: string };
      if (!res.ok) throw new Error(json.error ?? `导入失败 (${res.status})`);
      const files = json.files ?? [];
      say(`已导入 ${files.length} 份会话记录：${files.map((f) => f.name).join('、')}，可以点「导入并提取」了`);
      await reloadRef.current();
    } catch (err) {
      say(err instanceof Error ? err.message : String(err), true);
    }
  }

  async function importConversation(file: ConversationFile) {
    if (
      !window.confirm(
        `把「${file.name}」导入并做三层提取？会调用 LLM，可能耗时几分钟，完成后写入链图。`
      )
    ) {
      return;
    }
    await startExtraction({
      kind: 'conversation',
      path: file.path,
      sessionId: importSessionId(file.name),
      label: file.name,
    });
  }

  async function extractChatLog(log: ChatLog) {
    if (
      !window.confirm(
        `对聊天记录「${log.title || log.name}」做三层提取？会调用 LLM，可能耗时 1-3 分钟。`
      )
    ) {
      return;
    }
    await startExtraction({
      kind: 'chatLog',
      path: log.path,
      sessionId: log.name.replace(/\.log$/i, ''),
      label: log.title || log.name,
    });
  }

  async function deleteChatLog(log: ChatLog) {
    if (!window.confirm(`删除聊天记录「${log.title || log.name}」？删除后无法恢复。`)) return;
    try {
      const res = await fetch('/api/history', {
        method: 'DELETE',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ logPath: log.path }),
      });
      const json = (await res.json()) as { error?: string };
      if (!res.ok) throw new Error(json.error ?? `删除失败 (${res.status})`);
      say(`已删除聊天记录「${log.title || log.name}」`);
      closeViewer();
      await reload();
    } catch (err) {
      say(err instanceof Error ? err.message : String(err), true);
    }
  }

  function requestDeleteSession(session: HistorySession) {
    setDeleteError(null);
    setDeleting({
      key: `${session.projectDir}/${session.sessionId}`,
      label: session.title || session.description || session.sessionId,
      tailIds: session.tailIds,
    });
  }

  async function doDelete(target: Deleting) {
    setDeleteBusy(true);
    setDeleteError(null);
    try {
      const res = await fetch('/api/history', {
        method: 'DELETE',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          projectDir: target.key.split('/')[0],
          sessionId: target.key.split('/').slice(1).join('/'),
          tailIds: target.tailIds,
        }),
      });
      const json = (await res.json()) as {
        removedFiles?: string[];
        removedTails?: string[];
        prunedHeads?: number;
        error?: string;
      };
      if (!res.ok) throw new Error(json.error ?? `删除失败 (${res.status})`);
      const files = json.removedFiles?.length ?? 0;
      const tails = json.removedTails?.length ?? 0;
      say(
        `已删除「${target.label}」：${files} 个文件` +
          (tails ? `，${tails} 个链尾` : '') +
          (json.prunedHeads ? `，清理 ${json.prunedHeads} 个空链首` : '')
      );
      setDeleting(null);
      if (openId === target.key) closeViewer();
      await reload();
    } catch (err) {
      setDeleteError(err instanceof Error ? err.message : String(err));
    } finally {
      setDeleteBusy(false);
    }
  }

  function toggleSelect(key: SectionKey, id: string) {
    setSelection((prev) => {
      const next = new Set(prev[key]);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return { ...prev, [key]: next };
    });
  }

  function toggleSelectAll(key: SectionKey, ids: string[]) {
    setSelection((prev) => {
      const all = ids.length > 0 && ids.every((id) => prev[key].has(id));
      return { ...prev, [key]: new Set(all ? [] : ids) };
    });
  }

  function startSelect(key: SectionKey) {
    setSelection({ ...EMPTY_SELECTION, [key]: new Set() });
    setSelectingSection(key);
    setCollapsed((prev) => ({ ...prev, [key]: false }));
  }

  function cancelSelect() {
    setSelection(EMPTY_SELECTION);
    setSelectingSection(null);
    setConfirmBatch(false);
  }

  const selectedSessions = sessions.filter((s) => selection.sessions.has(sessionKey(s)));
  const selectedLogs = chatLogs.filter((l) => selection.logs.has(l.path));
  const selectedConversations = conversations.filter((c) => selection.conversations.has(c.path));
  const selectedTotal =
    selectedSessions.length + selectedLogs.length + selectedConversations.length;

  async function doBatchDelete() {
    setBatchBusy(true);
    try {
      const res = await fetch('/api/history', {
        method: 'DELETE',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          batch: {
            sessions: selectedSessions.map((s) => ({
              projectDir: s.projectDir,
              sessionId: s.sessionId,
              tailIds: s.tailIds,
            })),
            logs: selectedLogs.map((l) => l.path),
            conversations: selectedConversations.map((c) => c.path),
          },
        }),
      });
      const json = (await res.json()) as {
        removedFiles?: string[];
        removedTails?: string[];
        prunedHeads?: number;
        errors?: string[];
        error?: string;
      };
      if (!res.ok) throw new Error(json.error ?? `批量删除失败 (${res.status})`);
      const errors = json.errors ?? [];
      say(
        `批量删除完成：${json.removedFiles?.length ?? 0} 个文件` +
          (json.removedTails?.length ? `，${json.removedTails.length} 个链尾` : '') +
          (json.prunedHeads ? `，清理 ${json.prunedHeads} 个空链首` : '') +
          (errors.length ? `；${errors.length} 项失败：${errors.slice(0, 3).join('；')}` : ''),
        errors.length > 0
      );
      cancelSelect();
      closeViewer();
      await reload();
    } catch (err) {
      say(err instanceof Error ? err.message : String(err), true);
    } finally {
      setBatchBusy(false);
    }
  }

  return (
    <div className="p-8">
      <div className="mb-6 flex items-center justify-between">
        <div className="flex items-center gap-4">
          <History className="w-8 h-8 text-primary" />
          <div>
            <h1 className="text-2xl font-bold text-foreground">历史会话</h1>
            <p className="text-sm text-muted-foreground">
              已提取的会话按项目归档；Cortexia 聊天记录可回放和提取；第三方会话记录/ 里的第三方记录可直接导入并提取
            </p>
          </div>
        </div>
        <button
          onClick={() => void reload()}
          disabled={loading}
          className="flex items-center gap-2 px-4 py-2 rounded-lg bg-muted text-muted-foreground hover:bg-primary hover:text-primary-foreground transition-all disabled:opacity-50"
        >
          <RefreshCw className={`w-4 h-4 ${loading ? 'animate-spin' : ''}`} />
          <span className="font-medium">刷新</span>
        </button>
      </div>

      {error && (
        <div className="neural-card p-4 mb-4 border-[#ff4757]">
          <p className="text-sm text-[#ff4757]">读取历史会话失败：{error}</p>
        </div>
      )}

      <div className="mb-6 grid grid-cols-2 md:grid-cols-4 gap-4">
        <div className="neural-card p-4 text-center">
          <p className="text-2xl font-bold text-primary">{data?.sessions.length ?? '—'}</p>
          <p className="text-sm text-muted-foreground">已提取会话</p>
        </div>
        <div className="neural-card p-4 text-center">
          <p className="text-2xl font-bold text-[#ffb347]">{data?.chatLogs.length ?? '—'}</p>
          <p className="text-sm text-muted-foreground">Cortexia 聊天</p>
        </div>
        <div className="neural-card p-4 text-center">
          <p className="text-2xl font-bold text-[#00ff88]">{data?.projects.length ?? '—'}</p>
          <p className="text-sm text-muted-foreground">涉及项目</p>
        </div>
        <div className="neural-card p-4 text-center">
          <p className="text-2xl font-bold text-[#00d4ff]">{data?.totalTurns ?? '—'}</p>
          <p className="text-sm text-muted-foreground">对话轮次</p>
        </div>
      </div>

      <div className="mb-4 flex flex-wrap items-center gap-3">
        <div className="relative min-w-64 flex-1">
          <Search className="absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-muted-foreground" />
          <input
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder="搜索标题、项目或对话内容…"
            className="w-full rounded-lg bg-muted py-2 pl-9 pr-3 text-sm text-foreground outline-none placeholder:text-muted-foreground focus:ring-1 focus:ring-primary"
          />
        </div>
        <select
          value={project}
          onChange={(e) => setProject(e.target.value)}
          className="rounded-lg bg-muted px-3 py-2 text-sm text-foreground outline-none focus:ring-1 focus:ring-primary"
        >
          <option value="">全部项目</option>
          {data?.projects.map((p) => (
            <option key={p} value={p}>
              {p}
            </option>
          ))}
        </select>
      </div>

      {notice && (
        <div
          className={`mb-4 flex items-start gap-2 rounded-lg p-3 text-sm ${
            noticeError ? 'bg-[#ff4757]/10 text-[#ff4757]' : 'bg-[#00ff88]/10 text-[#00ff88]'
          }`}
        >
          {noticeError ? (
            <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" />
          ) : (
            <CheckCircle2 className="mt-0.5 h-4 w-4 shrink-0" />
          )}
          <span className="min-w-0 flex-1 break-words">{notice}</span>
          <button onClick={() => setNotice(null)} aria-label="关闭提示">
            <X className="h-4 w-4 opacity-70 hover:opacity-100" />
          </button>
        </div>
      )}

      <ExtractionPanel jobs={jobs} onDismiss={(id) => void dismissJob(id)} />

      <section className="mb-8">
        <SectionHeader
          icon={<MessagesSquare className="h-4 w-4 text-[#ffb347]" />}
          title="Cortexia 聊天记录"
          meta={`project/_sessions · ${chatLogs.length} 段`}
          collapsed={collapsed.logs}
          onToggle={() => toggleSection('logs')}
          onBatchDelete={() => startSelect('logs')}
          batchBusy={batchBusy}
          selecting={selectingSection === 'logs'}
          selectedCount={selection.logs.size}
          totalCount={chatLogs.length}
          onToggleAll={() => toggleSelectAll('logs', chatLogs.map((l) => l.path))}
          onCancelSelect={cancelSelect}
          onConfirmSelect={() => setConfirmBatch(true)}
        />

        {!collapsed.logs &&
          (!loading && chatLogs.length === 0 ? (
            <div className="neural-card p-6 text-center">
              <p className="text-sm text-muted-foreground">
                还没有聊天记录。在会话页和 Cortexia 聊几句，这里就会出现。
              </p>
            </div>
          ) : (
            <>
              {chatLogs.length > 8 && (
                <button
                  onClick={() => setShowAllLogs((v) => !v)}
                  className="mb-3 text-xs text-muted-foreground hover:text-foreground"
                >
                  {showAllLogs ? '只看最近的 8 段' : `展开全部 ${chatLogs.length} 段`}
                </button>
              )}
              <div className="space-y-3">
                {(showAllLogs ? chatLogs : chatLogs.slice(0, 8)).map((log) => (
                  <div key={log.path} className="neural-card flex items-start gap-3 p-4">
                    {selectingSection === 'logs' && (
                      <CheckBox
                        checked={selection.logs.has(log.path)}
                        onChange={() => toggleSelect('logs', log.path)}
                        label={`选择 ${log.name}`}
                      />
                    )}
                    <button
                      onClick={() => setOpenLog(log)}
                      className="flex min-w-0 flex-1 items-start gap-3 text-left"
                    >
                      <MessagesSquare className="mt-0.5 h-4 w-4 shrink-0 text-[#ffb347]" />
                      <div className="min-w-0 flex-1">
                        <div className="flex flex-wrap items-center gap-2">
                          <span className="text-xs text-muted-foreground">
                            {fmtDate(log.startedAt)}
                          </span>
                          <span className="text-xs text-muted-foreground">
                            {log.turns.length} 轮 · {log.chars} 字 · {fmtSize(log.size)}
                          </span>
                          {log.kind === 'archived' && (
                            <span className="rounded bg-muted px-2 py-0.5 text-xs text-muted-foreground">
                              已归档
                            </span>
                          )}
                          {/^import_/.test(log.name) && (
                            <span className="rounded bg-[#00d4ff]/15 px-2 py-0.5 text-xs text-[#00d4ff]">
                              第三方导入
                            </span>
                          )}
                        </div>
                        <p className="mt-1 line-clamp-2 text-sm text-foreground">
                          {log.title || log.turns.find((t) => t.role === 'user')?.content || log.name}
                        </p>
                        <p className="truncate font-mono text-[11px] text-muted-foreground/70">
                          {log.name}
                        </p>
                      </div>
                      <ChevronRight className="mt-1 h-4 w-4 shrink-0 text-muted-foreground" />
                    </button>
                    <button
                      onClick={() => void extractChatLog(log)}
                      disabled={startingKey !== null || jobs.some((j) => j.status === 'running')}
                      title="对这段聊天做三层提取"
                      className="flex items-center gap-1.5 rounded-lg bg-primary px-3 py-2 text-sm text-primary-foreground transition-all hover:bg-primary/90 disabled:opacity-50"
                    >
                      {startingKey === log.path ? (
                        <Loader2 className="h-4 w-4 animate-spin" />
                      ) : (
                        <Play className="h-4 w-4" />
                      )}
                      <span className="font-medium">
                        {startingKey === log.path ? '启动中…' : '提取'}
                      </span>
                    </button>
                    <button
                      onClick={() => void deleteChatLog(log)}
                      title="删除这段聊天记录"
                      className="rounded-lg p-2 text-muted-foreground transition-all hover:bg-[#ff4757]/15 hover:text-[#ff4757]"
                    >
                      <Trash2 className="h-4 w-4" />
                    </button>
                  </div>
                ))}
              </div>
            </>
          ))}
      </section>

      <section className="mb-8">
        <SectionHeader
          icon={<CheckCircle2 className="h-4 w-4 text-[#00ff88]" />}
          title="已提取"
          meta={`${sessions.length} 条`}
          collapsed={collapsed.sessions}
          onToggle={() => toggleSection('sessions')}
          onBatchDelete={() => startSelect('sessions')}
          batchBusy={batchBusy}
          selecting={selectingSection === 'sessions'}
          selectedCount={selection.sessions.size}
          totalCount={sessions.length}
          onToggleAll={() => toggleSelectAll('sessions', sessions.map(sessionKey))}
          onCancelSelect={cancelSelect}
          onConfirmSelect={() => setConfirmBatch(true)}
        />

        {!collapsed.sessions &&
          (!loading && sessions.length === 0 ? (
            <div className="neural-card p-8 text-center">
              <MessageSquare className="mx-auto mb-3 h-8 w-8 text-muted-foreground" />
              <p className="text-sm text-muted-foreground">
                {data && data.sessions.length === 0
                  ? '还没有提取过的会话。对下面的聊天记录或第三方记录点「提取」，完成后会出现在这里。'
                  : '没有匹配的会话'}
              </p>
            </div>
          ) : (
            <div className="space-y-3">
              {sessions.map((s) => {
                const key = `${s.projectDir}/${s.sessionId}`;
                return (
                  <div key={key} className="neural-card flex items-start gap-3 p-4">
                    {selectingSection === 'sessions' && (
                      <CheckBox
                        checked={selection.sessions.has(key)}
                        onChange={() => toggleSelect('sessions', key)}
                        label={`选择 ${s.project}`}
                      />
                    )}
                    <button
                      onClick={() => setOpenId(key)}
                      className="flex min-w-0 flex-1 items-start gap-3 text-left"
                    >
                      <FileText className="mt-0.5 h-4 w-4 shrink-0 text-primary" />
                      <div className="min-w-0 flex-1">
                        <div className="flex flex-wrap items-center gap-2">
                          <span className="rounded bg-primary/15 px-2 py-0.5 text-xs text-primary">
                            {s.project}
                          </span>
                          {s.title && (
                            <span className="rounded bg-muted px-2 py-0.5 text-xs text-muted-foreground">
                              {s.title}
                            </span>
                          )}
                          {isThirdPartySession(s) && (
                            <span className="rounded bg-[#00d4ff]/15 px-2 py-0.5 text-xs text-[#00d4ff]">
                              第三方会话记录
                            </span>
                          )}
                          <span className="text-xs text-muted-foreground">
                            {fmtDate(s.createdAt)}
                          </span>
                          <span className="text-xs text-muted-foreground">
                            {s.turns.length} 轮 · {s.chars} 字
                          </span>
                          {s.tailIds.length > 0 && (
                            <span className="flex items-center gap-1 text-xs text-[#00ff88]">
                              <Link2 className="h-3 w-3" />
                              {s.tailIds.join(', ')}
                            </span>
                          )}
                        </div>
                        <p className="mt-1 line-clamp-2 text-sm text-foreground">
                          {s.description || preview(s)}
                        </p>
                      </div>
                      <ChevronRight className="mt-1 h-4 w-4 shrink-0 text-muted-foreground" />
                    </button>
                    <button
                      onClick={() => requestDeleteSession(s)}
                      title="删除这条会话及其链图记录"
                      className="rounded-lg p-2 text-muted-foreground transition-all hover:bg-[#ff4757]/15 hover:text-[#ff4757]"
                    >
                      <Trash2 className="h-4 w-4" />
                    </button>
                  </div>
                );
              })}
            </div>
          ))}
      </section>

      <section>
        <SectionHeader
          icon={<FolderInput className="h-4 w-4 text-[#00d4ff]" />}
          title="第三方会话记录"
          meta={`第三方会话记录/ · ${conversations.length} 份`}
          collapsed={collapsed.conversations}
          onToggle={() => toggleSection('conversations')}
          onBatchDelete={() => startSelect('conversations')}
          batchBusy={batchBusy}
          selecting={selectingSection === 'conversations'}
          selectedCount={selection.conversations.size}
          totalCount={conversations.length}
          onToggleAll={() => toggleSelectAll('conversations', conversations.map((c) => c.path))}
          onCancelSelect={cancelSelect}
          onConfirmSelect={() => setConfirmBatch(true)}
        />

        {!collapsed.conversations && (
          <div className="mb-3 flex flex-wrap items-center gap-2">
            <button
              onClick={() => void uploadConversations()}
              disabled={conversationUploader.uploading}
              className="flex items-center gap-1.5 rounded-lg bg-[#00d4ff]/15 px-3 py-1.5 text-xs font-medium text-[#00d4ff] transition-all hover:bg-[#00d4ff]/25 disabled:opacity-50"
            >
              {conversationUploader.uploading ? (
                <Loader2 className="h-3.5 w-3.5 animate-spin" />
              ) : (
                <Upload className="h-3.5 w-3.5" />
              )}
              {conversationUploader.uploading ? '上传中…' : '上传会话记录'}
            </button>
            <span className="text-xs text-muted-foreground">支持 .md / .txt，上传到 第三方会话记录/</span>
            <button
              onClick={() => void importLocalConversations()}
              className="flex items-center gap-1.5 rounded-lg border border-border px-3 py-1.5 text-xs font-medium text-foreground transition-all hover:border-[#00d4ff] hover:text-[#00d4ff]"
            >
              <FolderInput className="h-3.5 w-3.5" />
              导入本机文件
            </button>
            {conversationUploader.input}
          </div>
        )}

        {!collapsed.conversations &&
          (!loading && conversations.length === 0 ? (
            <div className="neural-card p-6 text-center">
              <p className="text-sm text-muted-foreground">
                第三方会话记录/ 目录为空。点上方「上传会话记录」选 DeepSeek 等导出的 .md / .txt，或直接放进 第三方会话记录/，刷新后就能在这里导入并提取。
              </p>
            </div>
          ) : (
            <>
              {conversations.length > 8 && (
                <button
                  onClick={() => setShowAllConversations((v) => !v)}
                  className="mb-3 text-xs text-muted-foreground hover:text-foreground"
                >
                  {showAllConversations ? '只看最近的 8 份' : `展开全部 ${conversations.length} 份`}
                </button>
              )}
              <div className="space-y-3">
                {(showAllConversations ? conversations : conversations.slice(0, 8)).map((file) => (
                  <div key={file.path} className="neural-card flex flex-wrap items-center gap-3 p-4">
                    {selectingSection === 'conversations' && (
                      <CheckBox
                        checked={selection.conversations.has(file.path)}
                        onChange={() => toggleSelect('conversations', file.path)}
                        label={`选择 ${file.name}`}
                      />
                    )}
                    <button
                      onClick={() => setOpenConversation(file)}
                      className="flex min-w-0 flex-1 items-center gap-3 text-left"
                    >
                      <FileText className="h-4 w-4 shrink-0 text-[#00d4ff]" />
                      <div className="min-w-0 flex-1">
                        <p className="truncate text-sm text-foreground">{file.name}</p>
                        <p className="text-xs text-muted-foreground">
                          {fmtSize(file.size)} · {fmtDate(file.modifiedAt)}
                        </p>
                      </div>
                      <ChevronRight className="h-4 w-4 shrink-0 text-muted-foreground" />
                    </button>
                    <button
                      onClick={() => void importConversation(file)}
                      disabled={startingKey !== null || jobs.some((j) => j.status === 'running')}
                      className="flex items-center gap-2 rounded-lg bg-[#00d4ff]/15 px-4 py-2 text-[#00d4ff] transition-all hover:bg-[#00d4ff]/25 disabled:opacity-50"
                    >
                      {startingKey === file.path ? (
                        <Loader2 className="h-4 w-4 animate-spin" />
                      ) : (
                        <Upload className="h-4 w-4" />
                      )}
                      <span className="font-medium">
                        {startingKey === file.path ? '启动中…' : '导入并提取'}
                      </span>
                    </button>
                  </div>
                ))}
              </div>
            </>
          ))}
      </section>

      {viewer && (
        <div className="fixed inset-0 z-50 flex justify-end bg-black/60" onClick={closeViewer}>
          <div
            className="flex h-full w-full max-w-2xl flex-col border-l border-primary/30 bg-card"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="flex items-start justify-between gap-4 border-b border-white/10 p-5">
              <div className="min-w-0">
                <div className="flex flex-wrap items-center gap-2">
                  <span className="rounded bg-primary/15 px-2 py-0.5 text-xs text-primary">
                    {viewer.badge}
                  </span>
                  <span className="text-xs text-muted-foreground">{viewer.meta}</span>
                </div>
                <p className="mt-2 text-sm text-foreground">{viewer.title}</p>
              </div>
              <div className="flex shrink-0 items-center gap-2">
                {viewer.onDelete && (
                  <button
                    onClick={viewer.onDelete}
                    title="删除"
                    className="rounded-lg bg-muted p-2 text-muted-foreground hover:bg-[#ff4757]/15 hover:text-[#ff4757]"
                  >
                    <Trash2 className="h-4 w-4" />
                  </button>
                )}
                <button
                  onClick={closeViewer}
                  className="rounded-lg bg-muted p-2 text-muted-foreground hover:text-foreground"
                  aria-label="关闭"
                >
                  <X className="h-4 w-4" />
                </button>
              </div>
            </div>

            {viewer.turns.length > 0 ? (
              <TurnList turns={viewer.turns} />
            ) : (
              <div className="flex flex-1 items-center justify-center p-8 text-center">
                <p className="text-sm text-muted-foreground">
                  这份记录还没导入，导入并提取后就能在这里回放。
                  <br />
                  点右上角关闭，回到列表点「导入并提取」。
                </p>
              </div>
            )}

            {viewer.footer && (
              <div className="border-t border-white/10 p-4">
                <p className="truncate font-mono text-[11px] text-muted-foreground/70">
                  {viewer.footer}
                </p>
              </div>
            )}
          </div>
        </div>
      )}

      {deleting && (
        <div className="fixed inset-0 z-[60] flex items-center justify-center bg-black/70 p-4">
          <div className="w-full max-w-md rounded-xl border border-[#ff4757]/40 bg-card p-6">
            <div className="mb-3 flex items-center gap-2">
              <AlertTriangle className="h-5 w-5 text-[#ff4757]" />
              <h3 className="text-lg font-semibold text-foreground">删除已提取的会话？</h3>
            </div>
            <p className="mb-2 line-clamp-3 text-sm text-foreground">{deleting.label}</p>
            <p className="mb-4 text-sm text-muted-foreground">
              会删除这条会话的三层提取文件
              {deleting.tailIds.length > 0
                ? `，以及对应的 ${deleting.tailIds.length} 个链尾（${deleting.tailIds.join(', ')}）和它们的边、引力、脉线，并清理空链首`
                : ''}
              。此操作不可恢复。
            </p>
            {deleteError && (
              <p className="mb-3 rounded bg-[#ff4757]/10 p-2 text-sm text-[#ff4757]">
                {deleteError}
              </p>
            )}
            <div className="flex justify-end gap-2">
              <button
                onClick={() => setDeleting(null)}
                disabled={deleteBusy}
                className="rounded-lg bg-muted px-4 py-2 text-sm text-muted-foreground hover:text-foreground disabled:opacity-50"
              >
                取消
              </button>
              <button
                onClick={() => void doDelete(deleting)}
                disabled={deleteBusy}
                className="flex items-center gap-2 rounded-lg bg-[#ff4757] px-4 py-2 text-sm font-medium text-white hover:opacity-90 disabled:opacity-50"
              >
                {deleteBusy && <Loader2 className="h-4 w-4 animate-spin" />}
                {deleteBusy ? '删除中…' : '确认删除'}
              </button>
            </div>
          </div>
        </div>
      )}

      {selectingSection && confirmBatch && (
        <div className="fixed inset-0 z-[60] flex items-center justify-center bg-black/70 p-4">
          <div className="w-full max-w-md rounded-xl border border-[#ff4757]/40 bg-card p-6">
            <div className="mb-3 flex items-center gap-2">
              <AlertTriangle className="h-5 w-5 text-[#ff4757]" />
              <h3 className="text-lg font-semibold text-foreground">确认批量删除</h3>
            </div>
            <p className="mb-2 text-sm text-foreground">
              已勾选 {selectedTotal} 项
              {selectedSessions.length > 0 && `（已提取会话 ${selectedSessions.length} 条`}
              {selectedSessions.length > 0 && selectedLogs.length + selectedConversations.length > 0
                ? `，聊天记录 ${selectedLogs.length} 段、第三方记录 ${selectedConversations.length} 份）`
                : selectedSessions.length > 0
                  ? '）'
                  : selectedLogs.length > 0 || selectedConversations.length > 0
                    ? `（聊天记录 ${selectedLogs.length} 段、第三方记录 ${selectedConversations.length} 份）`
                    : ''}
            </p>
            {selectedSessions.length > 0 && (
              <ul className="mb-2 max-h-32 space-y-1 overflow-auto rounded bg-muted p-2 text-xs text-muted-foreground">
                {selectedSessions.map((s) => (
                  <li key={sessionKey(s)} className="truncate">
                    · {s.title || s.description || s.sessionId}
                    {s.tailIds.length > 0 && `（链尾 ${s.tailIds.length} 个）`}
                  </li>
                ))}
              </ul>
            )}
            <p className="mb-4 text-sm text-muted-foreground">
              已提取会话会连同三层 YAML、链尾和关联边一起删除；聊天记录和第三方记录只删文件。
              此操作不可恢复。
            </p>
            <div className="flex justify-end gap-2">
              <button
                onClick={cancelSelect}
                disabled={batchBusy}
                className="rounded-lg bg-muted px-4 py-2 text-sm text-muted-foreground hover:text-foreground disabled:opacity-50"
              >
                取消
              </button>
              <button
                onClick={() => void doBatchDelete()}
                disabled={batchBusy || selectedTotal === 0}
                className="flex items-center gap-2 rounded-lg bg-[#ff4757] px-4 py-2 text-sm font-medium text-white hover:opacity-90 disabled:opacity-50"
              >
                {batchBusy && <Loader2 className="h-4 w-4 animate-spin" />}
                {batchBusy ? '删除中…' : `删除 ${selectedTotal} 项`}
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
