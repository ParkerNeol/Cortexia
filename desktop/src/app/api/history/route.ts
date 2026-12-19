import { NextResponse } from 'next/server';
import {
  deleteHistoryBatch,
  deleteHistorySession,
  deleteSessionLog,
  getHistory,
} from '@/lib/cortexia';

export const dynamic = 'force-dynamic';
export const runtime = 'nodejs';

export async function GET() {
  try {
    return NextResponse.json(getHistory());
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    return NextResponse.json({ error: message }, { status: 500 });
  }
}

export async function DELETE(request: Request) {
  try {
    const body = (await request.json()) as {
      projectDir?: unknown;
      sessionId?: unknown;
      tailIds?: unknown;
      logPath?: unknown;
      batch?: unknown;
    };
    // 批量删除：sessions / logs / conversations 三类混着删，单项失败不中断
    if (body.batch && typeof body.batch === 'object') {
      const raw = body.batch as {
        sessions?: unknown;
        logs?: unknown;
        conversations?: unknown;
      };
      const strList = (v: unknown): string[] =>
        Array.isArray(v) ? v.filter((x): x is string => typeof x === 'string') : [];
      const sessions = Array.isArray(raw.sessions)
        ? raw.sessions
            .filter((x): x is Record<string, unknown> => Boolean(x) && typeof x === 'object')
            .map((x) => ({
              projectDir: typeof x.projectDir === 'string' ? x.projectDir : '',
              sessionId: typeof x.sessionId === 'string' ? x.sessionId : '',
              tailIds: strList(x.tailIds),
            }))
            .filter((x) => x.projectDir && x.sessionId)
        : [];
      const result = await deleteHistoryBatch({
        sessions,
        logs: strList(raw.logs),
        conversations: strList(raw.conversations),
      });
      return NextResponse.json({ ok: true, ...result });
    }
    // 删除与 Cortexia 的聊天记录（_sessions / _archive 下的 .log），不涉及链图
    if (typeof body.logPath === 'string' && body.logPath) {
      const removed = deleteSessionLog(body.logPath);
      return NextResponse.json({ ok: true, removedFiles: [removed] });
    }
    const projectDir = typeof body.projectDir === 'string' ? body.projectDir : '';
    const sessionId = typeof body.sessionId === 'string' ? body.sessionId : '';
    const tailIds = Array.isArray(body.tailIds)
      ? body.tailIds.filter((t): t is string => typeof t === 'string')
      : [];
    if (!projectDir || !sessionId) throw new Error('缺少项目或会话 ID');
    const result = await deleteHistorySession({ projectDir, sessionId, tailIds });
    return NextResponse.json({ ok: true, ...result });
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    return NextResponse.json({ error: message }, { status: 400 });
  }
}
