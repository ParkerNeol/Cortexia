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
}

export interface StreamSnapshot {
  active: boolean;
  liveEvents: LiveEvent[];
  finalResponse: string | null;
  finalIntent: IntentInfo | null;
  error: string | null;
  /** 流结束但页面当时不在，等下次挂载时投递的最终回复 */
  pending: { response: string; intent: IntentInfo | null } | null;
}

/**
 * 聊天流式控制（模块级，不随页面卸载销毁）。
 *
 * 会话页组件在路由切换时会卸载，但 fetch 流还在后端跑。这里把状态放模块级，
 * 页面只是订阅者：切走时流继续累积，回来时重订阅接上；流在页面不在时结束，
 * 最终回复存进 pending，回挂载后由页面投递进消息列表。
 */

type Listener = (sessionId: string, snap: StreamSnapshot) => void;

const streams = new Map<string, StreamSnapshot>();
const listeners = new Set<Listener>();

function persistKey(sessionId: string): string {
  return `cortexia.web.stream.${sessionId}`;
}

/** 模块启动时恢复上次（整页重载）留下的流快照。
 *
 * 注意：整页重载后旧的 fetch 流已经死了，持久化的 active:true 不可能再
 * 由原循环改写回 false——必须在这里强制视为中断，否则页面永远卡在
 * “Cortexia 正在思考…”。只有 pending（已完成的回复）能跨重载投递。
 */
function restoreStream(sessionId: string): void {
  if (streams.has(sessionId)) return;
  try {
    const raw = window.localStorage.getItem(persistKey(sessionId));
    if (!raw) return;
    const data = JSON.parse(raw) as StreamSnapshot;
    if (!data || typeof data !== 'object') return;
    const interrupted = Boolean(data.active);
    streams.set(sessionId, {
      active: false,
      liveEvents: [],
      finalResponse: data.finalResponse ?? null,
      finalIntent: data.finalIntent ?? null,
      error: interrupted
        ? '页面刷新或窗口重建，上一次回复已中断，可以重新发送'
        : data.error ?? null,
      pending: interrupted ? null : data.pending ?? null,
    });
    if (interrupted) window.localStorage.removeItem(persistKey(sessionId));
  } catch {
    // 损坏的记录忽略
  }
}

function snapshotOf(sessionId: string): StreamSnapshot {
  return (
    streams.get(sessionId) ?? {
      active: false,
      liveEvents: [],
      finalResponse: null,
      finalIntent: null,
      error: null,
      pending: null,
    }
  );
}

function notify(sessionId: string) {
  const snap = { ...snapshotOf(sessionId) };
  try {
    window.localStorage.setItem(persistKey(sessionId), JSON.stringify(snap));
  } catch {
    // 存不下就靠内存态继续
  }
  for (const fn of listeners) fn(sessionId, snap);
}

export function getStream(sessionId: string): StreamSnapshot {
  restoreStream(sessionId);
  return snapshotOf(sessionId);
}

/** 投递页面不在时结束的那条回复。投递过返回 null。 */
export function consumePending(sessionId: string):
  | { response: string; intent: IntentInfo | null }
  | null {
  restoreStream(sessionId);
  const st = streams.get(sessionId);
  // pending 取走即置空，本身就是一次性标记；不要再按 sessionId 记「已投递」，
  // 否则同一会话第二次「切页期间完成的回复」会被吞掉。
  if (!st?.pending) return null;
  const reply = st.pending;
  st.pending = null;
  try {
    window.localStorage.removeItem(persistKey(sessionId));
  } catch {
    // 清理失败不影响投递
  }
  return reply;
}

export function subscribe(fn: Listener): () => void {
  listeners.add(fn);
  return () => listeners.delete(fn);
}

export interface StartOptions {
  message: string;
  sessionId: string;
  toolMode: string;
  planMode: boolean;
  history: { role: string; content: string }[];
  files: string[];
}

export function startStream(opts: StartOptions): void {
  streams.set(opts.sessionId, {
    active: true,
    liveEvents: [],
    finalResponse: null,
    finalIntent: null,
    error: null,
    pending: null,
  });
  // 立即通知：首包 SSE 可能要几十秒才到，不先通知页面会以为没反应
  notify(opts.sessionId);
  void runStream(opts);
}

async function runStream(opts: StartOptions): Promise<void> {
  const { sessionId } = opts;
  const st = streams.get(sessionId);
  if (!st) return;
  try {
    const res = await fetch('/api/chat/stream', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        message: opts.message,
        sessionId,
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
      if (parts.length > 0) notify(sessionId);
    }

    st.active = false;
    if (st.finalResponse != null) {
      st.pending = { response: st.finalResponse, intent: st.finalIntent };
    }
  } catch (err) {
    st.active = false;
    st.error = err instanceof Error ? err.message : String(err);
  } finally {
    notify(sessionId);
  }
}
