import { NextResponse } from 'next/server';
import { chatWithCortexia } from '@/lib/python-backend';
import type { ChatHistoryItem } from '@/lib/python-backend';

export const dynamic = 'force-dynamic';
export const runtime = 'nodejs';

const SESSION_RE = /^[\w.-]{1,80}$/;

export async function POST(request: Request) {
  try {
    const body = (await request.json()) as {
      message?: unknown;
      sessionId?: unknown;
      allowTools?: unknown;
      toolMode?: unknown;
      planMode?: unknown;
      history?: unknown;
      files?: unknown;
    };

    const message = typeof body.message === 'string' ? body.message.trim() : '';
    if (!message) {
      return NextResponse.json({ error: '消息不能为空' }, { status: 400 });
    }
    if (message.length > 20_000) {
      return NextResponse.json({ error: '消息过长（最多 20000 字）' }, { status: 400 });
    }

    const sessionId =
      typeof body.sessionId === 'string' && SESSION_RE.test(body.sessionId)
        ? body.sessionId
        : `web_${Date.now()}_${Math.random().toString(36).slice(2, 8)}`;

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
      .slice(-20);

    const requestedMode =
      body.toolMode === 'readonly' ||
      body.toolMode === 'ask' ||
      body.toolMode === 'auto' ||
      body.toolMode === 'trust' ||
      body.toolMode === 'off'
        ? body.toolMode
        : body.allowTools === true
          ? 'auto'
          : 'off';
    const toolMode = requestedMode;
    const planMode = body.planMode === true && toolMode !== 'off';
    const files = (Array.isArray(body.files) ? body.files : [])
      .filter((item): item is string => typeof item === 'string' && item.trim().length > 0)
      .map((item) => item.trim())
      .slice(0, 10);

    const result = await chatWithCortexia(
      message,
      sessionId,
      history,
      toolMode,
      planMode,
      files
    );
    return NextResponse.json({
      response: result.response,
      sessionId: result.session_id ?? sessionId,
      intent: result.intent ?? null,
    });
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    return NextResponse.json({ error: message }, { status: 503 });
  }
}
