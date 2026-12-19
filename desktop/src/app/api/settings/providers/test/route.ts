import { NextResponse } from 'next/server';
import { testProvider } from '@/lib/cortexia';
import type { Provider } from '@/lib/cortexia';

export const dynamic = 'force-dynamic';
export const runtime = 'nodejs';

export async function POST(request: Request) {
  try {
    const body = (await request.json()) as { provider?: unknown };
    if (!body.provider || typeof body.provider !== 'object') {
      return NextResponse.json({ error: '缺少 provider' }, { status: 400 });
    }
    const result = await testProvider(body.provider as Provider);
    return NextResponse.json(result);
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    return NextResponse.json({ ok: false, error: message }, { status: 400 });
  }
}
