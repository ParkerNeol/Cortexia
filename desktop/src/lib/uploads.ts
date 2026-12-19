import fs from 'node:fs';
import path from 'node:path';

/**
 * 浏览器 multipart 上传的公共部分：把文件落到指定目录。
 * 只接受单层文件名，挡掉路径穿越；同名文件不覆盖，自动加 _2、_3。
 */

export interface SavedUpload {
  name: string;
  /** 相对 Cortexia 根目录的路径（正斜杠） */
  path: string;
  size: number;
}

/** 文件名清洗：去掉目录部分和非法字符，保留中文 */
export function sanitizeFileName(raw: string): string {
  const base = raw.split(/[\\/]/).pop() ?? '';
  const cleaned = base
    .replace(/[\u0000-\u001f<>:"|?*]/g, '_')
    .replace(/^\.+/, '')
    .trim();
  if (!cleaned || cleaned === '.' || cleaned === '..') throw new Error('文件名无效');
  if (cleaned.length > 160) throw new Error('文件名过长');
  return cleaned;
}

function uniquePath(dir: string, name: string): string {
  const ext = path.extname(name);
  const stem = name.slice(0, name.length - ext.length);
  let candidate = path.join(dir, name);
  let n = 2;
  while (fs.existsSync(candidate)) {
    candidate = path.join(dir, `${stem}_${n}${ext}`);
    n += 1;
  }
  return candidate;
}

export interface SaveUploadsOptions {
  root: string;
  /** 目标目录（绝对路径） */
  dir: string;
  /** 允许的扩展名（小写，带点） */
  allowedExts: Set<string>;
  /** 单文件大小上限 */
  maxBytes: number;
  /** 最多几个文件 */
  maxFiles: number;
}

/** 把 FormData 里的 file 字段逐个写入 dir，返回落盘结果 */
export async function saveUploads(form: FormData, opts: SaveUploadsOptions): Promise<SavedUpload[]> {
  const files = form.getAll('file').filter((v): v is File => v instanceof File && v.size > 0);
  if (files.length === 0) throw new Error('没有收到文件');
  if (files.length > opts.maxFiles) throw new Error(`一次最多上传 ${opts.maxFiles} 个文件`);

  // 先全部校验，再落盘，避免一半成功一半失败
  const planned: { file: File; name: string }[] = [];
  for (const file of files) {
    if (file.size > opts.maxBytes) {
      throw new Error(`「${file.name}」超过 ${Math.round(opts.maxBytes / 1024 / 1024)}MB 上限`);
    }
    const name = sanitizeFileName(file.name);
    const ext = path.extname(name).toLowerCase();
    if (!opts.allowedExts.has(ext)) {
      throw new Error(`「${name}」类型不支持（只接受 ${[...opts.allowedExts].join(' / ')}）`);
    }
    planned.push({ file, name });
  }

  fs.mkdirSync(opts.dir, { recursive: true });
  const saved: SavedUpload[] = [];
  for (const { file, name } of planned) {
    const target = uniquePath(opts.dir, name);
    const buf = Buffer.from(await file.arrayBuffer());
    fs.writeFileSync(target, buf);
    saved.push({
      name: path.basename(target),
      path: path.relative(opts.root, target).replace(/\\/g, '/'),
      size: buf.length,
    });
  }
  return saved;
}

/**
 * Desktop 壳专用：把本机绝对路径直接复制进 dir。
 * 大文件不必先读进浏览器再 multipart 回传，也绕开 50MB 上限。
 * 路径来自 Electron 原生对话框或拖拽，仍做扩展名与大小校验。
 */
export function saveLocalPaths(
  paths: string[],
  opts: Omit<SaveUploadsOptions, 'maxFiles'> & { maxFiles?: number }
): SavedUpload[] {
  const maxFiles = opts.maxFiles ?? 20;
  if (paths.length === 0) throw new Error('没有收到文件');
  if (paths.length > maxFiles) throw new Error(`一次最多 ${maxFiles} 个文件`);

  const planned: { src: string; name: string }[] = [];
  for (const raw of paths) {
    const src = path.resolve(raw);
    let stat: fs.Stats;
    try {
      stat = fs.statSync(src);
    } catch {
      throw new Error(`文件不存在：${src}`);
    }
    if (!stat.isFile()) throw new Error(`不是文件：${src}`);
    if (stat.size > opts.maxBytes) {
      throw new Error(`「${path.basename(src)}」超过 ${Math.round(opts.maxBytes / 1024 / 1024)}MB 上限`);
    }
    const name = sanitizeFileName(path.basename(src));
    const ext = path.extname(name).toLowerCase();
    if (!opts.allowedExts.has(ext)) {
      throw new Error(`「${name}」类型不支持（只接受 ${[...opts.allowedExts].join(' / ')}）`);
    }
    planned.push({ src, name });
  }

  fs.mkdirSync(opts.dir, { recursive: true });
  const saved: SavedUpload[] = [];
  for (const { src, name } of planned) {
    const target = uniquePath(opts.dir, name);
    // 源文件已经在目标目录里就不复制，避免自己拷自己
    if (path.resolve(target) === src) {
      saved.push({
        name: path.basename(src),
        path: path.relative(opts.root, src).replace(/\\/g, '/'),
        size: fs.statSync(src).size,
      });
      continue;
    }
    fs.copyFileSync(src, target);
    saved.push({
      name: path.basename(target),
      path: path.relative(opts.root, target).replace(/\\/g, '/'),
      size: fs.statSync(target).size,
    });
  }
  return saved;
}
