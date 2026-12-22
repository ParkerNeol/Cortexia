import fs from 'node:fs';
import path from 'node:path';
import { spawn } from 'node:child_process';
import { CORTEXIA_ROOT } from './cortexia';

export const CORTEXIA_API_URL =
  process.env.CORTEXIA_API_URL ?? 'http://127.0.0.1:8765';

interface BackendState {
  promise?: Promise<void>;
  child?: ReturnType<typeof spawn>;
}

const globalStore = globalThis as typeof globalThis & {
  __cortexiaBackend?: BackendState;
};
globalStore.__cortexiaBackend ??= {};

/**
 * Desktop 壳由 Electron 主进程负责拉起 Python API，BFF 不再重复启动，
 * 避免出现两个解释器抢 8765 端口。
 */
const MANAGED_EXTERNALLY = process.env.CORTEXIA_MANAGED_BACKEND === '1';

async function ping(): Promise<boolean> {
  try {
    const res = await fetch(`${CORTEXIA_API_URL}/health`, {
      cache: 'no-store',
      signal: AbortSignal.timeout(1500),
    });
    return res.ok;
  } catch {
    return false;
  }
}

async function startBackend(): Promise<void> {
  if (MANAGED_EXTERNALLY) {
    const deadline = Date.now() + 45_000;
    while (Date.now() < deadline) {
      if (await ping()) return;
      await new Promise((resolve) => setTimeout(resolve, 500));
    }
    throw new Error('Cortexia API 未就绪，请查看 .cortexia/desktop_api.log');
  }

  const python = process.env.CORTEXIA_PYTHON || 'python';
  const logFile = path.join(CORTEXIA_ROOT, '.cortexia', 'web_chat_backend.log');
  fs.mkdirSync(path.dirname(logFile), { recursive: true });
  // 每次启动后端重建日志，避免旧的认证错误一直触发界面警告
  const out = fs.openSync(logFile, 'w');

  const child = spawn(python, ['cortexia_api.py', '--port', '8765'], {
    cwd: CORTEXIA_ROOT,
    windowsHide: true,
    stdio: ['ignore', out, out],
    env: { ...process.env, PYTHONIOENCODING: 'utf-8', PYTHONUTF8: '1' },
  });

  const state = globalStore.__cortexiaBackend!;
  state.child = child;
  child.on('exit', () => {
    state.promise = undefined;
    state.child = undefined;
  });

  const deadline = Date.now() + 45_000;
  while (Date.now() < deadline) {
    await new Promise((resolve) => setTimeout(resolve, 500));
    if (child.exitCode !== null) {
      throw new Error(
        'Cortexia API 启动失败，请查看 .cortexia/web_chat_backend.log'
      );
    }
    if (await ping()) return;
  }
  throw new Error('Cortexia API 启动超时，请查看 .cortexia/web_chat_backend.log');
}

/**
 * 确保 Python 聊天后端在运行。已在运行则直接返回；
 * 否则在后台拉起 cortexia_api.py，最多等待 45 秒。
 */
export async function ensureBackend(): Promise<void> {
  if (await ping()) return;
  const state = globalStore.__cortexiaBackend!;
  if (!state.promise) {
    state.promise = startBackend().catch((error) => {
      state.promise = undefined;
      throw error;
    });
  }
  return state.promise;
}

/**
 * 从后端日志尾部推断明显的配置问题（例如主后端密钥过期）。
 * 只用于界面提示，不影响聊天本身。
 */
export function backendLogWarning(): string | null {
  try {
    const logFile = path.join(CORTEXIA_ROOT, '.cortexia', 'web_chat_backend.log');
    const stat = fs.statSync(logFile);
    const configFile = path.join(CORTEXIA_ROOT, '.cortexia', 'config.json');
    // 配置比日志新，说明用户刚保存过供应商配置，先不提示旧错误
    if (fs.statSync(configFile).mtimeMs > stat.mtimeMs) return null;
    const size = Math.min(stat.size, 8000);
    const fd = fs.openSync(logFile, 'r');
    const buffer = Buffer.alloc(size);
    fs.readSync(fd, buffer, 0, size, Math.max(stat.size - size, 0));
    fs.closeSync(fd);

    const lines = buffer.toString('utf8').split(/\r?\n/);

    // 只看最近一次 /chat 请求附近的日志，避免旧错误一直触发提示
    let lastChat = -1;
    for (let i = lines.length - 1; i >= 0; i -= 1) {
      if (lines[i].includes('POST /chat')) {
        lastChat = i;
        break;
      }
    }
    if (lastChat === -1) return null;

    const block = lines.slice(Math.max(0, lastChat - 40), lastChat + 1).join('\n');
    if (!/HTTP\s+401|API key has expired|认证错误/.test(block)) return null;

    const nameMatch = block.match(/后端 \d+\/\d+ \(([^)]+)\)/);
    const name = nameMatch?.[1]?.trim();
    return name && name !== '?'
      ? `供应商「${name}」认证失败（密钥可能已过期或认证字段不对），该后端会被跳过。`
      : '有 LLM 后端认证失败（密钥可能已过期），该后端会被跳过。';
  } catch {
    // 没有日志或读取失败时静默
  }
  return null;
}

export interface ChatIntent {
  task_type?: string;
  action?: string;
  needs_tools?: boolean;
  confidence?: number;
}

export interface ChatResult {
  response: string;
  session_id: string;
  intent?: ChatIntent | null;
  cloud_result?: unknown;
}

export interface ChatHistoryItem {
  role: 'user' | 'assistant';
  content: string;
}

export type ToolMode = 'off' | 'readonly' | 'ask' | 'auto' | 'trust';

export interface PendingPermission {
  id: string;
  action: string;
  resource: string;
  details: Record<string, unknown>;
  risk: string;
  scope?: string | null;
  created_at: number;
}

export async function chatWithCortexia(
  message: string,
  sessionId: string,
  history: ChatHistoryItem[] = [],
  toolMode: ToolMode = 'off',
  planMode: boolean = false,
  files: string[] = []
): Promise<ChatResult> {
  await ensureBackend();
  const res = await fetch(`${CORTEXIA_API_URL}/chat`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      message,
      session_id: sessionId,
      log_session: true,
      allow_tools: toolMode !== 'off',
      tool_mode: toolMode,
      plan_mode: planMode,
      history: history.slice(-20),
      files,
    }),
    signal: AbortSignal.timeout(180_000),
  });

  const text = await res.text();
  let json: ChatResult & { detail?: unknown };
  try {
    json = JSON.parse(text) as ChatResult & { detail?: unknown };
  } catch {
    throw new Error(
      `聊天后端返回 ${res.status}：${text.slice(0, 200) || '(空响应)'}`
    );
  }

  if (!res.ok) {
    throw new Error(
      typeof json.detail === 'string' ? json.detail : `聊天后端返回 ${res.status}`
    );
  }
  return json;
}

export async function awaySummaryWithCortexia(
  sessionId: string,
  history: ChatHistoryItem[] = []
): Promise<string> {
  await ensureBackend();
  const res = await fetch(`${CORTEXIA_API_URL}/away/summary`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      session_id: sessionId,
      history: history.slice(-60),
    }),
    signal: AbortSignal.timeout(60_000),
  });
  const text = await res.text();
  let json: { summary?: unknown; detail?: unknown };
  try {
    json = JSON.parse(text) as { summary?: unknown; detail?: unknown };
  } catch {
    throw new Error(
      `离开摘要后端返回 ${res.status}：${text.slice(0, 200) || '(空响应)'}`
    );
  }
  if (!res.ok) {
    throw new Error(
      typeof json.detail === 'string' ? json.detail : `离开摘要后端返回 ${res.status}`
    );
  }
  return typeof json.summary === 'string' ? json.summary : '';
}

export async function chatStreamWithCortexia(
  message: string,
  sessionId: string,
  history: ChatHistoryItem[] = [],
  toolMode: ToolMode = 'off',
  planMode: boolean = false,
  files: string[] = [],
  questionId: string = '',
  signal?: AbortSignal
): Promise<Response> {
  await ensureBackend();
  const res = await fetch(`${CORTEXIA_API_URL}/chat/stream`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    signal,
    body: JSON.stringify({
      message,
      session_id: sessionId,
      question_id: questionId || undefined,
      log_session: true,
      allow_tools: toolMode !== 'off',
      tool_mode: toolMode,
      plan_mode: planMode,
      history: history.slice(-20),
      files,
    }),
  });
  if (!res.ok) {
    const text = await res.text();
    throw new Error(`聊天后端返回 ${res.status}：${text.slice(0, 200) || '(空响应)'}`);
  }
  return res;
}

export async function getPendingPermissions(
  scope?: string
): Promise<PendingPermission[]> {
  await ensureBackend();
  const url = new URL(`${CORTEXIA_API_URL}/permissions/pending`);
  if (scope) url.searchParams.set('scope', scope);
  const res = await fetch(url, {
    cache: 'no-store',
    signal: AbortSignal.timeout(10_000),
  });
  const json = (await res.json()) as {
    requests?: PendingPermission[];
    detail?: unknown;
  };
  if (!res.ok) {
    throw new Error(`读取待审批请求失败 (${res.status})`);
  }
  return json.requests ?? [];
}

export async function replyPermission(
  id: string,
  decision: 'once' | 'always' | 'reject'
): Promise<void> {
  await ensureBackend();
  const res = await fetch(
    `${CORTEXIA_API_URL}/permissions/${encodeURIComponent(id)}`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ decision }),
      signal: AbortSignal.timeout(10_000),
    }
  );
  const json = (await res.json()) as { ok?: boolean; detail?: unknown };
  if (!res.ok) {
    throw new Error(
      typeof json.detail === 'string' ? json.detail : `审批失败 (${res.status})`
    );
  }
  if (!json.ok) throw new Error('审批请求已失效或已被处理');
}

export async function abortTask(taskId?: string): Promise<void> {
  await ensureBackend();
  const url = new URL(`${CORTEXIA_API_URL}/abort`);
  if (taskId) url.searchParams.set('task_id', taskId);
  const res = await fetch(url, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: '{}',
    signal: AbortSignal.timeout(10_000),
  });
  if (!res.ok) throw new Error(`中止失败 (${res.status})`);
}
