/**
 * 装配 electron-builder 的 app 目录（resources/app）。
 *
 * 打包版不能依赖仓库里的 node_modules 和系统 python，所以这里做三件事：
 * 1. 把 .next-desktop 原样复制过去（含 BUILD_ID，主进程据此跳过构建）
 * 2. 按 next-server.js.nft.json 的追踪结果复制 Next 运行时依赖（pnpm 布局要拍平）
 * 3. 写一份最小 package.json，让 require.resolve('next/dist/bin/next') 能找到
 *
 * 产物：build/desktop-app/
 */

import { build } from 'esbuild';
import fs from 'node:fs';
import path from 'node:path';

const WEB_DIR = process.cwd();
const DIST_DIR = '.next-desktop';
const OUT_DIR = path.join(WEB_DIR, 'build', 'desktop-app');

function rmrf(target) {
  fs.rmSync(target, { recursive: true, force: true });
}

function copyFile(src, dest) {
  fs.mkdirSync(path.dirname(dest), { recursive: true });
  fs.copyFileSync(src, dest);
}

function copyDir(src, dest) {
  fs.cpSync(src, dest, { recursive: true, dereference: true });
}

// --- 1. esbuild 主进程 ------------------------------------------------------
rmrf(path.join(OUT_DIR, 'electron-dist'));
await build({
  bundle: true,
  platform: 'node',
  format: 'cjs',
  target: 'node20',
  entryPoints: ['electron/main.ts'],
  outfile: path.join(OUT_DIR, 'electron-dist', 'main.js'),
  external: ['electron', 'next', 'next/*'],
  sourcemap: false,
  logLevel: 'warning',
});
await build({
  bundle: true,
  platform: 'node',
  format: 'cjs',
  target: 'node20',
  entryPoints: ['electron/preload.ts'],
  outfile: path.join(OUT_DIR, 'electron-dist', 'preload.js'),
  external: ['electron'],
  sourcemap: false,
  logLevel: 'warning',
});
copyFile('electron/icon.ico', path.join(OUT_DIR, 'electron-dist', 'icon.ico'));

// --- 2. Next 构建产物 -------------------------------------------------------
const nextDist = path.join(WEB_DIR, DIST_DIR);
if (!fs.existsSync(path.join(nextDist, 'BUILD_ID'))) {
  console.error(`缺少 ${DIST_DIR}/BUILD_ID，先跑 next build`);
  process.exit(1);
}
rmrf(path.join(OUT_DIR, DIST_DIR));
copyDir(nextDist, path.join(OUT_DIR, DIST_DIR));
// 构建缓存和 trace 不参与运行，删掉省体积
for (const junk of ['cache', 'trace', 'trace-build', 'diagnostics']) {
  rmrf(path.join(OUT_DIR, DIST_DIR, junk));
}

// --- 3. Next 运行时依赖 -----------------------------------------------------
const manifestPath = path.join(nextDist, 'next-server.js.nft.json');
const manifest = JSON.parse(fs.readFileSync(manifestPath, 'utf-8'));
const nmOut = path.join(OUT_DIR, 'node_modules');
rmrf(nmOut);

// pnpm 的 .pnpm/<pkg>@<ver>/node_modules/<pkg> 布局要拍平成 node_modules/<pkg>，
// 否则运行时 require 解析不到。同名包以先到者为准（版本已经由 pnpm 锁定）。
const placed = new Set();
let copied = 0;
for (const rel of manifest.files) {
  const abs = path.resolve(nextDist, rel);
  if (!abs.includes(`${path.sep}node_modules${path.sep}`)) continue;
  const norm = abs.replace(/\\/g, '/');
  const marker = norm.lastIndexOf('/node_modules/');
  if (marker === -1) continue;
  const pkgRel = norm.slice(marker + '/node_modules/'.length);
  const segs = pkgRel.split('/');
  const pkgName = segs[0].startsWith('@') ? `${segs[0]}/${segs[1]}` : segs[0];
  if (placed.has(pkgName)) continue;
  if (!fs.existsSync(abs)) continue;

  // 从文件路径往上找到包根：pnpm 布局是 .../node_modules/<pkgName>/...
  const pkgMarker = `/node_modules/${pkgName}/`;
  const idx = norm.indexOf(pkgMarker);
  if (idx === -1) continue;
  const pkgRoot = path.resolve(norm.slice(0, idx + '/node_modules/'.length + pkgName.length));
  const dest = path.join(nmOut, pkgName);
  if (!fs.existsSync(dest)) {
    copyDir(pkgRoot, dest);
    copied += 1;
  }
  placed.add(pkgName);
}

// next 的 dist/esm 是给 ESM 构建用的，next start 走 CJS，删掉省 20MB
const nextEsm = path.join(nmOut, 'next', 'dist', 'esm');
if (fs.existsSync(nextEsm)) rmrf(nextEsm);

// 顶层依赖的符号链接在 pnpm 里指向 .pnpm，拍平后要补上
// next start 会读 next.config.ts，走 browserslist，需要 baseline-browser-mapping 和 caniuse-lite
const topLevel = ['next', 'react', 'react-dom', 'styled-jsx', '@next/env', '@swc/helpers', 'client-only', 'semver', 'sharp', '@img/colour', '@img/sharp-win32-x64', 'baseline-browser-mapping', 'caniuse-lite'];
for (const name of topLevel) {
  const dest = path.join(nmOut, name);
  if (fs.existsSync(dest)) continue;
  let src = path.join(WEB_DIR, 'node_modules', name);
  if (!fs.existsSync(src)) {
    // pnpm 不提升到顶层时，从 .pnpm store 里挑版本最高的那份
    const store = path.join(WEB_DIR, 'node_modules', '.pnpm');
    const prefix = name.replace('/', '+') + '@';
    const candidates = fs.existsSync(store)
      ? fs.readdirSync(store).filter((d) => d.startsWith(prefix)).sort()
      : [];
    if (candidates.length === 0) continue;
    src = path.join(store, candidates[candidates.length - 1], 'node_modules', name);
  }
  if (fs.existsSync(src)) {
    copyDir(fs.realpathSync(src), dest);
    copied += 1;
  }
}

// --- 3b. 依赖搬进 .next-desktop --------------------------------------------
// electron-builder 会按 package.json 的 dependencies 自动收集 node_modules，
// 排除规则又会被 from/to 规则覆盖。把依赖放进 .next-desktop/node_modules，
// 运行时 require 从 .next-desktop/server/... 往上找，正好命中。
const nmInDist = path.join(OUT_DIR, DIST_DIR, 'node_modules');
rmrf(nmInDist);
if (fs.existsSync(nmOut)) {
  fs.renameSync(nmOut, nmInDist);
}

// --- 3c. next.config -------------------------------------------------------
// 打包版不能带 next.config.ts：next start 会尝试临时装 TypeScript 才能读它。
// 构建产物已经定型，运行时配置只需要 distDir，写个 .mjs 就够。
fs.writeFileSync(
  path.join(OUT_DIR, 'next.config.mjs'),
  `export default { distDir: '${DIST_DIR}' };
`,
  'utf-8'
);

// --- 4. package.json --------------------------------------------------------
fs.writeFileSync(
  path.join(OUT_DIR, 'package.json'),
  JSON.stringify(
    { name: 'cortexia', productName: 'Cortexia', version: '0.1.0', private: true, main: 'electron-dist/main.js' },
    null,
    2
  ),
  'utf-8'
);

console.log(`app 目录就绪：${OUT_DIR}（依赖包 ${copied} 个）`);
