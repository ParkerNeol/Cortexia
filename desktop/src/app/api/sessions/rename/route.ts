import { NextResponse } from 'next/server';
import { renameSession } from '@/lib/cortexia';

export const dynamic = 'force-dynamic';
export const runtime = 'nodejs';

export async function POST(request: Request) {
  try {
    const body = (await request.json()) as { path?: unknown; title?: unknown };
    const relPath = typeof body.path === 'string' ? body.path : '';
    const title = typeof body.title === 'string' ? body.title : '';
    if (!relPath) throw new Error('缺少会话文件路径');
    const result = renameSession(relPath, title);
    return NextResponse.json({ ok: true, ...result });
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    return NextResponse.json({ error: message }, { status: 400 });
  }
}
