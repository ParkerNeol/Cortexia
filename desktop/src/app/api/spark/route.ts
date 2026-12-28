import { NextResponse } from 'next/server';
import {
  ackSpark,
  getSparkPending,
  getSparkSaved,
  saveSpark,
  unsaveSpark,
} from '@/lib/spark';

export const dynamic = 'force-dynamic';
export const runtime = 'nodejs';

export async function GET() {
  try {
    const [pending, saved] = await Promise.all([getSparkPending(), getSparkSaved()]);
    return NextResponse.json({ pending, saved });
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    return NextResponse.json({ error: message }, { status: 500 });
  }
}

export async function POST(request: Request) {
  try {
    const body = (await request.json()) as {
      action?: unknown;
      ref?: unknown;
      item_id?: unknown;
      note?: unknown;
    };
    const action = String(body.action ?? '');
    const ref = typeof body.ref === 'string' ? body.ref.trim() : '';
    const itemId = typeof body.item_id === 'string' ? body.item_id.trim() : '';
    const note = typeof body.note === 'string' ? body.note : '';

    if (action === 'save') {
      if (!ref) return NextResponse.json({ ok: false, error: '缺少火花标识' }, { status: 400 });
      const res = await saveSpark(ref, note);
      if (!res.ok) {
        return NextResponse.json(res, { status: 404 });
      }
      if (itemId) await ackSpark(itemId);
      return NextResponse.json(res);
    }

    if (action === 'unsave') {
      if (!ref) return NextResponse.json({ ok: false, error: '缺少收藏标识' }, { status: 400 });
      const res = await unsaveSpark(ref);
      if (!res.ok) {
        return NextResponse.json(res, { status: 404 });
      }
      return NextResponse.json(res);
    }

    if (action === 'ack') {
      if (!itemId) return NextResponse.json({ ok: false, error: '缺少推送 id' }, { status: 400 });
      const ok = await ackSpark(itemId);
      return NextResponse.json({ ok });
    }

    return NextResponse.json({ ok: false, error: '未知操作' }, { status: 400 });
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    return NextResponse.json({ ok: false, error: message }, { status: 500 });
  }
}
