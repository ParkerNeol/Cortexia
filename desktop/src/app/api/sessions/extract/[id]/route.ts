import { NextResponse } from 'next/server';
import { getExtractionJob } from '@/lib/extraction-jobs';

export const dynamic = 'force-dynamic';
export const runtime = 'nodejs';

/** 轮询单个任务进度 */
export async function GET(
  _request: Request,
  { params }: { params: Promise<{ id: string }> }
) {
  const { id } = await params;
  const job = getExtractionJob(id);
  if (!job) return NextResponse.json({ error: '任务不存在' }, { status: 404 });
  return NextResponse.json(job);
}
