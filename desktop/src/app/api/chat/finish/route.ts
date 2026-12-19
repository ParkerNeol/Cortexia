import { NextResponse } from 'next/server';
import { finishSession } from '@/lib/cortexia';

export const dynamic = 'force-dynamic';
export const runtime = 'nodejs';

export async function POST(request: Request) {
  try {
    const body = (await request.json()) as {
      sessionId?: unknown;
      extract?: unknown;
      title?: unknown;
    };
    const sessionId = typeof body.sessionId === 'string' ? body.sessionId : '';
    if (!sessionId) {
      return NextResponse.json({ error: '缺少会话 ID' }, { status: 400 });
    }

    const title = typeof body.title === 'string' ? body.title : undefined;
    const result = await finishSession(sessionId, body.extract !== false, title);
    return NextResponse.json(result);
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    return NextResponse.json({ error: message }, { status: 400 });
  }
}
