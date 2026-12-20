import { NextResponse } from 'next/server';
import { abortTask } from '@/lib/python-backend';

export const dynamic = 'force-dynamic';
export const runtime = 'nodejs';

export async function POST(request: Request) {
  try {
    const body = (await request.json().catch(() => ({}))) as { task_id?: unknown };
    const taskId =
      typeof body.task_id === 'string' && /^[\w.-]{1,120}$/.test(body.task_id)
        ? body.task_id
        : undefined;
    await abortTask(taskId);
    return NextResponse.json({ ok: true, task_id: taskId ?? null });
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    return NextResponse.json({ ok: false, error: message }, { status: 500 });
  }
}
