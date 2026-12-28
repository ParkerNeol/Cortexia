import { NextResponse } from 'next/server';
import { getLlmDriftStatus, runLlmDriftProbe, runLlmDriftVerify } from '@/lib/cortexia';

export const dynamic = 'force-dynamic';
export const runtime = 'nodejs';
// 完整验真可能要跑几分钟
export const maxDuration = 900;

export async function GET() {
  try {
    return NextResponse.json(await getLlmDriftStatus());
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    return NextResponse.json({ error: message }, { status: 500 });
  }
}

export async function POST(request: Request) {
  try {
    const body = (await request.json().catch(() => ({}))) as {
      action?: unknown;
      provider?: unknown;
    };
    const action = String(body.action || '').trim();
    const provider = String(body.provider || '').trim();
    if (!provider) {
      return NextResponse.json({ ok: false, error: '缺少 provider' }, { status: 400 });
    }
    if (action === 'probe') {
      return NextResponse.json(await runLlmDriftProbe(provider));
    }
    if (action === 'verify') {
      return NextResponse.json(await runLlmDriftVerify(provider));
    }
    return NextResponse.json({ ok: false, error: `未知 action: ${action}` }, { status: 400 });
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    return NextResponse.json({ ok: false, error: message }, { status: 400 });
  }
}
