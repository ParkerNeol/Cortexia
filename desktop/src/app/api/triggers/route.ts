import { NextResponse } from 'next/server';
import { CORTEXIA_API_URL, ensureBackend } from '@/lib/python-backend';

export const dynamic = 'force-dynamic';
export const runtime = 'nodejs';

function failure(error: unknown, status = 500) {
  const message = error instanceof Error ? error.message : String(error);
  return NextResponse.json({ error: message }, { status });
}

/** GET /api/triggers —— 列出条件触发器 */
export async function GET() {
  try {
    await ensureBackend();
    const res = await fetch(`${CORTEXIA_API_URL}/triggers`, { cache: 'no-store' });
    const json = await res.json();
    return NextResponse.json(json, { status: res.status });
  } catch (error) {
    return failure(error);
  }
}

/** POST /api/triggers —— { id, action: approve | cancel | run } */
export async function POST(request: Request) {
  try {
    const body = (await request.json()) as { id?: unknown; action?: unknown };
    const id = typeof body.id === 'string' ? body.id : '';
    const action = typeof body.action === 'string' ? body.action : '';
    if (!id || !['approve', 'cancel', 'run'].includes(action)) {
      return NextResponse.json(
        { error: '缺少 id，或 action 不是 approve/cancel/run' },
        { status: 400 }
      );
    }
    await ensureBackend();
    const res = await fetch(
      `${CORTEXIA_API_URL}/triggers/${encodeURIComponent(id)}/${action}`,
      { method: 'POST' }
    );
    const json = await res.json();
    return NextResponse.json(json, { status: res.status });
  } catch (error) {
    return failure(error);
  }
}
