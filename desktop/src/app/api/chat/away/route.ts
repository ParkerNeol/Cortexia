import { NextResponse } from 'next/server';
import { awaySummaryWithCortexia } from '@/lib/python-backend';
import type { ChatHistoryItem } from '@/lib/python-backend';

export const dynamic = 'force-dynamic';
export const runtime = 'nodejs';

const SESSION_RE = /^[\w.-]{1,80}$/;

export async function POST(request: Request) {
  try {
    const body = (await request.json()) as {
      sessionId?: unknown;
      history?: unknown;
    };
    const sessionId =
      typeof body.sessionId === 'string' && SESSION_RE.test(body.sessionId)
        ? body.sessionId
        : '';
    if (!sessionId) {
      return NextResponse.json({ summary: '' });
    }
    const history: ChatHistoryItem[] = (Array.isArray(body.history) ? body.history : [])
      .filter((item): item is ChatHistoryItem => {
        if (!item || typeof item !== 'object') return false;
        const record = item as Record<string, unknown>;
        return (
          (record.role === 'user' || record.role === 'assistant') &&
          typeof record.content === 'string'
        );
      })
      .map((item) => ({ role: item.role, content: item.content.slice(0, 4000) }))
      .slice(-60);

    const summary = await awaySummaryWithCortexia(sessionId, history);
    return NextResponse.json({ summary });
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    return NextResponse.json({ summary: '', error: message }, { status: 503 });
  }
}
