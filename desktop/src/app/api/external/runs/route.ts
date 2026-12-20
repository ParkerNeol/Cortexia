import { NextResponse } from 'next/server';
import { getExternalRuns } from '@/lib/cortexia';

export const dynamic = 'force-dynamic';
export const runtime = 'nodejs';

export async function GET(request: Request) {
  try {
    const url = new URL(request.url);
    const session = url.searchParams.get('session')?.trim() || undefined;
    const active = url.searchParams.get('active') !== '0';
    return NextResponse.json(await getExternalRuns(session, active));
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    return NextResponse.json({ ok: false, runs: [], error: message }, { status: 500 });
  }
}
