import { NextResponse } from 'next/server';
import { getSessions, runExtraction } from '@/lib/cortexia';

export const dynamic = 'force-dynamic';
export const runtime = 'nodejs';

export async function GET() {
  try {
    return NextResponse.json(getSessions());
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    return NextResponse.json({ error: message }, { status: 500 });
  }
}

export async function POST(request: Request) {
  try {
    const body = (await request.json()) as { path?: unknown; sessionId?: unknown };
    const relPath = typeof body.path === 'string' ? body.path : '';
    const sessionId = typeof body.sessionId === 'string' ? body.sessionId : undefined;
    if (!relPath) throw new Error('缺少会话文件路径');
    const output = await runExtraction(relPath, sessionId);
    return NextResponse.json({ ok: true, output: output.slice(-6000) });
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    return NextResponse.json({ error: message }, { status: 400 });
  }
}
