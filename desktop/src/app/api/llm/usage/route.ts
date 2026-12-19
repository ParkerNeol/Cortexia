import fs from 'node:fs';
import path from 'node:path';
import { NextResponse } from 'next/server';
import { CORTEXIA_ROOT } from '@/lib/cortexia';

export const dynamic = 'force-dynamic';
export const runtime = 'nodejs';

const USAGE_FILE = path.join(CORTEXIA_ROOT, '.cortexia', 'llm_usage.jsonl');

interface MeterEntry {
  ts?: string;
  backend?: string;
  model?: string;
  ok?: boolean;
  prompt_tokens?: number;
  completion_tokens?: number;
  total_tokens?: number;
  ms?: number;
}

interface UsageRow {
  date: string;
  backend: string;
  model: string;
  calls: number;
  okCalls: number;
  promptTokens: number;
  completionTokens: number;
  totalTokens: number;
  avgMs: number;
}

function ymd(date: Date): string {
  const y = date.getFullYear();
  const m = String(date.getMonth() + 1).padStart(2, '0');
  const d = String(date.getDate()).padStart(2, '0');
  return `${y}-${m}-${d}`;
}

function number(value: unknown): number {
  const n = Number(value);
  return Number.isFinite(n) ? Math.max(0, Math.round(n)) : 0;
}

export async function GET(request: Request) {
  const url = new URL(request.url);
  const parsed = Number(url.searchParams.get('days'));
  const days = Math.min(90, Math.max(1, Number.isFinite(parsed) ? Math.round(parsed) : 7));
  const cutoff = ymd(new Date(Date.now() - (days - 1) * 86_400_000));

  let lines: string[] = [];
  try {
    lines = fs.readFileSync(USAGE_FILE, 'utf8').split(/\r?\n/);
  } catch {
    lines = [];
  }

  const buckets = new Map<string, UsageRow & { ms: number }>();
  const totals = {
    calls: 0,
    okCalls: 0,
    promptTokens: 0,
    completionTokens: 0,
    totalTokens: 0,
    ms: 0,
  };

  for (const line of lines) {
    if (!line.trim()) continue;
    let entry: MeterEntry;
    try {
      entry = JSON.parse(line) as MeterEntry;
    } catch {
      continue;
    }
    const ts = String(entry.ts ?? '');
    const date = ts.slice(0, 10);
    if (!date || date < cutoff) continue;

    const rawBackend = String(entry.backend ?? '?');
    const backend = rawBackend.includes(' · ') ? rawBackend.split(' · ')[0] : rawBackend;
    const model = String(entry.model ?? '');
    const key = `${date}\u0000${backend}\u0000${model}`;
    const row =
      buckets.get(key) ??
      {
        date,
        backend,
        model,
        calls: 0,
        okCalls: 0,
        promptTokens: 0,
        completionTokens: 0,
        totalTokens: 0,
        avgMs: 0,
        ms: 0,
      };

    const promptTokens = number(entry.prompt_tokens);
    const completionTokens = number(entry.completion_tokens);
    const totalTokens = number(entry.total_tokens) || promptTokens + completionTokens;
    const ms = number(entry.ms);

    row.calls += 1;
    row.promptTokens += promptTokens;
    row.completionTokens += completionTokens;
    row.totalTokens += totalTokens;
    totals.calls += 1;
    totals.promptTokens += promptTokens;
    totals.completionTokens += completionTokens;
    totals.totalTokens += totalTokens;

    if (entry.ok) {
      row.okCalls += 1;
      row.ms += ms;
      totals.okCalls += 1;
      totals.ms += ms;
    }
    buckets.set(key, row);
  }

  const rows: UsageRow[] = [...buckets.values()].map((row) => ({
    date: row.date,
    backend: row.backend,
    model: row.model,
    calls: row.calls,
    okCalls: row.okCalls,
    promptTokens: row.promptTokens,
    completionTokens: row.completionTokens,
    totalTokens: row.totalTokens,
    avgMs: row.okCalls ? Math.round(row.ms / row.okCalls) : 0,
  }));
  rows.sort((a, b) =>
    a.date === b.date ? b.totalTokens - a.totalTokens : b.date.localeCompare(a.date)
  );

  return NextResponse.json(
    {
      days,
      generatedAt: new Date().toISOString(),
      rows,
      totals: {
        calls: totals.calls,
        okCalls: totals.okCalls,
        promptTokens: totals.promptTokens,
        completionTokens: totals.completionTokens,
        totalTokens: totals.totalTokens,
        avgMs: totals.okCalls ? Math.round(totals.ms / totals.okCalls) : 0,
      },
    },
    { headers: { 'Cache-Control': 'no-store' } }
  );
}
