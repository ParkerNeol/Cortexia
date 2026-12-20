import { NextResponse } from 'next/server';
import { testApiConnection } from '@/lib/cortexia';

export const dynamic = 'force-dynamic';
export const runtime = 'nodejs';

export async function POST(request: Request) {
  try {
    const body = (await request.json().catch(() => ({}))) as Record<string, unknown>;
    const target = typeof body.target === 'string' ? body.target : '';
    if (!target) {
      return NextResponse.json({ ok: false, message: '缺少 target' }, { status: 400 });
    }
    const payload =
      body.payload && typeof body.payload === 'object' && !Array.isArray(body.payload)
        ? (body.payload as Record<string, unknown>)
        : {};
    return NextResponse.json(await testApiConnection(target, payload));
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    return NextResponse.json({ ok: false, message }, { status: 400 });
  }
}
