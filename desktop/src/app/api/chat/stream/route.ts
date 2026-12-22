import { chatStreamWithCortexia } from '@/lib/python-backend';
import type { ChatHistoryItem } from '@/lib/python-backend';

export const dynamic = 'force-dynamic';
export const runtime = 'nodejs';

const SESSION_RE = /^[\w.-]{1,80}$/;

export async function POST(request: Request) {
  try {
    const body = (await request.json()) as {
      message?: unknown;
      sessionId?: unknown;
      questionId?: unknown;
      allowTools?: unknown;
      toolMode?: unknown;
      planMode?: unknown;
      history?: unknown;
      files?: unknown;
    };

    const message = typeof body.message === 'string' ? body.message.trim() : '';
    if (!message) {
      return Response.json({ error: '消息不能为空' }, { status: 400 });
    }
    if (message.length > 20_000) {
      return Response.json({ error: '消息过长（最多 20000 字）' }, { status: 400 });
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

    const questionId =
      typeof body.questionId === 'string' && /^[\w.-]{1,80}$/.test(body.questionId)
        ? body.questionId
        : '';

    const upstream = await chatStreamWithCortexia(
      message,
      sessionId,
      history,
      toolMode,
      planMode,
      files,
      questionId,
      request.signal
    );

    // 直接透传 Python 的 SSE 流
    return new Response(upstream.body, {
      headers: {
        'Content-Type': 'text/event-stream; charset=utf-8',
        'Cache-Control': 'no-cache, no-transform',
        Connection: 'keep-alive',
        'X-Accel-Buffering': 'no',
      },
    });
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    return Response.json({ error: message }, { status: 500 });
  }
}
