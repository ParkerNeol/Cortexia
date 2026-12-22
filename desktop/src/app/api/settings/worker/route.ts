import { NextResponse } from 'next/server';
import { getWorkerStatus, saveWorkerConfig, workerAction } from '@/lib/cortexia';

export const dynamic = 'force-dynamic';
export const runtime = 'nodejs';

export async function GET() {
  try {
    return NextResponse.json(await getWorkerStatus());
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    return NextResponse.json({ error: message }, { status: 500 });
  }
}

export async function PUT(request: Request) {
  try {
    const body = (await request.json()) as Record<string, unknown>;
    if (!body || typeof body !== 'object' || Array.isArray(body)) {
      return NextResponse.json({ error: '请求体必须是对象' }, { status: 400 });
    }
    return NextResponse.json(await saveWorkerConfig(body));
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    return NextResponse.json({ ok: false, error: message }, { status: 400 });
  }
}

export async function POST(request: Request) {
  try {
    const body = (await request.json()) as {
      action?: string;
      task_id?: string;
      vote?: string;
    };
    const action = String(body.action || '');
    if (!['accept', 'dismiss', 'pause', 'resume', 'feedback'].includes(action)) {
      return NextResponse.json({ error: '不支持的操作' }, { status: 400 });
    }
    return NextResponse.json(
      await workerAction(
        action as 'accept' | 'dismiss' | 'pause' | 'resume' | 'feedback',
        body.task_id,
        body.vote === 'down' ? 'down' : 'up'
      )
    );
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    return NextResponse.json({ ok: false, error: message }, { status: 400 });
  }
}
