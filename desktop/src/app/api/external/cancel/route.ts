import { NextResponse } from 'next/server';
import { cancelExternalRun } from '@/lib/cortexia';

export const dynamic = 'force-dynamic';
export const runtime = 'nodejs';

export async function POST(request: Request) {
  try {
    const body = (await request.json().catch(() => ({}))) as { run_id?: unknown };
    const runId = typeof body.run_id === 'string' ? body.run_id.trim() : '';
    if (!runId) return NextResponse.json({ ok: false, error: '缺少 run_id' }, { status: 400 });
    const result = await cancelExternalRun(runId);
    return NextResponse.json(result, { status: result.ok ? 200 : 400 });
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    return NextResponse.json({ ok: false, error: message }, { status: 500 });
  }
}
