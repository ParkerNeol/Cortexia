import { NextResponse } from 'next/server';
import path from 'node:path';
import { CORTEXIA_ROOT } from '@/lib/cortexia';
import { saveLocalPaths } from '@/lib/uploads';

export const dynamic = 'force-dynamic';
export const runtime = 'nodejs';

const MAX_BYTES = 200 * 1024 * 1024;
const MAX_FILES = 20;
const ALLOWED = new Set(['.md', '.txt', '.pdf', '.docx']);

/**
 * Desktop 壳专用：把本机绝对路径直接复制进 待处理/。
 * 只在本机 Next 服务上可用；Web 壳不会调用这个接口。
 */
export async function POST(request: Request) {
  try {
    const body = (await request.json()) as { paths?: unknown };
    const paths = Array.isArray(body.paths)
      ? body.paths.filter((p): p is string => typeof p === 'string' && p.length > 0)
      : [];
    const saved = saveLocalPaths(paths, {
      root: CORTEXIA_ROOT,
      dir: path.join(CORTEXIA_ROOT, '待处理'),
      allowedExts: ALLOWED,
      maxBytes: MAX_BYTES,
      maxFiles: MAX_FILES,
    });
    return NextResponse.json({ files: saved });
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    return NextResponse.json({ error: message }, { status: 400 });
  }
}
