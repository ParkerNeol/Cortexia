import { NextResponse } from 'next/server';
import path from 'node:path';
import { CORTEXIA_ROOT } from '@/lib/cortexia';
import { saveUploads } from '@/lib/uploads';

export const dynamic = 'force-dynamic';
export const runtime = 'nodejs';

const MAX_BYTES = 20 * 1024 * 1024;
const MAX_FILES = 20;
const ALLOWED = new Set(['.md', '.txt']);

/** 上传第三方会话记录到 第三方会话记录/，之后在历史页「导入并提取」 */
export async function POST(request: Request) {
  try {
    const form = await request.formData();
    const saved = await saveUploads(form, {
      root: CORTEXIA_ROOT,
      dir: path.join(CORTEXIA_ROOT, '第三方会话记录'),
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
