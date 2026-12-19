import { NextResponse } from 'next/server';
import { getPlugins, setPluginEnabled } from '@/lib/cortexia';

export const dynamic = 'force-dynamic';
export const runtime = 'nodejs';

export async function GET() {
  try {
    return NextResponse.json({ plugins: await getPlugins() });
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    return NextResponse.json({ error: message }, { status: 500 });
  }
}

export async function POST(request: Request) {
  try {
    const body = (await request.json()) as { name?: unknown; enabled?: unknown };
    const name = typeof body.name === 'string' ? body.name : '';
    const enabled = body.enabled === true;
    const output = await setPluginEnabled(name, enabled);
    return NextResponse.json({ ok: true, output });
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    return NextResponse.json({ error: message }, { status: 400 });
  }
}
