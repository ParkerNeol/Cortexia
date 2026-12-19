/**
 * electron-builder 配置：把 build/desktop-app + Python 后端 exe 打成 NSIS 安装包。
 *
 * 前置：
 *   1. next build（CORTEXIA_NEXT_DIST_DIR=.next-desktop）
 *   2. python -m PyInstaller cortexia_backend.spec（产物 dist/cortexia-backend.exe）
 *   3. node scripts/prepare-desktop-app.mjs
 *
 * 打包命令：node scripts/package-desktop.mjs
 */

const path = require('node:path');

const WEB_DIR = __dirname;
const REPO_ROOT = path.resolve(WEB_DIR, '..');
const BACKEND_EXE = path.join(REPO_ROOT, 'dist', 'cortexia-backend.exe');
// workspace/ 是做题沙箱，动辄几百 MB，不随包发
const SEED_ENTRIES = ['.cortexia', 'project', '知识', '准知识', '笔记', '元笔记', '模板', 'skills', 'plugins'];

module.exports = {
  appId: 'com.cortexia.desktop',
  productName: 'Cortexia',
  copyright: 'Copyright © 2026 Cortexia',
  directories: {
    output: path.join(WEB_DIR, 'release'),
    buildResources: path.join(WEB_DIR, 'electron'),
  },
  // electron-builder 会先按 package.json 收集项目根的文件（含整个 pnpm store
  // 和开发用的旧 electron-dist/），再叠加下面的 from/to 规则。所以：
  // 1. 排除规则必须写在 from/to 之前，否则会被包含规则覆盖
  // 2. 必须显式排除 node_modules 和 electron-dist，否则装出来的包跑旧代码
  // 3. app 目录里按 Next 追踪结果拍平的那十几个包不受影响，它们在 from 规则里
  files: [
    '!src/**',
    '!scripts/**',
    '!electron/**',
    '!electron-dist/**',
    '!public/**',
    '!.next/**',
    '!.next-desktop/**',
    '!build/**',
    '!release/**',
    '!node_modules/**',
    '!node_modules',
    {
      from: path.join(WEB_DIR, 'build', 'desktop-app'),
      to: '.',
      filter: ['**/*'],
    },
  ],
  npmRebuild: false,
  extraResources: [
    {
      from: BACKEND_EXE,
      to: 'backend/cortexia-backend.exe',
    },
    // 首次启动时复制到 userData 的初始知识库
    ...SEED_ENTRIES.map((entry) => ({ from: path.join(REPO_ROOT, entry), to: `seed/${entry}` })),
  ],
  // 本机 Electron 已经下好了，别再联网拉（公司网络证书链会挂）
  electronDist: path.join(WEB_DIR, 'node_modules', 'electron', 'dist'),
  electronDownload: { cache: path.join(WEB_DIR, '..', 'build', 'eb-cache') },
  // 不打 asar：Next 运行时要从 .next-desktop 往上找 node_modules，
  // asar 是单文件，往上的路径解析会 ENOTDIR。安装包体积差不了多少。
  asar: false,
  win: {
    target: [{ target: 'nsis', arch: ['x64'] }],
    icon: path.join(WEB_DIR, 'electron', 'icon.ico'),
    artifactName: 'Cortexia-Setup-${version}.${ext}',
  },
  nsis: {
    oneClick: false,
    perMachine: false,
    allowToChangeInstallationDirectory: true,
    createDesktopShortcut: true,
    createStartMenuShortcut: true,
    shortcutName: 'Cortexia',
    uninstallDisplayName: 'Cortexia',
    deleteAppDataOnUninstall: false,
  },
};
