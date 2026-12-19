import { NextResponse } from 'next/server';
import fs from 'node:fs';
import path from 'node:path';
import { CORTEXIA_ROOT } from '@/lib/cortexia';
import {
  dismissExtractionJob,
  findRunningJob,
  listExtractionJobs,
  startExtraction,
} from '@/lib/extraction-jobs';

export const dynamic = 'force-dynamic';
export const runtime = 'nodejs';

/** 提取任务列表：运行中的排前面，其余按开始时间倒序 */
export async function GET() {
  return NextResponse.json({ jobs: listExtractionJobs() });
}

export async function POST(request: Request) {
  // 起一个后台提取任务，立刻返回任务快照；进程挂在 Node 侧，离开页面也不会中断
  try {
    const body = (await request.json()) as {
      kind?: unknown;
      path?: unknown;
      sessionId?: unknown;
      label?: unknown;
    };
    const kind = body.kind === 'conversation' ? 'conversation' : 'chatLog';
    const relPath = typeof body.path === 'string' ? body.path : '';
    if (!relPath) throw new Error('缺少会话文件路径');
    const abs = path.resolve(CORTEXIA_ROOT, relPath);
    if (!fs.existsSync(abs)) throw new Error('会话文件不存在');
    // 只允许提取会话日志和第三方记录，挡掉任意路径
    const allowed =
      kind === 'conversation'
        ? [path.join(CORTEXIA_ROOT, '第三方会话记录')]
        : [
            path.join(CORTEXIA_ROOT, 'project', '_sessions'),
            path.join(CORTEXIA_ROOT, 'project', '_pending'),
          ];
    if (!allowed.some((dir) => abs.startsWith(dir + path.sep))) {
      throw new Error('文件不在允许的会话目录中');
    }
    const sessionId =
      typeof body.sessionId === 'string' && body.sessionId
        ? body.sessionId
        : kind === 'conversation'
          ? `import_${path.basename(abs, path.extname(abs))}`
          : path.basename(abs, path.extname(abs));
    const running = findRunningJob(kind, relPath);
    if (running) return NextResponse.json(running);
    const label =
      typeof body.label === 'string' && body.label.trim() ? body.label.trim() : path.basename(abs);
    return NextResponse.json(startExtraction({ kind, label, path: relPath, sessionId }));
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    return NextResponse.json({ error: message }, { status: 400 });
  }
}

/** 清除一条已结束的任务记录（只能清已结束的） */
export async function DELETE(request: Request) {
  try {
    const body = (await request.json()) as { id?: unknown };
    const id = typeof body.id === 'string' ? body.id : '';
    if (!id) throw new Error('缺少任务 ID');
    dismissExtractionJob(id);
    return NextResponse.json({ ok: true });
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    return NextResponse.json({ error: message }, { status: 400 });
  }
}
