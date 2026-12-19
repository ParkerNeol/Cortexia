import { NextResponse } from 'next/server';
import fs from 'node:fs';
import path from 'node:path';
import { CORTEXIA_ROOT, getIngest } from '@/lib/cortexia';
import { findRunningJob, startExtraction } from '@/lib/extraction-jobs';

export const dynamic = 'force-dynamic';
export const runtime = 'nodejs';

/** 待处理/ 目录里的知识文件 + 可用后端 */
export async function GET() {
  try {
    return NextResponse.json(getIngest());
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    return NextResponse.json({ error: message }, { status: 500 });
  }
}

/** 起一个知识文件摄入任务：ingest 管线跑在 Node 侧，立刻返回任务快照 */
export async function POST(request: Request) {
  try {
    const body = (await request.json()) as { path?: unknown; backend?: unknown };
    const relPath = typeof body.path === 'string' ? body.path : '';
    if (!relPath) throw new Error('缺少文件路径');
    const abs = path.resolve(CORTEXIA_ROOT, relPath);
    const pendingDir = path.join(CORTEXIA_ROOT, '待处理');
    if (!abs.startsWith(pendingDir + path.sep)) {
      throw new Error('只能摄入 待处理/ 目录里的文件');
    }
    if (!fs.existsSync(abs)) throw new Error('文件不存在');
    const ext = path.extname(abs).toLowerCase();
    if (!['.md', '.txt', '.pdf', '.docx'].includes(ext)) {
      throw new Error(`不支持的文件类型：${ext || '(无扩展名)'}`);
    }
    const backend = typeof body.backend === 'string' ? body.backend.trim() : '';
    const running = findRunningJob('knowledge', relPath);
    if (running) return NextResponse.json(running);
    return NextResponse.json(
      startExtraction({
        kind: 'knowledge',
        label: path.basename(abs),
        path: relPath.replace(/\\/g, '/'),
        sessionId: `ingest_${path.basename(abs, ext)}`,
        backend: backend || undefined,
      })
    );
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    return NextResponse.json({ error: message }, { status: 400 });
  }
}
