import { NextResponse } from 'next/server';
import { deleteSessionLog } from '@/lib/cortexia';

export const dynamic = 'force-dynamic';
export const runtime = 'nodejs';

/** 删除一份未提取的会话日志（_sessions / _pending 下的 .log） */
export async function POST(request: Request) {
  try {
    const body = (await request.json()) as { path?: unknown };
    const relPath = typeof body.path === 'string' ? body.path : '';
    if (!relPath) throw new Error('缺少会话文件路径');
    const removed = deleteSessionLog(relPath);
    return NextResponse.json({ ok: true, removedFiles: [removed] });
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    return NextResponse.json({ error: message }, { status: 400 });
  }
}
