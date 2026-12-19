/**
 * 打包 electron/main.ts 与 preload.ts 为 CommonJS。
 * 只打包本地入口，electron 本身由运行时提供。
 */

import { build } from 'esbuild';
import { copyFileSync, mkdirSync } from 'node:fs';

/** @type {import('esbuild').BuildOptions} */
const shared = {
  bundle: true,
  platform: 'node',
  format: 'cjs',
  target: 'node20',
  // next 在运行时从 WEB_DIR/node_modules 解析，不要打进主进程包
  external: ['electron', 'next', 'next/*'],
  sourcemap: false,
  logLevel: 'info',
};

await Promise.all([
  build({ ...shared, entryPoints: ['electron/main.ts'], outfile: 'electron-dist/main.js' }),
  build({ ...shared, entryPoints: ['electron/preload.ts'], outfile: 'electron-dist/preload.js' }),
]);

// 窗口/任务栏图标：主进程用 __dirname/icon.ico 定位
mkdirSync('electron-dist', { recursive: true });
copyFileSync('electron/icon.ico', 'electron-dist/icon.ico');
