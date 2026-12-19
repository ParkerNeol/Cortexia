import { NextResponse } from 'next/server';
import { CORTEXIA_API_URL, ensureBackend } from '@/lib/python-backend';

export const dynamic = 'force-dynamic';
export const runtime = 'nodejs';

function failure(error: unknown, status = 500) {
  const message = error instanceof Error ? error.message : String(error);
  return NextResponse.json({ error: message }, { status });
}

/** GET /api/schedule?days=30 —— 列出未来日程 */
export async function GET(request: Request) {
  try {
    await ensureBackend();
    const days = new URL(request.url).searchParams.get('days') ?? '14';
    const res = await fetch(
      `${CORTEXIA_API_URL}/schedule/events?days=${encodeURIComponent(days)}`,
      { cache: 'no-store' }
    );
    const json = await res.json();
    return NextResponse.json(json, { status: res.status });
  } catch (error) {
    return failure(error);
  }
}

/** POST /api/schedule —— { id, status } 改日程状态 */
export async function POST(request: Request) {
  try {
    const body = (await request.json()) as { id?: unknown; status?: unknown };
    const id = typeof body.id === 'string' ? body.id : '';
    const status = typeof body.status === 'string' ? body.status : '';
    if (!id || !status) {
      return NextResponse.json(
        { error: '缺少 id 或 status' },
        { status: 400 }
      );
    }
    await ensureBackend();
    const res = await fetch(
      `${CORTEXIA_API_URL}/schedule/events/${encodeURIComponent(id)}`,
      {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ status }),
      }
    );
    const json = await res.json();
    return NextResponse.json(json, { status: res.status });
  } catch (error) {
    return failure(error);
  }
}
