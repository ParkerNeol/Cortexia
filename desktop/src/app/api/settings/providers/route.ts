import { NextResponse } from 'next/server';
import { deleteProvider, getProviders, saveProviders } from '@/lib/cortexia';
import type { Provider } from '@/lib/cortexia';

export const dynamic = 'force-dynamic';
export const runtime = 'nodejs';

export async function GET() {
  try {
    return NextResponse.json(getProviders());
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    return NextResponse.json({ error: message }, { status: 500 });
  }
}

export async function PUT(request: Request) {
  try {
    const body = (await request.json()) as {
      primaryBackend?: unknown;
      providers?: unknown;
    };
    if (!Array.isArray(body.providers)) {
      return NextResponse.json({ error: 'providers 必须是数组' }, { status: 400 });
    }

    const saved = saveProviders({
      primaryBackend: typeof body.primaryBackend === 'string' ? body.primaryBackend : '',
      providers: body.providers as Provider[],
    });
    return NextResponse.json(saved);
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    return NextResponse.json({ error: message }, { status: 400 });
  }
}

export async function DELETE(request: Request) {
  try {
    const body = (await request.json()) as { name?: unknown };
    if (typeof body.name !== 'string' || !body.name.trim()) {
      return NextResponse.json({ error: '缺少供应商名称' }, { status: 400 });
    }
    return NextResponse.json(deleteProvider(body.name.trim()));
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    return NextResponse.json({ error: message }, { status: 400 });
  }
}
