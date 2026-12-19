import { NextResponse } from 'next/server';
import {
  CORTEXIA_API_URL,
  backendLogWarning,
  ensureBackend,
} from '@/lib/python-backend';

export const dynamic = 'force-dynamic';
export const runtime = 'nodejs';

export async function GET() {
  try {
    await ensureBackend();
    return NextResponse.json({
      ok: true,
      url: CORTEXIA_API_URL,
      warning: backendLogWarning(),
    });
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    return NextResponse.json({ ok: false, error: message }, { status: 503 });
  }
}
