'use client';

import {
  MessageSquare,
  Sparkles,
  Send,
  RefreshCw,
  Plus,
  Pencil,
  FileText,
  AlertTriangle,
  Check,
  X,
  Trash2,
  List,
  ChevronDown,
  ChevronRight,
} from 'lucide-react';
import { useCallback, useEffect, useRef, useState } from 'react';
import type { PendingPermission, ToolMode } from '@/lib/python-backend';
import {
  cancelStream,
  listSessionTasks,
  markTaskDelivered,
  startStream,
  subscribe,
  type LiveEvent,
  type TaskSnapshot,
} from '@/lib/chat-stream';
import { desktop } from '@/lib/runtime';
import { AtomLogo } from '@/components/AtomLogo';
import type { SparkPending } from '@/lib/spark';

interface IntentInfo {
  task_type?: string;
  action?: string;
  confidence?: number;
}

interface ChatMessage {
  role: 'user' | 'assistant';
  content: string;
  time: string;
  id?: string;
  replyTo?: string;
  intent?: IntentInfo | null;
  files?: string[];
  process?: LiveEvent[];
  externalRunId?: string;
}

/**
 * 显示顺序：回复跟着它回答的问题走。
 *
 * 同一会话可以并发跑多个问题，回答按完成顺序追加进 messages；直接按数组渲染，
 * 后发的问题会排在先前问题的回答前面，看起来像「答非所问」。这里把带 replyTo
 * 的回复挂到对应问题后面；没有 replyTo 的消息保持原位置。
 */
function groupMessagesForDisplay(messages: ChatMessage[]): ChatMessage[] {
  const questionIds = new Set(
    messages
      .filter((m) => m.role === 'user' && m.id)
      .map((m) => m.id as string)
  );
  const replies = new Map<string, ChatMessage[]>();
  for (const m of messages) {
    if (m.role === 'assistant' && m.replyTo && questionIds.has(m.replyTo)) {
      const list = replies.get(m.replyTo) ?? [];
      list.push(m);
      replies.set(m.replyTo, list);
    }
  }
  const out: ChatMessage[] = [];
  for (const m of messages) {
    if (m.role === 'assistant' && m.replyTo && questionIds.has(m.replyTo)) continue;
    out.push(m);
    if (m.role === 'user' && m.id) {
      out.push(...(replies.get(m.id) ?? []));
    }
  }
  return out;
}

interface ExternalRunSummary {
  id: string;
  platform: string;
  task: string;
  status: string;
  started_at: string;
  finished_at?: string;
  steps_count?: number;
  last_step?: { tool: string; input: string } | null;
  session_id?: string;
  acceptance?: { status?: string; method?: string; reason?: string };
}

interface ChatFile {
  name: string;
  path: string;
}

const PHASE_LABELS: Record<string, string> = {
  route: '路由',
  memory: '记忆',
  tools: '工具',
  answer: '回答',
  external: '外部智能体',
};

const TOOL_LABELS: Record<string, string> = {
  grep_search: '搜索',
  glob_files: '找文件',
  list_dir: '列目录',
  read_file: '读文件',
  write_file: '写文件',
  apply_patch: '改文件',
  execute_command: '执行命令',
  schedule_list: '查日程',
  schedule_add: '加日程',
  schedule_cancel: '取消日程',
  course_list: '查课表',
  watch_list: '查订阅',
  watch_scan: '扫信息源',
  watch_add: '加订阅',
  weather_query: '查天气',
  skill: '加载技能',
  subagent: '子代理',
  vision_assist: '图像理解',
  claw_window_list: '列窗口',
  claw_activate_window: '切窗口',
  claw_launch: '打开程序',
  claw_read_screen: '读屏',
  claw_find_text: '找文字',
  claw_click: '点击',
  claw_wait_for: '等界面',
  ext_dispatch: '派发外部智能体',
  ext_status: '查外部进度',
  ext_accept: '验收外部任务',
  ext_cancel: '取消外部任务',
};

function toolLabel(name?: string): string {
  if (!name) return '工具';
  if (name.startsWith('subagent:')) {
    const inner = name.slice('subagent:'.length);
    return `子代理 · ${TOOL_LABELS[inner] ?? inner}`;
  }
  return TOOL_LABELS[name] ? `${TOOL_LABELS[name]}（${name}）` : name;
}

function subagentTag(event: LiveEvent): string {
  if (typeof event.subagent === 'number') return `#${event.subagent + 1} `;
  return '';
}

function toolDetail(input?: Record<string, unknown>): string {
  if (!input) return '';
  for (const key of ['query', 'pattern', 'path', 'command', 'name', 'url', 'title', 'id', 'days']) {
    const value = input[key];
    if (typeof value === 'string' && value.trim()) {
      const text = value.trim();
      return text.length > 100 ? `${text.slice(0, 100)}…` : text;
    }
    if (typeof value === 'number') return String(value);
  }
  try {
    return JSON.stringify(input).slice(0, 100);
  } catch {
    return '';
  }
}

function llmLabel(event: LiveEvent): string {
  const backend = (event.backend || '?').split(' · ')[0];
  const model = event.model ? `/${event.model}` : '';
  const ms = typeof event.ms === 'number'
    ? event.ms >= 1000
      ? `${(event.ms / 1000).toFixed(1)}s`
      : `${event.ms}ms`
    : '';
  return `${backend}${model}${ms ? ` · ${ms}` : ''}`;
}

function ProcessList({ events }: { events: LiveEvent[] }) {
  return (
    <ul className="mt-2 max-h-64 space-y-1 overflow-y-auto border-l-2 border-primary/30 pl-3 text-xs">
      {events.map((event, index) => (
        <li key={index} className="whitespace-pre-wrap break-words">
          {event.type === 'phase' && (
            <span className="text-[#00ff88]">
              ◆ {PHASE_LABELS[event.phase || ''] || event.phase}
              {event.detail ? ` · ${event.detail}` : ''}
            </span>
          )}
          {event.type === 'llm' && (
            <span className={event.ok === false ? 'text-[#ff4757]' : 'text-primary'}>
              {`◇ ${event.stage?.replace(/^操作 /, '') || 'LLM'} · ${llmLabel(event)}`}
            </span>
          )}
          {event.type === 'step' && (
            <span className="text-muted-foreground">
              · 第 {event.step}/{event.max} 步
            </span>
          )}
          {event.type === 'tool_start' && (
            <span className="text-[#ffb347]">
              → {subagentTag(event)}{toolLabel(event.tool)} {toolDetail(event.input)}
            </span>
          )}
          {event.type === 'tool_result' && (
            <span className={event.ok ? 'text-muted-foreground' : 'text-[#ff4757]'}>
              {event.ok ? '✓' : '✗'} {subagentTag(event)}{toolLabel(event.tool)}
              {event.status === 'partial' || event.status === 'timeout' || event.status === 'budget_exceeded' || event.status === 'aborted'
                ? ` [${event.status}]`
                : ''}
              {event.preview ? ` ${event.preview.slice(0, 120)}` : ''}
            </span>
          )}
          {event.type === 'tool_progress' && (
            <span className="text-[#4da3ff]">
              ↻ {subagentTag(event)}{toolLabel(event.tool)}
              {event.phase ? ` · ${event.phase}` : ''}
              {typeof event.current === 'number' && typeof event.total === 'number'
                ? ` · ${event.current}/${event.total}`
                : typeof event.pct === 'number'
                  ? ` · ${Math.round(event.pct * 100)}%`
                  : ''}
              {event.message ? ` · ${event.message}` : ''}
            </span>
          )}
          {event.type === 'task_state' && event.task && (
            <span className="text-[#c792ea]">
              ▣ 任务 {event.task.id} · {event.task.status}
              {event.task.gate?.summary ? ` · ${event.task.gate.summary}` : ''}
              {typeof event.task.no_progress_steps === 'number' && event.task.no_progress_steps > 0
                ? ` · 无进展 ${event.task.no_progress_steps} 步`
                : ''}
            </span>
          )}
          {event.type === 'task_report' && (
            <span className="text-[#00ff88]">
              ★ 阶段汇报
              {typeof event.done === 'number' && typeof event.total === 'number' && event.total > 0
                ? ` ${event.done}/${event.total}`
                : ''}
              {event.text ? `：${event.text}` : ''}
            </span>
          )}
        </li>
      ))}
    </ul>
  );
}

type BackendStatus = 'starting' | 'ready' | 'error';

const SESSION_KEY = 'cortexia.web.session';
const MESSAGE_PREFIX = 'cortexia.web.messages.';
const TOOL_MODE_KEY = 'cortexia.web.toolMode';
const TOOL_MODES: ToolMode[] = ['off', 'readonly', 'ask', 'auto', 'trust'];

const SUGGESTIONS = [
  '链图里现在有哪些项目？',
  '明天习概展示的 PPT 帮我理个结构',
  'ESP8266 烧录失败一般怎么排查',
  '解释一下三层提取是怎么工作的',
];

function createSessionId(): string {
  return `web_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 6)}`;
}

/** 07:30 换日：07:30 之前算前一天，之后算今天。 */
const SESSION_CUTOFF_MINUTES = 7 * 60 + 30;

function sessionDayKey(date = new Date()): string {
  const d = new Date(date);
  if (d.getHours() * 60 + d.getMinutes() < SESSION_CUTOFF_MINUTES) {
    d.setDate(d.getDate() - 1);
  }
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
}

/** 从 web_<base36 时间戳>_<随机> 里还原会话所属的“天”。 */
function idSessionDay(sessionId: string): string | null {
  const match = /^web_([0-9a-z]+)_/.exec(sessionId);
  if (!match) return null;
  const ms = Number.parseInt(match[1], 36);
  if (!Number.isFinite(ms)) return null;
  return sessionDayKey(new Date(ms));
}

function messagesKey(sessionId: string): string {
  return `${MESSAGE_PREFIX}${sessionId}`;
}

function titleKey(sessionId: string): string {
  return `cortexia.web.title.${sessionId}`;
}

function draftKey(sessionId: string): string {
  return `cortexia.web.draft.${sessionId}`;
}

function nowIso(): string {
  return new Date().toISOString();
}

async function pushSessionTitle(sessionId: string, title: string): Promise<void> {
  const res = await fetch('/api/sessions/rename', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ path: `project/_sessions/${sessionId}.log`, title }),
  });
  if (!res.ok) {
    const json = (await res.json().catch(() => ({}))) as { error?: string };
    throw new Error(json.error ?? `保存失败 (${res.status})`);
  }
}

function fmtTime(iso: string): string {
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? '' : d.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit' });
}

interface SessionEntry {
  id: string;
  title: string;
  updatedAt: string;
}

const SESSIONS_KEY = 'cortexia.web.sessions';

function loadSessionEntries(): SessionEntry[] {
  const entries: SessionEntry[] = [];
  const seen = new Set<string>();
  try {
    const raw = window.localStorage.getItem(SESSIONS_KEY);
    if (raw) {
      const parsed = JSON.parse(raw);
      if (Array.isArray(parsed)) {
        for (const item of parsed) {
          if (!item || typeof item.id !== 'string' || !/^[\w.-]{1,80}$/.test(item.id)) continue;
          if (seen.has(item.id)) continue;
          seen.add(item.id);
          entries.push({
            id: item.id,
            title: typeof item.title === 'string' ? item.title : '',
            updatedAt: typeof item.updatedAt === 'string' ? item.updatedAt : '',
          });
        }
      }
    }
  } catch {
    // 清单损坏时退回扫描
  }
  // 旧版本没有清单：从已有消息记录补全
  try {
    for (let i = 0; i < window.localStorage.length; i++) {
      const key = window.localStorage.key(i);
      if (!key || !key.startsWith(MESSAGE_PREFIX)) continue;
      const id = key.slice(MESSAGE_PREFIX.length);
      if (!id || seen.has(id) || !/^[\w.-]{1,80}$/.test(id)) continue;
      seen.add(id);
      const title = window.localStorage.getItem(titleKey(id)) ?? '';
      let updatedAt = '';
      try {
        const parsed = JSON.parse(window.localStorage.getItem(key) ?? '[]');
        if (Array.isArray(parsed) && parsed.length > 0) {
          const last = parsed[parsed.length - 1];
          updatedAt = typeof last?.time === 'string' ? last.time : '';
        }
      } catch {
        // 忽略单条损坏记录
      }
      entries.push({ id, title, updatedAt });
    }
  } catch {
    // 忽略扫描失败
  }
  return entries;
}

function saveSessionEntries(entries: SessionEntry[]): void {
  try {
    window.localStorage.setItem(SESSIONS_KEY, JSON.stringify(entries));
  } catch {
    // 存不下就靠内存态
  }
}

function sortSessionEntries(entries: SessionEntry[]): SessionEntry[] {
  return [...entries].sort((a, b) => (b.updatedAt || '').localeCompare(a.updatedAt || ''));
}

function readStoredMessages(sid: string): ChatMessage[] {
  try {
    const raw = window.localStorage.getItem(messagesKey(sid));
    if (raw) {
      const parsed = JSON.parse(raw);
      if (Array.isArray(parsed)) return parsed as ChatMessage[];
    }
  } catch {
    // 忽略损坏的本地记录
  }
  return [];
}

export default function SessionPage() {
  const [sessionId, setSessionId] = useState('');
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [input, setInput] = useState('');
  const [status, setStatus] = useState<BackendStatus>('starting');
  const [statusError, setStatusError] = useState<string | null>(null);
  const [backendWarning, setBackendWarning] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [toolMode, setToolMode] = useState<ToolMode>('ask');
  const [planMode, setPlanMode] = useState(false);
  const [activeTasks, setActiveTasks] = useState<TaskSnapshot[]>([]);
  const [externalRuns, setExternalRuns] = useState<ExternalRunSummary[]>([]);
  const [expandedTaskId, setExpandedTaskId] = useState<string | null>(null);
  const [dragging, setDragging] = useState(false);
  const [attachNotice, setAttachNotice] = useState<string | null>(null);
  const [chatFiles, setChatFiles] = useState<ChatFile[]>([]);
  const [pendingPermission, setPendingPermission] = useState<PendingPermission | null>(null);
  const [permissionBusy, setPermissionBusy] = useState(false);
  const [permissionError, setPermissionError] = useState<string | null>(null);
  const [emptyShells, setEmptyShells] = useState<number | null>(null);
  const [cleaning, setCleaning] = useState(false);
  const [sessionTitle, setSessionTitle] = useState('');
  const [titleDraft, setTitleDraft] = useState('');
  const [editingTitle, setEditingTitle] = useState(false);
  const [awaySummary, setAwaySummary] = useState('');
  const [sparks, setSparks] = useState<SparkPending[]>([]);
  const [sparkBusy, setSparkBusy] = useState<string | null>(null);
  const [sessionEntries, setSessionEntries] = useState<SessionEntry[]>([]);
  const [showSessionList, setShowSessionList] = useState(false);
  const [showQuestionList, setShowQuestionList] = useState(false);
  const [runningIds, setRunningIds] = useState<Set<string>>(new Set());

  const scrollRef = useRef<HTMLDivElement | null>(null);
  const addChatFilesRef = useRef<(paths: string[]) => void>(() => {});
  const lastActiveRef = useRef<number>(Date.now());
  const sessionEntriesRef = useRef<SessionEntry[]>([]);
  const sessionIdRef = useRef('');
  const deliveredRef = useRef<Set<string>>(new Set());

  useEffect(() => {
    sessionIdRef.current = sessionId;
  }, [sessionId]);

  function persistSessionEntries(next: SessionEntry[]) {
    const sorted = sortSessionEntries(next);
    sessionEntriesRef.current = sorted;
    setSessionEntries(sorted);
    saveSessionEntries(sorted);
  }

  function touchSessionEntry(id: string, patch: Partial<Omit<SessionEntry, 'id'>> = {}) {
    const existing = sessionEntriesRef.current.find((e) => e.id === id);
    const next: SessionEntry = {
      id,
      title: patch.title !== undefined ? patch.title : existing?.title ?? '',
      updatedAt: patch.updatedAt ?? nowIso(),
    };
    persistSessionEntries([next, ...sessionEntriesRef.current.filter((e) => e.id !== id)]);
  }

  function switchSession(sid: string) {
    setShowSessionList(false);
    if (!sid || sid === sessionId) return;
    window.localStorage.setItem(SESSION_KEY, sid);
    const title = window.localStorage.getItem(titleKey(sid)) ?? '';
    setSessionId(sid);
    setSessionTitle(title);
    setTitleDraft(title);
    setEditingTitle(false);
    setMessages(readStoredMessages(sid));
    setInput(window.localStorage.getItem(draftKey(sid)) ?? '');
    setChatFiles([]);
    setError(null);
    setAwaySummary('');
    setPendingPermission(null);
    setExpandedTaskId(null);
    setActiveTasks(listSessionTasks(sid).filter((t) => t.active));
    setExternalRuns([]);
    lastActiveRef.current = Date.now();
  }

  const checkStatus = useCallback(async () => {
    try {
      const res = await fetch('/api/chat/status', { cache: 'no-store' });
      const json = (await res.json()) as {
        ok?: boolean;
        error?: string;
        warning?: string | null;
      };
      if (!res.ok || !json.ok) throw new Error(json.error ?? '后端不可用');
      setStatus('ready');
      setStatusError(null);
      setBackendWarning(json.warning ?? null);
    } catch (err) {
      setStatus('error');
      setStatusError(err instanceof Error ? err.message : String(err));
    }
  }, []);

  useEffect(() => {
    const stored = window.localStorage.getItem(SESSION_KEY);
    const validStored =
      stored && /^[\w.-]{1,80}$/.test(stored) ? stored : null;
    const storedDay = validStored ? idSessionDay(validStored) : null;
    const sid =
      validStored && (!storedDay || storedDay === sessionDayKey())
        ? validStored
        : createSessionId();
    const autoCreated = sid !== validStored;
    window.localStorage.setItem(SESSION_KEY, sid);
    setSessionId(sid);

    const savedTitle = window.localStorage.getItem(titleKey(sid));
    const title = savedTitle || (autoCreated ? sessionDayKey() : '');
    setSessionTitle(title);
    setTitleDraft(title);
    if (autoCreated && !savedTitle) {
      window.localStorage.setItem(titleKey(sid), title);
    }

    const entries = loadSessionEntries();
    if (!entries.some((e) => e.id === sid)) {
      entries.unshift({ id: sid, title, updatedAt: nowIso() });
    }
    persistSessionEntries(entries);

    // Web 壳不允许本机工具，Desktop 壳才恢复用户上次的选择
    const storedMode = window.localStorage.getItem(TOOL_MODE_KEY);
    if (window.cortexiaDesktop) {
      if (storedMode && TOOL_MODES.includes(storedMode as ToolMode)) {
        setToolMode(storedMode as ToolMode);
      }
    } else {
      setToolMode('off');
    }

    setMessages(readStoredMessages(sid));
    setInput(window.localStorage.getItem(draftKey(sid)) ?? '');

    // 页面挂载时把已在进行中的会话标记到清单里
    const running = new Set<string>();
    for (const entry of sessionEntriesRef.current) {
      if (listSessionTasks(entry.id).some((t) => t.active)) running.add(entry.id);
    }
    if (running.size > 0) setRunningIds(running);
    setActiveTasks(listSessionTasks(sid).filter((t) => t.active));

    void checkStatus();
  }, [checkStatus]);

  // 所有会话的任务状态都订阅：切到别的会话时，旧会话仍在跑也能在清单里看到
  useEffect(() => {
    return subscribe((taskId, snap) => {
      const sid = snap.sessionId;
      if (!snap.active) {
        const exists = sessionEntriesRef.current.some((e) => e.id === sid);
        if (exists) touchSessionEntry(sid, { updatedAt: nowIso() });
      }
      setRunningIds((prev) => {
        const has = prev.has(sid);
        if (snap.active === has) return prev;
        const next = new Set(prev);
        if (snap.active) next.add(sid);
        else next.delete(sid);
        return next;
      });
      if (sid !== sessionIdRef.current) return;
      setActiveTasks((prev) => {
        if (snap.active) {
          if (prev.some((t) => t.taskId === taskId)) {
            return prev.map((t) => (t.taskId === taskId ? snap : t));
          }
          return [...prev, snap];
        }
        return prev.filter((t) => t.taskId !== taskId);
      });
      if (!snap.active && !deliveredRef.current.has(taskId)) {
        if (snap.finalResponse != null) {
          deliveredRef.current.add(taskId);
          markTaskDelivered(taskId);
          setMessages((prev) => [
            ...prev,
            {
              role: 'assistant',
              content: snap.finalResponse ?? '',
              time: nowIso(),
              replyTo: snap.questionId,
              intent: snap.finalIntent,
              process: snap.liveEvents,
            },
          ]);
          setStatus('ready');
          setBackendWarning(null);
          setPendingPermission(null);
        } else if (snap.error) {
          deliveredRef.current.add(taskId);
          markTaskDelivered(taskId);
          setError(snap.error);
          setPendingPermission(null);
        }
      }
    });
  }, []);

  // 工作台计时：有进行中的任务或外部 run 时每秒刷新一次，让卡片上的耗时走起来
  const [, setClockTick] = useState(0);
  useEffect(() => {
    if (activeTasks.length === 0 && externalRuns.length === 0) return;
    const timer = window.setInterval(() => setClockTick((n) => n + 1), 1000);
    return () => window.clearInterval(timer);
  }, [activeTasks.length, externalRuns.length]);

  // 外部智能体 run 轮询：有内联任务或外部 run 时每 3 秒拉一次本会话的进行中 run；
  // 没有内联任务时也低频轮询（15 秒），接住模型刚派出去、工作台还没刷到的 run。
  const externalPollBusyRef = useRef(false);
  externalPollBusyRef.current = activeTasks.length > 0 || externalRuns.length > 0;
  useEffect(() => {
    if (!sessionId) return;
    let cancelled = false;
    const tick = async () => {
      try {
        const res = await fetch(
          `/api/external/runs?session=${encodeURIComponent(sessionId)}`,
          { cache: 'no-store' }
        );
        if (!res.ok) return;
        const json = (await res.json()) as { runs?: ExternalRunSummary[] };
        if (cancelled) return;
        const runs = Array.isArray(json.runs) ? json.runs : [];
        setExternalRuns(runs);
        if (runs.length > 0) {
          const run = runs[0];
          const text = `外部智能体任务进行中（${run.id}）：${run.task.slice(0, 80)}`;
          setMessages((prev) => {
            if (prev.some((m) => m.externalRunId === run.id)) return prev;
            return [
              ...prev,
              {
                role: 'assistant',
                content: text,
                time: nowIso(),
                externalRunId: run.id,
              },
            ];
          });
        }
      } catch {
        // 轮询失败不打断聊天
      }
    };
    void tick();
    const timer = window.setInterval(
      () => void tick(),
      externalPollBusyRef.current ? 3000 : 15000
    );
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, [sessionId, activeTasks.length, externalRuns.length]);

  // 每天 07:30 自动开新会话：旧记录仍在历史里，界面从空对话开始。
  useEffect(() => {
    if (!sessionId) return;
    const now = new Date();
    const next = new Date(now);
    next.setHours(7, 30, 0, 0);
    if (next.getTime() <= now.getTime()) next.setDate(next.getDate() + 1);
    const timer = window.setTimeout(() => {
      const newId = createSessionId();
      const title = sessionDayKey();
      window.localStorage.setItem(SESSION_KEY, newId);
      window.localStorage.setItem(titleKey(newId), title);
      touchSessionEntry(newId, { title });
      setSessionId(newId);
      setMessages([]);
      setSessionTitle(title);
      setTitleDraft(title);
      setEditingTitle(false);
      setActiveTasks([]);
      setExternalRuns([]);
      setExpandedTaskId(null);
      setError(null);
    }, next.getTime() - now.getTime());
    return () => window.clearTimeout(timer);
  }, [sessionId]);

  useEffect(() => {
    if (!sessionId) return;
    window.localStorage.setItem(messagesKey(sessionId), JSON.stringify(messages));
    if (messages.length > 0) {
      const last = messages[messages.length - 1];
      if (last?.time) touchSessionEntry(sessionId, { updatedAt: last.time });
    }
  }, [messages, sessionId]);

  // 草稿跟着会话走，切页、重启都不丢
  useEffect(() => {
    if (!sessionId) return;
    if (input.trim()) window.localStorage.setItem(draftKey(sessionId), input);
    else window.localStorage.removeItem(draftKey(sessionId));
  }, [input, sessionId]);

  useEffect(() => {
    const el = scrollRef.current;
    if (el) el.scrollTop = el.scrollHeight;
  }, [messages, activeTasks.length]);

  const hasActiveTasks = activeTasks.length > 0;

  useEffect(() => {
    if (!hasActiveTasks) {
      setPendingPermission(null);
      return;
    }
    let cancelled = false;

    const tick = async () => {
      try {
        const scope = sessionId ? `?scope=${encodeURIComponent(sessionId)}` : '';
        const res = await fetch(`/api/permissions${scope}`, { cache: 'no-store' });
        if (!res.ok) return;
        const json = (await res.json()) as { requests?: PendingPermission[] };
        if (cancelled) return;
        const list = json.requests ?? [];
        setPendingPermission((current) => {
          if (list.length === 0) return null;
          if (current && list.some((item) => item.id === current.id)) return current;
          return list[0];
        });
      } catch {
        // 轮询失败不打断聊天
      }
    };

    void tick();
    const timer = setInterval(() => void tick(), 1000);
    return () => {
      cancelled = true;
      clearInterval(timer);
    };
  }, [hasActiveTasks, sessionId]);

  // 挂载时接住进行中的任务（订阅在全局 effect 里已处理）
  useEffect(() => {
    if (!sessionId) return;
    const tasks = listSessionTasks(sessionId);
    const running = tasks.filter((t) => t.active);
    setActiveTasks(running);
    for (const t of tasks) {
      if (!t.active && t.finalResponse != null && !t.delivered && !deliveredRef.current.has(t.taskId)) {
        deliveredRef.current.add(t.taskId);
        markTaskDelivered(t.taskId);
        setMessages((prev) => [
          ...prev,
          {
            role: 'assistant',
            content: t.finalResponse ?? '',
            time: nowIso(),
            replyTo: t.questionId,
            intent: t.finalIntent,
            process: t.liveEvents,
          },
        ]);
      }
    }
  }, [sessionId]);

  // 离开超过 10 分钟再回来时，抓一句续接摘要
  useEffect(() => {
    if (!sessionId) return;
    const check = () => {
      if (document.visibilityState !== 'visible') return;
      if (Date.now() - lastActiveRef.current < 10 * 60 * 1000) return;
      if (messages.length === 0) return;
      lastActiveRef.current = Date.now();
      void (async () => {
        try {
          const res = await fetch('/api/chat/away', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
              sessionId,
              history: messages
                .slice(-40)
                .map((m) => ({ role: m.role, content: m.content })),
            }),
          });
          if (!res.ok) return;
          const json = (await res.json()) as { summary?: unknown };
          if (typeof json.summary === 'string' && json.summary.trim()) {
            setAwaySummary(json.summary.trim());
          }
        } catch {
          // 摘要失败不打断会话
        }
      })();
    };
    window.addEventListener('focus', check);
    document.addEventListener('visibilitychange', check);
    return () => {
      window.removeEventListener('focus', check);
      document.removeEventListener('visibilitychange', check);
    };
  }, [sessionId, messages]);

  async function send() {
    const text = input.trim();
    const files = chatFiles;
    if ((!text && files.length === 0) || !sessionId) return;

    const questionId = `q_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 6)}`;
    const userMessage: ChatMessage = {
      role: 'user',
      content: text || '（见附件）',
      time: nowIso(),
      id: questionId,
      files: files.length > 0 ? files.map((f) => f.name) : undefined,
    };
    const priorHistory = messages
      .slice(-20)
      .map((item) => ({ role: item.role, content: item.content }));
    setMessages((prev) => [...prev, userMessage]);
    setInput('');
    setChatFiles([]);
    setError(null);
    setAwaySummary('');
    lastActiveRef.current = Date.now();

    startStream({
      taskId: questionId,
      questionId,
      message: text || '请查看我附上的文件，并按我的要求处理。',
      sessionId,
      toolMode,
      planMode,
      history: priorHistory,
      files: files.map((f) => f.path),
    });
  }

  const CHAT_FILE_RE = /\.(md|markdown|txt|csv|tsv|json|ya?ml|xlsx|xlsm|xls|docx|pdf|pptx|html?|epub|rtf|png|jpe?g|bmp|webp|tiff?)$/i;

  function addChatFiles(paths: string[]) {
    const picked = paths.filter((p) => p && CHAT_FILE_RE.test(p));
    if (picked.length === 0) {
      setAttachNotice('不支持这种文件类型；可拖入文本、表格、Office/PDF、HTML/EPUB/RTF 或图片');
      return;
    }
    setChatFiles((prev) => {
      const seen = new Set(prev.map((f) => f.path));
      const next = [...prev];
      for (const p of picked) {
        if (seen.has(p)) continue;
        const name = p.split(/[\\/]/).pop() || p;
        next.push({ name, path: p });
        seen.add(p);
      }
      return next.slice(0, 10);
    });
    setAttachNotice(`已添加附件，发送时会一起交给 Cortexia`);
  }

  useEffect(() => {
    addChatFilesRef.current = addChatFiles;
  });

  useEffect(() => {
    const isFileDrag = (event: DragEvent) =>
      Boolean(event.dataTransfer &&
        Array.from(event.dataTransfer.types).includes('Files'));
    const onDragOver = (event: DragEvent) => {
      if (!isFileDrag(event)) return;
      event.preventDefault();
      setDragging(true);
    };
    const onDragLeave = (event: DragEvent) => {
      if (!event.relatedTarget) setDragging(false);
    };
    const onDrop = (event: DragEvent) => {
      setDragging(false);
      const files = event.dataTransfer?.files;
      if (!files || files.length === 0) return;
      event.preventDefault();
      const bridge = desktop();
      if (!bridge) return;
      const paths = Array.from(files)
        .map((file) => bridge.getPathForFile(file))
        .filter((p): p is string => Boolean(p));
      addChatFilesRef.current(paths);
    };
    document.addEventListener('dragover', onDragOver);
    document.addEventListener('dragleave', onDragLeave);
    document.addEventListener('drop', onDrop);
    return () => {
      document.removeEventListener('dragover', onDragOver);
      document.removeEventListener('dragleave', onDragLeave);
      document.removeEventListener('drop', onDrop);
    };
  }, []);

  /** Desktop：选本机文件，作为本轮对话的附件 */
  async function attachChatFiles() {
    const bridge = desktop();
    if (!bridge) return;
    setAttachNotice(null);
    try {
      const picked = await bridge.openFiles({
        title: '选择要交给 Cortexia 的文件',
        filters: [
          {
            name: '可解析文档',
            extensions: [
              'md', 'markdown', 'txt', 'csv', 'tsv', 'json', 'yaml', 'yml',
              'xlsx', 'xlsm', 'xls', 'docx', 'pdf', 'pptx',
              'html', 'htm', 'epub', 'rtf',
              'png', 'jpg', 'jpeg', 'bmp', 'webp', 'tif', 'tiff',
            ],
          },
          { name: '所有文件', extensions: ['*'] },
        ],
      });
      if (picked.canceled || picked.paths.length === 0) return;
      addChatFiles(picked.paths);
    } catch (err) {
      setAttachNotice(err instanceof Error ? err.message : String(err));
    }
  }

  async function cancelTask(taskId: string) {
    // 先断开前端流并立即显示“已中断”，再通知后端按 task_id 中止工具执行
    cancelStream(taskId);
    try {
      await fetch('/api/abort', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ task_id: taskId }),
      });
    } catch {
      // 取消失败不打断会话
    }
  }

  async function cancelExternalRun(runId: string) {
    try {
      await fetch('/api/external/cancel', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ run_id: runId }),
      });
      setExternalRuns((prev) => prev.filter((r) => r.id !== runId));
    } catch {
      // 取消失败不打断会话
    }
  }

  async function answerPermission(decision: 'once' | 'always' | 'reject') {
    if (!pendingPermission || permissionBusy) return;
    setPermissionBusy(true);
    setPermissionError(null);
    try {
      const res = await fetch('/api/permissions', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ id: pendingPermission.id, decision }),
      });
      const json = (await res.json()) as { ok?: boolean; error?: string };
      if (!res.ok || !json.ok) {
        throw new Error(json.error ?? `审批失败 (${res.status})`);
      }
      setPendingPermission(null);
    } catch (err) {
      setPermissionError(err instanceof Error ? err.message : String(err));
    } finally {
      setPermissionBusy(false);
    }
  }

  function newSession() {
    const sid = createSessionId();
    window.localStorage.setItem(SESSION_KEY, sid);
    touchSessionEntry(sid, { title: '' });
    setSessionId(sid);
    setSessionTitle('');
    setTitleDraft('');
    setEditingTitle(false);
    setMessages([]);
    setInput('');
    setChatFiles([]);
    setError(null);
    setAwaySummary('');
    setPendingPermission(null);
    setActiveTasks([]);
    setExternalRuns([]);
    setExpandedTaskId(null);
    setShowSessionList(false);
  }

  function saveSessionTitle() {
    const clean = titleDraft.replace(/[\r\n]+/g, ' ').trim().slice(0, 60);
    setSessionTitle(clean);
    setEditingTitle(false);
    if (!sessionId) return;
    window.localStorage.setItem(titleKey(sessionId), clean);
    touchSessionEntry(sessionId, { title: clean });
    // 同步写进日志头，历史页靠 `# 名称:` 读标题
    void pushSessionTitle(sessionId, clean).catch((err) => {
      setError(`会话命名没能写进日志：${err instanceof Error ? err.message : String(err)}`);
    });
  }

  const refreshEmptyShells = useCallback(async () => {
    try {
      const res = await fetch(
        `/api/sessions/cleanup?currentSession=${encodeURIComponent(sessionId)}`,
        { cache: 'no-store' }
      );
      const json = (await res.json()) as { emptyShells?: number };
      if (res.ok) setEmptyShells(json.emptyShells ?? 0);
    } catch {
      // 统计失败就不提示
    }
  }, [sessionId]);

  async function cleanupShells() {
    if (
      !window.confirm(
        '清理会删除没有正文的空壳会话日志（心跳、测试、一两句 OK），有正文的日志和当前会话都会保留。继续？'
      )
    ) {
      return;
    }
    setCleaning(true);
    try {
      const res = await fetch('/api/sessions/cleanup', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ currentSession: sessionId }),
      });
      const json = (await res.json()) as { removed?: string[]; kept?: number; error?: string };
      if (!res.ok) throw new Error(json.error ?? `清理失败 (${res.status})`);
      setError(null);
      await refreshEmptyShells();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setCleaning(false);
    }
  }

  useEffect(() => {
    if (sessionId) void refreshEmptyShells();
  }, [sessionId, refreshEmptyShells]);

  // 火花推送：轮询待展示的火花，显示在会话页，点「火花」收藏进项目页火花专区
  useEffect(() => {
    let alive = true;
    const tick = async () => {
      try {
        const res = await fetch('/api/spark', { cache: 'no-store' });
        if (!res.ok) return;
        const json = (await res.json()) as { pending?: SparkPending[] };
        if (alive) setSparks(Array.isArray(json.pending) ? json.pending : []);
      } catch {
        // 忽略轮询失败
      }
    };
    void tick();
    const timer = window.setInterval(() => void tick(), 30_000);
    return () => {
      alive = false;
      window.clearInterval(timer);
    };
  }, []);

  const handleSparkSave = useCallback(async (spark: SparkPending) => {
    setSparkBusy(spark.item_id);
    try {
      const res = await fetch('/api/spark', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ action: 'save', ref: spark.idea_id, item_id: spark.item_id }),
      });
      if (res.ok) setSparks((prev) => prev.filter((s) => s.item_id !== spark.item_id));
    } finally {
      setSparkBusy(null);
    }
  }, []);

  const handleSparkDismiss = useCallback(async (spark: SparkPending) => {
    setSparkBusy(spark.item_id);
    try {
      const res = await fetch('/api/spark', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ action: 'ack', item_id: spark.item_id }),
      });
      if (res.ok) setSparks((prev) => prev.filter((s) => s.item_id !== spark.item_id));
    } finally {
      setSparkBusy(null);
    }
  }, []);

  const statusText =
    status === 'ready'
      ? '后端已就绪'
      : status === 'starting'
        ? '正在启动后端…'
        : '后端不可用';

  // 问题编号：按用户消息顺序 #1 #2 ...；回复按 replyTo 找到它回答的是哪个问题
  const questionOrder = new Map<string, number>();
  const questionTexts = new Map<string, string>();
  let questionSeq = 0;
  for (const message of messages) {
    if (message.role === 'user' && message.id) {
      questionSeq += 1;
      questionOrder.set(message.id, questionSeq);
      questionTexts.set(
        message.id,
        message.content.length > 24 ? `${message.content.slice(0, 24)}…` : message.content
      );
    }
  }
  const displayMessages = groupMessagesForDisplay(messages);

  return (
    <div className="flex h-screen flex-col px-5 py-3">
      {dragging && (
        <div className="pointer-events-none fixed inset-0 z-40 flex items-center justify-center border-4 border-dashed border-primary bg-primary/10">
          <p className="rounded-xl bg-background/90 px-6 py-3 text-sm text-foreground">
            松开即可添加为会话附件
          </p>
        </div>
      )}
      {pendingPermission && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4">
          <div className="neural-card w-full max-w-2xl p-6">
            <div className="mb-4 flex items-start gap-3">
              <AlertTriangle className="mt-0.5 h-6 w-6 text-[#ffb347]" />
              <div>
                <h2 className="text-lg font-semibold text-foreground">
                  {pendingPermission.action === 'exit_plan_mode'
                    ? '计划待批准'
                    : '需要你的授权'}
                </h2>
                <p className="text-xs text-muted-foreground">
                  {pendingPermission.action === 'exit_plan_mode'
                    ? 'Cortexia 已读完相关文件，提交了下面的计划'
                    : 'Cortexia 想在 workspace 里执行本机操作'}
                </p>
              </div>
            </div>

            <div className="rounded-lg bg-background p-4">
              {pendingPermission.action === 'exit_plan_mode' ? (
                <pre className="max-h-96 overflow-auto whitespace-pre-wrap text-sm text-foreground">
                  {String(pendingPermission.details.plan ?? '(空计划)')}
                </pre>
              ) : (
                <>
                  <p className="mb-2 text-sm text-muted-foreground">
                    操作：
                    <span className="text-foreground">{pendingPermission.action}</span>
                  </p>
                  <pre className="max-h-48 overflow-auto whitespace-pre-wrap text-xs text-foreground">
                    {String(
                      pendingPermission.details.command ??
                        pendingPermission.details.path ??
                        pendingPermission.resource
                    )}
                  </pre>
                </>
              )}

              {pendingPermission.action === 'write_file' &&
                Boolean(pendingPermission.details.preview) && (
                  <div className="mt-3">
                    <p className="text-xs text-muted-foreground">写入预览</p>
                    <pre className="mt-1 max-h-32 overflow-auto whitespace-pre-wrap text-xs text-muted-foreground">
                      {String(pendingPermission.details.preview)}
                    </pre>
                  </div>
                )}

              {pendingPermission.risk === 'high' && (
                <p className="mt-3 text-sm text-[#ffb347]">
                  高风险：
                  {String(
                    pendingPermission.details.risk_reason ?? '这个操作需要人工确认'
                  )}
                </p>
              )}
            </div>

            {permissionError && (
              <p className="mt-3 text-sm text-[#ff4757]">{permissionError}</p>
            )}

            <div className="mt-5 flex flex-wrap gap-3">
              <button
                onClick={() => void answerPermission('once')}
                disabled={permissionBusy}
                className="rounded-lg bg-primary px-5 py-2.5 font-medium text-primary-foreground hover:bg-primary/90 disabled:opacity-50"
              >
                {pendingPermission.action === 'exit_plan_mode' ? '批准计划' : '允许一次'}
              </button>
              {pendingPermission.action !== 'exit_plan_mode' && (
                <button
                  onClick={() => void answerPermission('always')}
                  disabled={permissionBusy}
                  className="rounded-lg bg-muted px-5 py-2.5 font-medium text-muted-foreground hover:bg-primary/15 hover:text-primary disabled:opacity-50"
                >
                  总是允许
                </button>
              )}
              <button
                onClick={() => void answerPermission('reject')}
                disabled={permissionBusy}
                className="rounded-lg bg-[#ff4757]/10 px-5 py-2.5 font-medium text-[#ff4757] hover:bg-[#ff4757]/20 disabled:opacity-50"
              >
                {pendingPermission.action === 'exit_plan_mode' ? '继续规划' : '拒绝'}
              </button>
            </div>
            <p className="mt-3 text-xs text-muted-foreground">
              {pendingPermission.action === 'exit_plan_mode'
                ? '批准后模型开始执行；继续规划会让它保持只读，重新提交计划。'
                : '允许一次只执行当前操作；总是允许会记住这个精确操作。'}
            </p>
          </div>
        </div>
      )}

      <div className="mb-1.5 flex items-center gap-2 pr-32">
        <div className="flex items-center gap-2">
          <MessageSquare className="w-4 h-4 text-primary" />
          <h1 className="text-sm font-semibold leading-tight text-foreground">会话</h1>
        </div>
        <div className="ml-auto flex items-center gap-2">
          {questionOrder.size > 0 && (
            <div className="relative">
              <button
                onClick={() => setShowQuestionList((v) => !v)}
                title="快速跳到某个问题"
                className="flex items-center gap-1 rounded-md bg-muted px-2 py-1 text-xs text-muted-foreground hover:bg-primary hover:text-primary-foreground transition-all"
              >
                <span>问题 {questionOrder.size}</span>
                <ChevronDown className="w-3 h-3" />
              </button>
              {showQuestionList && (
                <>
                  <div
                    className="fixed inset-0 z-40"
                    onClick={() => setShowQuestionList(false)}
                  />
                  <div className="absolute right-0 top-full z-50 mt-1 w-72 rounded-lg border border-border bg-background shadow-lg">
                    <div className="max-h-80 overflow-y-auto p-1">
                      {[...questionOrder.entries()].map(([qid, no]) => (
                        <button
                          key={qid}
                          onClick={() => {
                            setShowQuestionList(false);
                            document
                              .getElementById(`q-${qid}`)
                              ?.scrollIntoView({ behavior: 'smooth', block: 'center' });
                          }}
                          className="flex w-full items-start gap-2 rounded-md px-2 py-1.5 text-left text-xs text-muted-foreground hover:bg-muted"
                        >
                          <span className="shrink-0 rounded bg-primary/15 px-1 text-[10px] text-primary">
                            #{no}
                          </span>
                          <span className="min-w-0 flex-1 truncate">
                            {questionTexts.get(qid) || ''}
                          </span>
                        </button>
                      ))}
                    </div>
                  </div>
                </>
              )}
            </div>
          )}
          <div className="relative">
            <button
              onClick={() => setShowSessionList((v) => !v)}
              title="切换会话（其他会话可同时在后台运行）"
              className="flex items-center gap-1 rounded-md bg-muted px-2 py-1 text-xs text-muted-foreground hover:bg-primary hover:text-primary-foreground transition-all"
            >
              <List className="w-3 h-3" />
              <span>会话</span>
              {runningIds.size > 0 && (
                <span className="rounded bg-[#00d4ff]/20 px-1 text-[10px] text-[#00d4ff]">
                  {runningIds.size} 运行中
                </span>
              )}
            </button>
            {showSessionList && (
              <>
                <div
                  className="fixed inset-0 z-40"
                  onClick={() => setShowSessionList(false)}
                />
                <div className="absolute right-0 top-full z-50 mt-1 w-80 rounded-lg border border-border bg-background shadow-lg">
                  <div className="max-h-96 overflow-y-auto p-1">
                    {sessionEntries.map((entry) => {
                      const active = entry.id === sessionId;
                      const running = runningIds.has(entry.id);
                      return (
                        <button
                          key={entry.id}
                          onClick={() => switchSession(entry.id)}
                          className={`flex w-full items-start gap-2 rounded-md px-2 py-1.5 text-left text-xs transition-all ${
                            active
                              ? 'bg-primary/15 text-foreground'
                              : 'text-muted-foreground hover:bg-muted'
                          }`}
                        >
                          <span
                            className={`mt-1 h-1.5 w-1.5 flex-shrink-0 rounded-full ${
                              running
                                ? 'animate-pulse bg-[#00d4ff]'
                                : active
                                  ? 'bg-primary'
                                  : 'bg-muted-foreground/40'
                            }`}
                          />
                          <span className="min-w-0 flex-1">
                            <span className="block truncate">
                              {entry.title || '未命名会话'}
                            </span>
                            <span className="block truncate font-mono text-[10px] text-muted-foreground/70">
                              {entry.id}
                            </span>
                          </span>
                          {running && (
                            <span className="flex-shrink-0 rounded bg-[#00d4ff]/15 px-1 text-[10px] text-[#00d4ff]">
                              运行中
                            </span>
                          )}
                        </button>
                      );
                    })}
                  </div>
                  <div className="border-t border-border p-1">
                    <button
                      onClick={() => {
                        setShowSessionList(false);
                        newSession();
                      }}
                      className="flex w-full items-center gap-1.5 rounded-md px-2 py-1.5 text-xs text-muted-foreground hover:bg-muted hover:text-foreground"
                    >
                      <Plus className="w-3 h-3" />
                      新会话
                    </button>
                  </div>
                </div>
              </>
            )}
          </div>
          {editingTitle ? (
            <>
              <input
                autoFocus
                value={titleDraft}
                onChange={(e) => setTitleDraft(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === 'Enter') saveSessionTitle();
                  if (e.key === 'Escape') setEditingTitle(false);
                }}
                maxLength={60}
                placeholder="给这个会话起个名字"
                className="w-56 rounded-md bg-muted px-2.5 py-1 text-xs text-foreground outline-none focus:ring-1 focus:ring-primary"
              />
              <button
                onClick={saveSessionTitle}
                title="保存"
                className="rounded-md bg-primary p-1 text-primary-foreground hover:bg-primary/90"
              >
                <Check className="w-3 h-3" />
              </button>
              <button
                onClick={() => setEditingTitle(false)}
                title="取消"
                className="rounded-md bg-muted p-1 text-muted-foreground hover:bg-primary/20"
              >
                <X className="w-3 h-3" />
              </button>
            </>
          ) : (
            <button
              onClick={() => {
                setTitleDraft(sessionTitle);
                setEditingTitle(true);
              }}
              title="点击给会话命名，结束时写进日志头部"
              className="flex items-center gap-1 rounded-md px-1.5 py-0.5 text-xs text-foreground hover:bg-muted"
            >
              <span className="max-w-56 truncate">
                {sessionTitle || '未命名会话'}
              </span>
              <Pencil className="w-3 h-3 text-muted-foreground" />
            </button>
          )}
          <span className="font-mono text-[11px] text-muted-foreground">
            {sessionId || '初始化中…'}
          </span>
          {emptyShells !== null && emptyShells > 0 && (
            <button
              onClick={() => void cleanupShells()}
              disabled={cleaning}
              title="删除没有正文的空壳会话日志，有正文的日志和当前会话都保留"
              className="flex items-center gap-1.5 rounded-lg bg-muted px-3 py-1.5 text-sm text-muted-foreground transition-all hover:bg-[#ff4757]/15 hover:text-[#ff4757] disabled:opacity-50"
            >
              <Trash2 className="w-3.5 h-3.5" />
              {cleaning ? '清理中…' : `清理空壳 ${emptyShells}`}
            </button>
          )}
        </div>
      </div>

      {backendWarning && (
        <div className="mb-4 rounded-xl border border-[#ffb347] bg-[#ffb347]/10 p-4">
          <div className="flex items-start gap-2">
            <AlertTriangle className="w-4 h-4 text-[#ffb347] mt-0.5" />
            <p className="text-sm text-[#ffb347]">{backendWarning}</p>
          </div>
        </div>
      )}

      {activeTasks.length > 0 || externalRuns.length > 0 ? (
        <div className="mb-2 rounded-xl border border-primary/25 bg-primary/5 px-3 py-2">
          <div className="mb-1.5 flex items-center gap-2 text-xs text-muted-foreground">
            <AtomLogo className="h-3.5 w-3.5 animate-pulse" />
            <span className="font-medium text-foreground">工作台</span>
            <span>
              {activeTasks.length + externalRuns.length} 个任务进行中
              {externalRuns.length > 0 ? `（${externalRuns.length} 个外部智能体）` : ''}
            </span>
            <span className="ml-auto text-[11px]">可以继续发新问题，完成后回答会挂到对应问题下</span>
          </div>
          <div className="flex flex-wrap gap-2">
            {externalRuns.map((run) => {
              const elapsed = Math.max(
                0,
                Math.round((Date.now() - new Date(run.started_at).getTime()) / 1000)
              );
              const last = run.last_step;
              return (
                <div
                  key={run.id}
                  className="min-w-[220px] max-w-[360px] flex-1 rounded-lg border border-[#00d4ff]/40 bg-background/70 p-2 text-xs"
                >
                  <span className="block truncate text-foreground">
                    监督 WorkBuddy：{run.task.length > 40 ? `${run.task.slice(0, 40)}…` : run.task}
                  </span>
                  <span className="mt-0.5 block truncate font-mono text-[11px] text-muted-foreground">
                    {run.id} · 已运行 {elapsed}s
                  </span>
                  <span className="mt-0.5 block truncate text-[11px] text-muted-foreground">
                    {last
                      ? `最近工具：${last.tool} ${last.input}`
                      : '等待外部智能体开始…'}
                  </span>
                  <button
                    onClick={() => void cancelExternalRun(run.id)}
                    className="mt-1.5 rounded bg-[#ff4757]/10 px-2 py-0.5 text-[11px] text-[#ff4757] hover:bg-[#ff4757]/20"
                  >
                    取消
                  </button>
                </div>
              );
            })}
            {activeTasks.map((task) => {
              const questionNo = questionOrder.get(task.questionId);
              const expanded = expandedTaskId === task.taskId;
              const lastEvent = task.liveEvents[task.liveEvents.length - 1];
              const elapsed = Math.max(
                0,
                Math.round((Date.now() - task.startedAt) / 1000)
              );
              return (
                <div
                  key={task.taskId}
                  className={`min-w-[220px] max-w-[360px] flex-1 rounded-lg border bg-background/70 p-2 text-xs ${
                    expanded ? 'border-primary' : 'border-border'
                  }`}
                >
                  <button
                    onClick={() => setExpandedTaskId(expanded ? null : task.taskId)}
                    className="flex w-full items-start gap-1.5 text-left"
                  >
                    {expanded ? (
                      <ChevronDown className="mt-0.5 h-3 w-3 shrink-0 text-muted-foreground" />
                    ) : (
                      <ChevronRight className="mt-0.5 h-3 w-3 shrink-0 text-muted-foreground" />
                    )}
                    <span className="min-w-0 flex-1">
                      <span className="block truncate text-foreground">
                        {questionNo !== undefined ? `#${questionNo} ` : ''}
                        {task.message.length > 40 ? `${task.message.slice(0, 40)}…` : task.message}
                      </span>
                      <span className="mt-0.5 block truncate text-[11px] text-muted-foreground">
                        {task.liveEvents.length === 0
                          ? '正在思考…'
                          : lastEvent?.type === 'tool_start'
                            ? `→ ${toolLabel(lastEvent.tool)} ${toolDetail(lastEvent.input)}`
                            : lastEvent?.type === 'tool_progress'
                              ? `↻ ${toolLabel(lastEvent.tool)} ${lastEvent.message || lastEvent.phase || ''}`
                            : lastEvent?.type === 'phase'
                              ? `◆ ${PHASE_LABELS[lastEvent.phase || ''] || lastEvent.phase}`
                              : lastEvent?.type === 'llm'
                                ? `◇ ${lastEvent.stage?.replace(/^操作 /, '') || 'LLM'}`
                                : `处理中 · ${task.liveEvents.length} 条事件`}
                      </span>
                    </span>
                    <span className="shrink-0 text-[11px] text-muted-foreground">{elapsed}s</span>
                  </button>
                  <button
                    onClick={(e) => {
                      e.stopPropagation();
                      void cancelTask(task.taskId);
                    }}
                    className="mt-1.5 rounded bg-[#ff4757]/10 px-2 py-0.5 text-[11px] text-[#ff4757] hover:bg-[#ff4757]/20"
                  >
                    取消
                  </button>
                  {expanded && task.liveEvents.length > 0 && (
                    <ProcessList events={task.liveEvents} />
                  )}
                </div>
              );
            })}
          </div>
        </div>
      ) : null}

      <div className="flex min-h-0 flex-1 flex-col">
          <div className="neural-card no-hover flex min-h-0 flex-1 flex-col p-0 overflow-hidden">
            <div ref={scrollRef} className="flex-1 overflow-y-auto p-4 space-y-3">
              {sparks.map((spark) => (
                <div
                  key={spark.item_id}
                  className="rounded-xl border border-primary/40 bg-primary/5 p-3"
                >
                  <div className="flex items-start gap-2">
                    <Sparkles className="mt-0.5 h-4 w-4 flex-shrink-0 text-primary" />
                    <p className="min-w-0 flex-1 whitespace-pre-wrap text-sm leading-relaxed text-foreground">
                      {spark.plain}
                    </p>
                    <button
                      onClick={() => void handleSparkDismiss(spark)}
                      disabled={sparkBusy === spark.item_id}
                      className="text-muted-foreground transition-colors hover:text-foreground disabled:opacity-50"
                      title="忽略这条火花"
                    >
                      <X className="h-3.5 w-3.5" />
                    </button>
                  </div>
                  <div className="mt-2 flex items-center gap-2 pl-6">
                    <button
                      onClick={() => void handleSparkSave(spark)}
                      disabled={sparkBusy === spark.item_id}
                      className="rounded-lg bg-primary px-3 py-1.5 text-xs font-medium text-primary-foreground hover:bg-primary/90 disabled:opacity-50"
                    >
                      火花
                    </button>
                    {spark.saved && (
                      <span className="text-xs text-muted-foreground">已在火花专区</span>
                    )}
                  </div>
                </div>
              ))}
              {awaySummary && (
                <div className="rounded-xl border border-primary/30 bg-primary/5 p-3">
                  <div className="flex items-start gap-2">
                    <Sparkles className="mt-0.5 h-4 w-4 flex-shrink-0 text-primary" />
                    <p className="min-w-0 flex-1 whitespace-pre-wrap text-sm leading-relaxed text-foreground">
                      {awaySummary}
                    </p>
                    <button
                      onClick={() => setAwaySummary('')}
                      className="text-muted-foreground transition-colors hover:text-foreground"
                      title="关闭"
                    >
                      <X className="h-3.5 w-3.5" />
                    </button>
                  </div>
                </div>
              )}
              {displayMessages.length === 0 ? (
                <div className="flex h-full flex-col items-center justify-center text-center">
                  <Sparkles className="w-14 h-14 text-primary/30 mb-4" />
                  <p className="text-foreground font-medium mb-2">
                    开始一段新的对话
                  </p>
                  <p className="text-sm text-muted-foreground mb-6">
                    对话会自动写入会话日志，结束后可做三层提取
                  </p>
                  <div className="flex flex-wrap justify-center gap-2 max-w-2xl">
                    {SUGGESTIONS.map((suggestion) => (
                      <button
                        key={suggestion}
                        onClick={() => setInput(suggestion)}
                        className="px-3 py-2 rounded-lg bg-muted text-sm text-muted-foreground hover:bg-primary/15 hover:text-primary transition-all"
                      >
                        {suggestion}
                      </button>
                    ))}
                  </div>
                </div>
              ) : (
                displayMessages.map((message, index) => {
                  const isUser = message.role === 'user';
                  const questionNumber = message.replyTo
                    ? questionOrder.get(message.replyTo)
                    : undefined;
                  const questionText = message.replyTo
                    ? questionTexts.get(message.replyTo)
                    : undefined;
                  return (
                    <div
                      key={`${message.time}-${index}`}
                      id={isUser && message.id ? `q-${message.id}` : undefined}
                      className={`flex ${isUser ? 'justify-end' : 'justify-start'}`}
                    >
                      <div className={isUser ? 'max-w-[80%]' : 'w-full max-w-5xl'}>
                        <div className="flex items-start gap-2">
                          {!isUser && (
                            <AtomLogo className="w-4 h-4 flex-shrink-0 mt-0.5" />
                          )}
                          <div className="min-w-0 flex-1">
                            {!isUser && questionNumber !== undefined && (
                              <button
                                onClick={() =>
                                  message.replyTo &&
                                  document
                                    .getElementById(`q-${message.replyTo}`)
                                    ?.scrollIntoView({ behavior: 'smooth', block: 'center' })
                                }
                                title="跳到对应的问题"
                                className="mb-1 flex max-w-full items-center gap-1 rounded-md bg-primary/10 px-2 py-0.5 text-[11px] text-primary hover:bg-primary/20"
                              >
                                <span className="shrink-0">回复 #{questionNumber}</span>
                                {questionText && (
                                  <span className="truncate text-primary/80">
                                    · {questionText}
                                  </span>
                                )}
                              </button>
                            )}
                            <div
                              className={
                                isUser
                                  ? 'rounded-xl bg-primary/12 px-3 py-2 shadow-[0_2px_10px_rgba(0,212,255,0.12)] border border-primary/25'
                                  : ''
                              }
                            >
                              <p
                                className={`text-foreground whitespace-pre-wrap break-words ${
                                  isUser ? 'text-sm leading-snug' : 'text-base leading-relaxed'
                                }`}
                              >
                                {message.content}
                              </p>
                              {message.files && message.files.length > 0 && (
                                <div className="mt-1.5 flex flex-wrap gap-1">
                                  {message.files.map((name) => (
                                    <span
                                      key={name}
                                      className="flex items-center gap-1 rounded bg-background/70 px-1.5 py-0.5 text-[11px] text-muted-foreground"
                                    >
                                      <FileText className="h-3 w-3" />
                                      {name}
                                    </span>
                                  ))}
                                </div>
                              )}
                            </div>
                            <div
                              className={`mt-1 flex flex-wrap items-center gap-2 text-[11px] text-muted-foreground ${
                                isUser ? 'justify-end' : ''
                              }`}
                            >
                              {isUser && message.id && questionOrder.get(message.id) !== undefined && (
                                <span className="rounded bg-muted px-1.5 py-0.5 text-muted-foreground">
                                  #{questionOrder.get(message.id)}
                                </span>
                              )}
                              <span>{fmtTime(message.time)}</span>
                              {message.intent?.task_type && (
                                <span className="px-1.5 py-0.5 rounded bg-primary/10 text-primary">
                                  {message.intent.task_type}
                                  {message.intent.action ? ` / ${message.intent.action}` : ''}
                                  {typeof message.intent.confidence === 'number'
                                    ? ` · ${Math.round(message.intent.confidence * 100)}%`
                                    : ''}
                                </span>
                              )}
                            </div>
                            {!isUser && message.process && message.process.length > 0 && (
                              <details className="mt-1 rounded-lg bg-muted/50 px-3 py-2 text-xs text-muted-foreground">
                                <summary className="cursor-pointer select-none">
                                  处理过程（{message.process.length} 条）
                                </summary>
                                <ProcessList events={message.process} />
                              </details>
                            )}
                          </div>
                        </div>
                      </div>
                    </div>
                  );
                })
              )}

              {error && (
                <div className="rounded-xl border border-[#ff4757] bg-[#ff4757]/10 p-4">
                  <div className="flex items-start gap-2">
                    <AlertTriangle className="w-4 h-4 text-[#ff4757] mt-0.5" />
                    <p className="text-sm text-[#ff4757]">{error}</p>
                  </div>
                </div>
              )}
            </div>

            <div className="border-t border-border p-2.5">
              {chatFiles.length > 0 && (
                <div className="mb-1.5 flex flex-wrap gap-1.5">
                  {chatFiles.map((file) => (
                    <span
                      key={file.path}
                      className="flex items-center gap-1 rounded-md bg-primary/10 px-2 py-1 text-[11px] text-primary"
                    >
                      <FileText className="h-3 w-3" />
                      <span className="max-w-[220px] truncate">{file.name}</span>
                      <button
                        onClick={() =>
                          setChatFiles((prev) => prev.filter((f) => f.path !== file.path))
                        }
                        className="ml-0.5 text-primary/70 hover:text-[#ff4757]"
                        title="移除附件"
                      >
                        ×
                      </button>
                    </span>
                  ))}
                </div>
              )}
              <div className="flex items-end gap-2">
                <textarea
                  value={input}
                  onChange={(e) => setInput(e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter' && !e.shiftKey) {
                      e.preventDefault();
                      void send();
                    }
                  }}
                  placeholder="输入你的想法…（Enter 发送，Shift+Enter 换行；可拖入文件）"
                  rows={2}
                  className="flex-1 resize-none rounded-lg border-2 border-border bg-background px-3 py-2 text-sm text-foreground focus:border-primary focus:outline-none"
                />
                <button
                  onClick={() => void send()}
                  disabled={(!input.trim() && chatFiles.length === 0) || !sessionId}
                  className="flex items-center gap-1.5 rounded-lg bg-primary px-4 py-2.5 text-sm text-primary-foreground transition-all hover:bg-primary/90 disabled:opacity-40"
                >
                  <Send className="w-4 h-4" />
                  <span className="font-medium">发送</span>
                </button>
              </div>

              <div className="mt-2 flex flex-wrap items-center gap-1.5 text-[11px] text-muted-foreground">
                <span
                  className={`flex items-center gap-1.5 rounded-md px-2 py-1 ${
                    status === 'ready'
                      ? 'bg-[#00ff88]/10 text-[#00ff88]'
                      : status === 'starting'
                        ? 'bg-[#ffb347]/10 text-[#ffb347]'
                        : 'bg-[#ff4757]/10 text-[#ff4757]'
                  }`}
                  title={statusError ?? undefined}
                >
                  <span
                    className={`w-1.5 h-1.5 rounded-full ${
                      status === 'ready'
                        ? 'bg-[#00ff88]'
                        : status === 'starting'
                          ? 'bg-[#ffb347] animate-pulse'
                          : 'bg-[#ff4757]'
                    }`}
                  />
                  {statusText}
                </span>
                <button
                  onClick={() => void checkStatus()}
                  title="刷新后端状态"
                  className="rounded-md bg-muted p-1 text-muted-foreground hover:bg-primary hover:text-primary-foreground transition-all"
                >
                  <RefreshCw className="w-3 h-3" />
                </button>
                <button
                  onClick={newSession}
                  title="新会话"
                  className="flex items-center gap-1 rounded-md bg-muted px-2 py-1 text-muted-foreground hover:bg-primary hover:text-primary-foreground transition-all"
                >
                  <Plus className="w-3 h-3" />
                  <span className="font-medium">新会话</span>
                </button>
                <button
                  onClick={() => void attachChatFiles()}
                  title="给当前对话添加附件（Excel/Word/PDF/文本）"
                  className="flex items-center gap-1 rounded-md border border-border px-2 py-1 text-foreground hover:border-primary hover:text-primary"
                >
                  <FileText className="h-3 w-3" />
                  附件
                </button>
                <label className="flex items-center gap-1.5">
                  <span>本机工具</span>
                  <select
                    value={toolMode}
                    onChange={(e) => {
                      const next = e.target.value as ToolMode;
                      setToolMode(next);
                      window.localStorage.setItem(TOOL_MODE_KEY, next);
                    }}
                    className="rounded-md border border-border bg-background px-1.5 py-0.5 text-foreground focus:border-primary focus:outline-none"
                  >
                    <option value="off">关闭</option>
                    <option value="readonly">只读</option>
                    <option value="ask">每次确认</option>
                    <option value="auto">自动执行</option>
                    <option value="trust">完全信任（Esc 中止）</option>
                  </select>
                </label>
                <label
                  className={`flex items-center gap-1.5 ${
                    toolMode === 'off' ? 'opacity-40' : ''
                  }`}
                  title="开启后模型只能读取，先提交计划等你批准再动手"
                >
                  <input
                    type="checkbox"
                    checked={planMode}
                    disabled={toolMode === 'off'}
                    onChange={(e) => setPlanMode(e.target.checked)}
                    className="h-3 w-3 accent-primary"
                  />
                  <span>先出计划</span>
                </label>
                <span className="ml-auto truncate text-right">
                  {planMode && toolMode !== 'off'
                    ? '计划模式：只读待批准'
                    : toolMode === 'off'
                      ? '不碰本机文件'
                      : toolMode === 'readonly'
                        ? '只读文件'
                        : toolMode === 'ask'
                            ? '写入需确认'
                            : toolMode === 'trust'
                              ? '不弹窗，按 Esc 中止'
                              : '自动执行'}
                </span>
              </div>
              {attachNotice && (
                <p className="mt-1 text-[11px] text-primary">{attachNotice}</p>
              )}
            </div>
          </div>
        </div>
    </div>
  );
}
