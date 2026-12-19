import { NextResponse } from 'next/server';
import { getPendingPermissions, replyPermission } from '@/lib/python-backend';

export const dynamic = 'force-dynamic';
export const runtime = 'nodejs';

export async function GET(request: Request) {
  try {
    const scope = new URL(request.url).searchParams.get('scope') ?? undefined;
    const requests = await getPendingPermissions(scope);
    return NextResponse.json({ requests });
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    return NextResponse.json({ error: message }, { status: 503 });
  }
}

export async function POST(request: Request) {
  try {
    const body = (await request.json()) as {
      id?: unknown;
      decision?: unknown;
    };
    const id = typeof body.id === 'string' ? body.id : '';
    const decision = body.decision;
    if (
      !id ||
      (decision !== 'once' && decision !== 'always' && decision !== 'reject')
    ) {
      return NextResponse.json(
        { error: '需要合法的 id 和 decision（once/always/reject）' },
        { status: 400 }
      );
    }

    await replyPermission(id, decision);
    return NextResponse.json({ ok: true });
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    return NextResponse.json({ error: message }, { status: 400 });
  }
}
