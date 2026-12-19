import { NextResponse } from 'next/server';
import { cleanupSessions, countEmptyShells } from '@/lib/cortexia';

export const dynamic = 'force-dynamic';
export const runtime = 'nodejs';

function parseCurrentSession(body: unknown): string | undefined {
  const value = (body as { currentSession?: unknown } | null)?.currentSession;
  return typeof value === 'string' && /^[\w.-]{1,80}$/.test(value) ? value : undefined;
}

/** 只统计空壳日志数量，给会话页做提示，不删东西 */
export async function GET(request: Request) {
  try {
    const url = new URL(request.url);
    const currentSession = parseCurrentSession({ currentSession: url.searchParams.get('currentSession') });
    return NextResponse.json({ ok: true, emptyShells: countEmptyShells(currentSession) });
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    return NextResponse.json({ error: message }, { status: 400 });
  }
}

export async function POST(request: Request) {
  try {
    const body = await request.json().catch(() => ({}));
    const result = cleanupSessions(parseCurrentSession(body));
    return NextResponse.json({ ok: true, ...result });
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    return NextResponse.json({ error: message }, { status: 400 });
  }
}
