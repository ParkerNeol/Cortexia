/**
 * 一键打包 Desktop 安装包。
 *
 * 步骤：
 *   1. next build（.next-desktop）
 *   2. PyInstaller 打 Python 后端 exe（已存在则跳过，--rebuild-backend 强制重建）
 *   3. 装配 build/desktop-app
 *   4. electron-builder 出 NSIS 安装包
 *
 * 用法：
 *   node scripts/package-desktop.mjs
 *   node scripts/package-desktop.mjs --skip-next      # 前端没改，复用现有构建
 *   node scripts/package-desktop.mjs --rebuild-backend
 */

import { spawnSync } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';

const WEB_DIR = process.cwd();
const REPO_ROOT = path.resolve(WEB_DIR, '..');
const BACKEND_EXE = path.join(REPO_ROOT, 'dist', 'cortexia-backend.exe');
const args = new Set(process.argv.slice(2));

function run(command, commandArgs, options = {}) {
  console.log(`\n> ${command} ${commandArgs.join(' ')}`);
  const result = spawnSync(command, commandArgs, {
    stdio: 'inherit',
    cwd: options.cwd ?? WEB_DIR,
    env: { ...process.env, ...(options.env ?? {}) },
    shell: process.platform === 'win32',
  });
  if (result.status !== 0) {
    console.error(`失败（退出码 ${result.status}）：${command}`);
    process.exit(result.status ?? 1);
  }
}

// --- 1. 前端构建 ------------------------------------------------------------
if (!args.has('--skip-next')) {
  run('npx', ['next', 'build'], {
    env: { CORTEXIA_NEXT_DIST_DIR: '.next-desktop', NODE_ENV: 'production' },
  });
} else if (!fs.existsSync(path.join(WEB_DIR, '.next-desktop', 'BUILD_ID'))) {
  console.error('--skip-next 但 .next-desktop/BUILD_ID 不存在，先跑一次完整构建');
  process.exit(1);
}

// --- 2. Python 后端 ---------------------------------------------------------
if (args.has('--rebuild-backend') || !fs.existsSync(BACKEND_EXE)) {
  run('python', ['-m', 'PyInstaller', 'cortexia_backend.spec', '--noconfirm',
    '--distpath', 'dist', '--workpath', 'build/pyinstaller'], { cwd: REPO_ROOT });
} else {
  console.log(`\n复用已有后端：${BACKEND_EXE}`);
}

// --- 3. 装配 app 目录 -------------------------------------------------------
run('node', ['scripts/prepare-desktop-app.mjs']);

// --- 4. electron-builder ----------------------------------------------------
run('npx', ['electron-builder', '--config', 'electron-builder.config.js', '--win', 'nsis'], {
  env: { ELECTRON_BUILDER_CACHE: path.join(REPO_ROOT, 'build', 'eb-cache') },
});

console.log('\n完成。安装包在 desktop/release/');
