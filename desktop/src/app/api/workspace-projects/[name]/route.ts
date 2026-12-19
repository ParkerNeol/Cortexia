import { NextResponse } from 'next/server';
import { getProjectTree } from '@/lib/workspace-projects';

export const dynamic = 'force-dynamic';
export const runtime = 'nodejs';

export async function GET(
  _request: Request,
  { params }: { params: Promise<{ name: string }> }
) {
  const { name } = await params;
  const result = getProjectTree(name);
  if (!result) return NextResponse.json({ error: '项目不存在' }, { status: 404 });
  return NextResponse.json(result);
}
