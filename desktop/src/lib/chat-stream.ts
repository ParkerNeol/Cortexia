export interface IntentInfo {
  task_type?: string;
  action?: string;
  confidence?: number;
}

export interface LiveEvent {
  type: string;
  tool?: string;
  input?: Record<string, unknown>;
  ok?: boolean;
  preview?: string;
  step?: number;
  max?: number;
  phase?: string;
  detail?: string;
  backend?: string;
  model?: string;
  tier?: string;
  ms?: number;
  tokens?: number;
  stage?: string;
  subagent?: number | boolean;
  // 工具运行时 v2 事件字段
  run_id?: string;
  status?: string;
  duration_ms?: number;
  summary?: string;
  evidence_ok?: boolean | null;
  message?: string;
  current?: number | null;
  total?: number | null;
  pct?: number | null;
  // 长程任务状态事件
  task?: {
    id?: string;
    title?: string;
    status?: string;
    no_progress_steps?: number;
    gate?: { summary?: string; remaining?: string[] };
  };
  // 阶段成果汇报事件
  task_id?: string;
  text?: string;
  done?: number;
  reports?: { id?: string; title?: string; note?: string }[];
}

export interface TaskSnapshot {
  taskId: string;
  sessionId: string;
  questionId: string;
  message: string;
  startedAt: number;
  active: boolean;
  liveEvents: LiveEvent[];
  finalResponse: string | null;
  finalIntent: IntentInfo | null;
  error: string | null;
  /** 是否被用户主动取消 */
  cancelled?: boolean;
  /** 回复是否已经投递进会话消息列表 */
  delivered: boolean;
}

/**
 * 任务流式控制（模块级，不随页面卸载销毁）。
 *
 * 一个会话可以同时跑多个任务：每个任务一个 taskId（等于对应问题的 questionId），
 * 各自独立的 fetch 流。会话页按 sessionId 订阅，工作台展示运行中的任务，
 * 任务完成后由页面把回复挂回它对应的问题下面。
 *
 * 页面卸载时 fetch 流仍在后端跑，任务状态留在模块里；切回来重新订阅即可接上。
 */

type Listener = (taskId: string, snap: TaskSnapshot) => void;

const tasks = new Map<string, TaskSnapshot>();
const controllers = new Map<string, AbortController>();
const listeners = new Set<Listener>();
const MAX_TASKS = 60;

function taskKey(taskId: string): string {
  return `cortexia.web.task.${taskId}`;
}

function tasksIndexKey(sessionId: string): string {
  return `cortexia.web.tasks.${sessionId}`;
}

function persistSnapshot(snap: TaskSnapshot): void {
  try {
    if (!snap.active && snap.delivered) {
      window.localStorage.removeItem(taskKey(snap.taskId));
      return;
    }
    window.localStorage.setItem(taskKey(snap.taskId), JSON.stringify(snap));
  } catch {
    // 存不下就靠内存态继续
  }
}

function rememberInIndex(snap: TaskSnapshot): void {
  try {
    const key = tasksIndexKey(snap.sessionId);
    const raw = window.localStorage.getItem(key);
    const ids: string[] = Array.isArray(raw ? JSON.parse(raw) : []) ? JSON.parse(raw ?? '[]') : [];
    if (!ids.includes(snap.taskId)) {
      ids.push(snap.taskId);
      window.localStorage.setItem(key, JSON.stringify(ids.slice(-MAX_TASKS)));
    }
  } catch {
    // 索引失败不影响任务
  }
}

/** 从 localStorage 恢复某会话留下的任务（整页重载后把进行中的标记为中断）。 */
function restoreSessionTasks(sessionId: string): void {
  try {
    const raw = window.localStorage.getItem(tasksIndexKey(sessionId));
    const ids = raw ? (JSON.parse(raw) as unknown) : [];
    if (!Array.isArray(ids)) return;
    for (const id of ids) {
      if (typeof id !== 'string' || tasks.has(id)) continue;
      const savedRaw = window.localStorage.getItem(taskKey(id));
      if (!savedRaw) continue;
      const data = JSON.parse(savedRaw) as TaskSnapshot;
      if (!data || typeof data !== 'object' || !data.taskId) continue;
      const interrupted = Boolean(data.active);
      tasks.set(id, {
        ...data,
        active: false,
        error: interrupted
          ? '页面刷新或窗口重建，上一次回复已中断，可以重新发送'
          : data.error ?? null,
      });
      if (interrupted) window.localStorage.removeItem(taskKey(id));
    }
  } catch {
    // 损坏的记录忽略
  }
}

function notify(taskId: string): void {
  const snap = tasks.get(taskId);
  if (!snap) return;
  persistSnapshot(snap);
  const copy = { ...snap };
  for (const fn of listeners) fn(taskId, copy);
}

export function getTask(taskId: string): TaskSnapshot | null {
  return tasks.get(taskId) ?? null;
}

export function listSessionTasks(sessionId: string): TaskSnapshot[] {
  restoreSessionTasks(sessionId);
  return Array.from(tasks.values())
    .filter((t) => t.sessionId === sessionId)
    .sort((a, b) => a.startedAt - b.startedAt);
}

export function markTaskDelivered(taskId: string): void {
  const snap = tasks.get(taskId);
  if (!snap) return;
  snap.delivered = true;
  persistSnapshot(snap);
}

/** 用户主动取消任务：断开前端流，并立即给一个明确的“已中断”结果。 */
export function cancelStream(taskId: string): void {
  const ctrl = controllers.get(taskId);
  if (ctrl) {
    try {
      ctrl.abort();
    } catch {
      // 已结束的 controller 忽略
    }
    controllers.delete(taskId);
  }
  const snap = tasks.get(taskId);
  if (!snap || !snap.active) return;
  snap.active = false;
  snap.cancelled = true;
  if (snap.finalResponse == null) snap.finalResponse = '已中断当前操作。';
  snap.error = null;
  notify(taskId);
}

/** 丢弃某个会话已结束的任务状态（会话列表历史清理时用） */
export function clearSessionTasks(sessionId: string): void {
  for (const [id, snap] of tasks) {
    if (snap.sessionId === sessionId && !snap.active) tasks.delete(id);
  }
  try {
    window.localStorage.removeItem(tasksIndexKey(sessionId));
  } catch {
    // 忽略
  }
}

export function subscribe(fn: Listener): () => void {
  listeners.add(fn);
  return () => listeners.delete(fn);
}

export interface StartOptions {
  taskId: string;
  questionId: string;
  message: string;
  sessionId: string;
  toolMode: string;
  planMode: boolean;
  history: { role: string; content: string }[];
  files: string[];
}

export function startStream(opts: StartOptions): void {
  const snap: TaskSnapshot = {
    taskId: opts.taskId,
    sessionId: opts.sessionId,
    questionId: opts.questionId,
    message: opts.message,
    startedAt: Date.now(),
    active: true,
    liveEvents: [],
    finalResponse: null,
    finalIntent: null,
    error: null,
    delivered: false,
  };
  tasks.set(opts.taskId, snap);
  // 控制内存里保留的任务数（丢掉最早的已结束任务）
  if (tasks.size > MAX_TASKS * 2) {
    for (const [id, item] of tasks) {
      if (tasks.size <= MAX_TASKS) break;
      if (!item.active) tasks.delete(id);
    }
  }
  rememberInIndex(snap);
  // 立即通知：首包 SSE 可能要几十秒才到，不先通知页面会以为没反应
  notify(opts.taskId);
  void runStream(opts);
}

async function runStream(opts: StartOptions): Promise<void> {
  const { taskId } = opts;
  const st = tasks.get(taskId);
  if (!st) return;
  const ctrl = new AbortController();
  controllers.set(taskId, ctrl);
  try {
    const res = await fetch('/api/chat/stream', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      signal: ctrl.signal,
      body: JSON.stringify({
        message: opts.message,
        sessionId: opts.sessionId,
        questionId: opts.questionId,
        toolMode: opts.toolMode,
        planMode: opts.planMode,
        history: opts.history,
        files: opts.files,
      }),
    });
    if (!res.ok || !res.body) {
      let message = `请求失败 (${res.status})`;
      try {
        const json = (await res.json()) as { error?: string };
        message = json.error ?? message;
      } catch {
        // 非 JSON 错误体，沿用状态码
      }
      throw new Error(message);
    }

    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buffer = '';
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });

      // SSE 事件以空行分隔
      const parts = buffer.split('\n\n');
      buffer = parts.pop() ?? '';
      for (const part of parts) {
        const line = part.trim();
        if (!line.startsWith('data:')) continue;
        const payload = line.slice(5).trim();
        if (!payload) continue;
        let event: LiveEvent & { response?: string; intent?: IntentInfo | null; error?: string };
        try {
          event = JSON.parse(payload);
        } catch {
          continue;
        }
        if (event.type === 'response') {
          st.finalResponse = event.response ?? '';
          st.finalIntent = event.intent ?? null;
        } else if (event.type === 'error') {
          throw new Error(event.error ?? '后端出错');
        } else {
          st.liveEvents = [...st.liveEvents, event];
        }
      }
      if (parts.length > 0) notify(taskId);
    }

    st.active = false;
  } catch (err) {
    st.active = false;
    if (ctrl.signal.aborted || st.cancelled) {
      st.cancelled = true;
      if (st.finalResponse == null) st.finalResponse = '已中断当前操作。';
      st.error = null;
    } else {
      st.error = err instanceof Error ? err.message : String(err);
    }
  } finally {
    if (controllers.get(taskId) === ctrl) controllers.delete(taskId);
    notify(taskId);
  }
}
