import fs from 'node:fs';
import path from 'node:path';
import { CORTEXIA_ROOT } from './cortexia';

export const PROJECTS_DIR = path.join(CORTEXIA_ROOT, 'workspace', '项目');
const SKIP_DIRS = new Set(['node_modules', '.git', '.next', '.venv', 'venv', 'dist', 'build']);

export interface WorkspaceProject {
  name: string;
  title: string;
  description: string;
  path: string;
  relPath: string;
  readmePath: string;
  hasReadme: boolean;
  fileCount: number;
  updatedAt: string;
  readme: string;
}

export interface ProjectTreeNode {
  name: string;
  type: 'dir' | 'file';
  relPath: string;
  path: string;
  size: number;
  children?: ProjectTreeNode[];
}

export function safeName(value: unknown): string {
  return String(value ?? '')
    .trim()
    .replace(/[\\/:*?"<>|\r\n\t]+/g, '-')
    .replace(/^[ .-]+|[ .-]+$/g, '')
    .slice(0, 60);
}

export function insideProjects(target: string): boolean {
  const root = path.resolve(PROJECTS_DIR);
  const rel = path.relative(root, path.resolve(target));
  return Boolean(rel) && !rel.startsWith('..') && !path.isAbsolute(rel);
}

/** 已存在的项目目录；名字不做清洗，但拒绝路径分隔符和越界。 */
export function resolveProject(name: unknown): string | null {
  const raw = String(name ?? '').trim();
  if (!raw || raw === '.' || raw === '..') return null;
  if (raw.includes('/') || raw.includes('\\')) return null;
  const folder = path.join(PROJECTS_DIR, raw);
  if (!insideProjects(folder)) return null;
  try {
    if (!fs.statSync(folder).isDirectory()) return null;
  } catch {
    return null;
  }
  return folder;
}

function readReadme(folder: string) {
  const readmePath = path.join(folder, 'README.md');
  if (!fs.existsSync(readmePath)) {
    return {
      title: path.basename(folder),
      description: '',
      readme: '',
      readmePath,
      hasReadme: false,
    };
  }
  const text = fs.readFileSync(readmePath, 'utf8');
  const title = text.match(/^#\s+(.+)$/m)?.[1]?.trim() || path.basename(folder);
  let description = '';
  let afterTitle = false;
  for (const line of text.split(/\r?\n/)) {
    const trimmed = line.trim();
    if (!trimmed) continue;
    if (trimmed.startsWith('# ')) {
      afterTitle = true;
      continue;
    }
    if (afterTitle && !trimmed.startsWith('#')) {
      description = trimmed;
      break;
    }
  }
  return {
    title,
    description,
    readme: text.slice(0, 20_000),
    readmePath,
    hasReadme: true,
  };
}

function countFiles(dir: string): number {
  let count = 0;
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    if (entry.isDirectory()) {
      if (SKIP_DIRS.has(entry.name)) continue;
      count += countFiles(path.join(dir, entry.name));
      continue;
    }
    count += 1;
  }
  return count;
}

export function projectView(folder: string): WorkspaceProject {
  const meta = readReadme(folder);
  let updatedAt = '';
  try {
    updatedAt = fs.statSync(meta.readmePath).mtime.toISOString();
  } catch {
    try {
      updatedAt = fs.statSync(folder).mtime.toISOString();
    } catch {
      updatedAt = '';
    }
  }
  let fileCount = 0;
  try {
    fileCount = countFiles(folder);
  } catch {
    fileCount = 0;
  }
  return {
    name: path.basename(folder),
    ...meta,
    path: folder,
    relPath: `workspace/项目/${path.basename(folder)}`,
    fileCount,
    updatedAt,
  };
}

export function listProjects(): WorkspaceProject[] {
  if (!fs.existsSync(PROJECTS_DIR)) return [];
  const projects: WorkspaceProject[] = [];
  for (const entry of fs.readdirSync(PROJECTS_DIR, { withFileTypes: true })) {
    if (!entry.isDirectory()) continue;
    projects.push(projectView(path.join(PROJECTS_DIR, entry.name)));
  }
  return projects.sort((a, b) => b.updatedAt.localeCompare(a.updatedAt));
}

export function buildTree(folder: string, relBase = ''): ProjectTreeNode[] {
  const entries = fs
    .readdirSync(folder, { withFileTypes: true })
    .filter((entry) => !SKIP_DIRS.has(entry.name))
    .sort((a, b) => {
      if (a.isDirectory() !== b.isDirectory()) return a.isDirectory() ? -1 : 1;
      return a.name.localeCompare(b.name, 'zh-CN');
    });
  return entries.map((entry) => {
    const abs = path.join(folder, entry.name);
    const relPath = relBase ? `${relBase}/${entry.name}` : entry.name;
    if (entry.isDirectory()) {
      return {
        name: entry.name,
        type: 'dir' as const,
        relPath,
        path: abs,
        size: 0,
        children: buildTree(abs, relPath),
      };
    }
    let size = 0;
    try {
      size = fs.statSync(abs).size;
    } catch {
      size = 0;
    }
    return { name: entry.name, type: 'file' as const, relPath, path: abs, size };
  });
}

export function getProjectTree(name: unknown): {
  project: WorkspaceProject;
  tree: ProjectTreeNode[];
} | null {
  const folder = resolveProject(name);
  if (!folder) return null;
  return { project: projectView(folder), tree: buildTree(folder) };
}

export function readmeTemplate(name: string, description: string): string {
  const desc = description.trim() || '（待补充）';
  const today = new Date().toLocaleDateString('sv-SE');
  return (
    `# ${name}\n\n` +
    `${desc}\n\n` +
    `## 目标\n\n` +
    `- [ ] 写下第一件要做的事\n\n` +
    `## 进展\n\n` +
    `- ${today} 项目创建\n`
  );
}
