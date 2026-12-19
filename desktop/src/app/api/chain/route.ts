import { NextResponse } from 'next/server';
import { addTail, FULL_GRAPH_LIMITS, getChain } from '@/lib/cortexia';

export const dynamic = 'force-dynamic';
export const runtime = 'nodejs';

/**
 * GET /api/chain?full=1
 *
 * 默认返回截断版（400 链首 / 400 链尾），给 SVG 视图和概览用；
 * full=1 返回全量（4000 / 4000），给 Canvas 图谱页用。
 */
export async function GET(request: Request) {
  try {
    const full = new URL(request.url).searchParams.get('full') === '1';
    return NextResponse.json(getChain(full ? FULL_GRAPH_LIMITS : undefined));
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    return NextResponse.json({ error: message }, { status: 500 });
  }
}

export async function POST(request: Request) {
  try {
    const body = (await request.json()) as {
      keywords?: unknown;
      title?: unknown;
      summary?: unknown;
    };
    const keywords = Array.isArray(body.keywords)
      ? body.keywords.filter((k): k is string => typeof k === 'string')
      : [];
    const title = typeof body.title === 'string' ? body.title : '';
    const summary = typeof body.summary === 'string' ? body.summary : '';

    const result = await addTail({ keywords, title, summary });
    return NextResponse.json(result, { status: 201 });
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    return NextResponse.json({ error: message }, { status: 400 });
  }
}
