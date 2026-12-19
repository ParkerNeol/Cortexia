import { NextResponse } from 'next/server';
import path from 'node:path';
import { CORTEXIA_ROOT } from '@/lib/cortexia';
import { saveUploads } from '@/lib/uploads';

export const dynamic = 'force-dynamic';
export const runtime = 'nodejs';

const MAX_BYTES = 50 * 1024 * 1024;
const MAX_FILES = 20;
const ALLOWED = new Set(['.md', '.txt', '.pdf', '.docx']);

/** 上传知识文件到 待处理/，上传后走 /api/knowledge/ingest 摄入 */
export async function POST(request: Request) {
  try {
    const form = await request.formData();
    const saved = await saveUploads(form, {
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
