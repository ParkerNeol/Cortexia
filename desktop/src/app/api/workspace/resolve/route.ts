import { NextResponse } from 'next/server';
import fs from 'node:fs';
import path from 'node:path';
import { CORTEXIA_ROOT } from '@/lib/cortexia';

export const dynamic = 'force-dynamic';
export const runtime = 'nodejs';

/**
 * Desktop 壳：把工作区相对路径解析成绝对路径，交给系统打开。
 * 只允许工作区内的路径，防止前端拿任意路径去开程序。
 */
function resolveInWorkspace(rel: unknown): string | null {
  if (typeof rel !== 'string' || !rel.trim()) return null;
  const workspace = path.resolve(process.env.CORTEXIA_WORKSPACE || path.join(CORTEXIA_ROOT, 'workspace'));
  const abs = path.resolve(workspace, rel);
  const prefix = workspace.endsWith(path.sep) ? workspace : workspace + path.sep;
  if (abs !== workspace && !abs.startsWith(prefix)) return null;
  return abs;
}

/** GET ?path=相对路径 → { exists, absolute } */
export async function GET(request: Request) {
  const rel = new URL(request.url).searchParams.get('path');
  const abs = resolveInWorkspace(rel);
  if (!abs) return NextResponse.json({ error: '路径不在工作区内' }, { status: 400 });
  return NextResponse.json({ exists: fs.existsSync(abs), absolute: abs });
}
