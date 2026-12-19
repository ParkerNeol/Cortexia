import { NextResponse } from 'next/server';
import { getKnowledge } from '@/lib/cortexia';

export const dynamic = 'force-dynamic';
export const runtime = 'nodejs';

export async function GET(request: Request) {
  try {
    const limitParam = new URL(request.url).searchParams.get('limit');
    const limit = limitParam ? Math.min(Math.max(Number(limitParam) || 600, 1), 2000) : 600;
    return NextResponse.json(getKnowledge(limit));
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    return NextResponse.json({ error: message }, { status: 500 });
  }
}
