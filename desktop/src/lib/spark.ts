import { execFile } from 'node:child_process';
import { promisify } from 'node:util';
import { CORTEXIA_ROOT } from './cortexia';

const execFileAsync = promisify(execFile);
const BACKEND_EXE = process.env.CORTEXIA_BACKEND_EXE || '';

async function runSparkCli(args: string[], timeout = 30_000): Promise<string> {
  const command = BACKEND_EXE || process.env.CORTEXIA_PYTHON || 'python';
  const commandArgs = BACKEND_EXE ? ['cli', 'spark', ...args] : ['cortexia-ai.py', 'spark', ...args];
  const { stdout } = await execFileAsync(command, commandArgs, {
    cwd: CORTEXIA_ROOT,
    timeout,
    maxBuffer: 8 * 1024 * 1024,
    windowsHide: true,
    env: {
      ...process.env,
      CORTEXIA_HOME: CORTEXIA_ROOT,
      PYTHONIOENCODING: 'utf-8',
      PYTHONUTF8: '1',
    },
  });
  return stdout;
}

function parseJson<T>(text: string, fallback: T): T {
  const start = text.indexOf('{');
  const end = text.lastIndexOf('}');
  if (start < 0 || end <= start) return fallback;
  try {
    return JSON.parse(text.slice(start, end + 1)) as T;
  } catch {
    return fallback;
  }
}

export interface SparkPending {
  item_id: string;
  idea_id: string;
  title: string;
  body: string;
  plain: string;
  created_at: string;
  saved: boolean;
}

export interface SparkSaved {
  save_id: string;
  idea_id: string;
  saved_at: string;
  origin: string;
  note: string;
  title: string;
  direction: string;
  direction_name: string;
  one_liner: string;
  pitch: string;
  demo: string;
  why_wow: string;
  critic: string;
  scores: Record<string, number>;
  composite: number;
  created_at: string;
}

export async function getSparkPending(): Promise<SparkPending[]> {
  const out = await runSparkCli(['pending']);
  return parseJson<{ pending?: SparkPending[] }>(out, {}).pending ?? [];
}

export async function getSparkSaved(limit = 100): Promise<SparkSaved[]> {
  const out = await runSparkCli(['saved', '--limit', String(limit)]);
  return parseJson<{ saved?: SparkSaved[] }>(out, {}).saved ?? [];
}

export interface SparkActionResult {
  ok: boolean;
  already?: boolean;
  error?: string;
  removed?: number;
  item?: SparkSaved;
}

export async function saveSpark(ref: string, note = ''): Promise<SparkActionResult> {
  const args = ['save', ref];
  if (note.trim()) args.push('--note', note.trim());
  const out = await runSparkCli(args);
  return parseJson<SparkActionResult>(out, { ok: false, error: '保存失败' });
}

export async function unsaveSpark(ref: string): Promise<SparkActionResult> {
  const out = await runSparkCli(['unsave', ref]);
  return parseJson<SparkActionResult>(out, { ok: false, error: '移除失败' });
}

export async function ackSpark(itemId: string): Promise<boolean> {
  const out = await runSparkCli(['ack', itemId]);
  return parseJson<{ ok?: boolean }>(out, {}).ok === true;
}
