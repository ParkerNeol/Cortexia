import { NextResponse } from 'next/server';
import {
  deleteFact,
  editFact,
  getMemory,
  updateCommitment,
} from '@/lib/cortexia';

export const dynamic = 'force-dynamic';
export const runtime = 'nodejs';

export async function GET() {
  try {
    return NextResponse.json(getMemory());
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    return NextResponse.json({ error: message }, { status: 500 });
  }
}

export async function PATCH(request: Request) {
  try {
    const body = (await request.json()) as Record<string, unknown>;
    const action = String(body.action ?? '');

    if (action === 'edit') {
      return NextResponse.json(
        editFact({
          relPath: String(body.relPath ?? ''),
          factId: String(body.factId ?? ''),
          text: String(body.text ?? ''),
        })
      );
    }
    if (action === 'delete') {
      return NextResponse.json(
        deleteFact({
          relPath: String(body.relPath ?? ''),
          factId: String(body.factId ?? ''),
        })
      );
    }
    if (action === 'commitment') {
      const status = body.status === 'dropped' ? 'dropped' : 'done';
      return NextResponse.json(
        updateCommitment({ id: String(body.id ?? ''), status })
      );
    }
    return NextResponse.json({ error: '未知操作' }, { status: 400 });
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    return NextResponse.json({ error: message }, { status: 400 });
  }
}
