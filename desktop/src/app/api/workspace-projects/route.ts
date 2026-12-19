import fs from 'node:fs';
import path from 'node:path';
import { NextResponse } from 'next/server';
import {
  PROJECTS_DIR,
  insideProjects,
  listProjects,
  projectView,
  readmeTemplate,
  safeName,
} from '@/lib/workspace-projects';

export const dynamic = 'force-dynamic';
export const runtime = 'nodejs';

export async function GET() {
  try {
    return NextResponse.json({ projects: listProjects() });
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    return NextResponse.json({ error: message }, { status: 500 });
  }
}

export async function POST(request: Request) {
  try {
    const body = (await request.json()) as { name?: unknown; description?: unknown };
    const name = safeName(body.name);
    if (!name) return NextResponse.json({ error: '项目名不能为空' }, { status: 400 });
    const description = String(body.description ?? '').trim();
    const folder = path.join(PROJECTS_DIR, name);
    if (!insideProjects(folder)) {
      return NextResponse.json({ error: '非法项目路径' }, { status: 400 });
    }
    const exists = fs.existsSync(folder);
    fs.mkdirSync(folder, { recursive: true });
    const readmePath = path.join(folder, 'README.md');
    if (!fs.existsSync(readmePath)) {
      fs.writeFileSync(readmePath, readmeTemplate(name, description), 'utf8');
    }
    return NextResponse.json({ ok: true, created: !exists, project: projectView(folder) });
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    return NextResponse.json({ error: message }, { status: 400 });
  }
}

export async function PATCH(request: Request) {
  try {
    const body = (await request.json()) as {
      action?: unknown;
      name?: unknown;
      newName?: unknown;
    };
    const action = String(body.action ?? '');
    const name = safeName(body.name);
    const folder = path.join(PROJECTS_DIR, name);
    if (!name || !insideProjects(folder) || !fs.existsSync(folder)) {
      return NextResponse.json({ error: '项目不存在' }, { status: 404 });
    }

    if (action === 'rename') {
      const newName = safeName(body.newName);
      if (!newName) return NextResponse.json({ error: '新项目名不能为空' }, { status: 400 });
      if (newName === name) return NextResponse.json({ ok: true, project: projectView(folder) });
      const target = path.join(PROJECTS_DIR, newName);
      if (!insideProjects(target)) {
        return NextResponse.json({ error: '非法项目路径' }, { status: 400 });
      }
      if (fs.existsSync(target)) {
        return NextResponse.json({ error: '同名项目已存在' }, { status: 409 });
      }
      fs.renameSync(folder, target);
      const readmePath = path.join(target, 'README.md');
      if (fs.existsSync(readmePath)) {
        const text = fs.readFileSync(readmePath, 'utf8');
        const updated = text.replace(/^#\s+.*$/m, `# ${newName}`);
        if (updated !== text) fs.writeFileSync(readmePath, updated, 'utf8');
      }
      return NextResponse.json({ ok: true, project: projectView(target) });
    }

    if (action === 'delete') {
      fs.rmSync(folder, { recursive: true, force: true });
      return NextResponse.json({ ok: true });
    }

    return NextResponse.json({ error: '未知操作' }, { status: 400 });
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    return NextResponse.json({ error: message }, { status: 400 });
  }
}
