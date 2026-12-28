/**
 * Electron 主进程：Cortexia Desktop 壳
 *
 * 职责边界：
 * - 只做窗口、系统集成、进程生命周期，不碰 Cortexia 数据
 * - 后端仍是 cortexia_api.py（127.0.0.1:8765），Next.js BFF 负责读写
 * - 退出时回收自己拉起的 Next 与 Python 子进程，避免端口残留
 */

import { app, BrowserWindow, dialog, ipcMain, Notification, shell } from 'electron';
import { spawn, spawnSync, type ChildProcess } from 'node:child_process';
import fs from 'node:fs';
import net from 'node:net';
import path from 'node:path';

const WEB_DIR = path.resolve(__dirname, '..');
const ROOT_DIR = path.resolve(WEB_DIR, '..');
const PORT = Number(process.env.CORTEXIA_DESKTOP_PORT || 5001);
const URL = `http://127.0.0.1:${PORT}`;
const API_URL = 'http://127.0.0.1:8765';
// 桌面壳始终跑生产构建：dev 模式会为每个页面常驻一个 webpack 子进程，
// 十几个 node 进程能把内存吃满。开发时用 pnpm dev:local 走浏览器。
const NEXT_DIST_DIR = '.next-desktop';

// ---------------------------------------------------------------------------
// 打包模式 vs 源码模式
//
// 源码模式：数据就在仓库根目录，Python 用系统解释器跑 .py，Next 用系统 node 跑。
// 打包模式：程序在 resources/ 里只读，数据写到 userData；Python 是随包带的 exe。
// 两种模式的差异集中在这里，下面的逻辑只认这几个常量。
// ---------------------------------------------------------------------------

const PACKAGED = app.isPackaged;
// 显式定名，保证 userData 是 %APPDATA%\Cortexia，不受 package.json name 影响
app.setName('Cortexia');
// 用户数据根：.cortexia/、project/、知识/ 等全部落在这里。
// 不用 app.getPath('userData')：Electron 在 ready 之前就缓存了它，
// 那时 setName 还没生效，会拿到 package.json 的 name（projects）。
// 首次启动时把仓库里已有的知识库复制过来，否则装完打开是空的。
const DATA_DIR = PACKAGED ? path.join(app.getPath('appData'), 'Cortexia') : ROOT_DIR;
const BUNDLED_DATA = PACKAGED ? path.join(process.resourcesPath, 'seed') : '';

const SEED_ENTRIES = ['.cortexia', 'project', '知识', '准知识', '笔记', '元笔记', '模板', 'skills', 'plugins'];

function seedUserData(): void {
  if (!BUNDLED_DATA || !fs.existsSync(BUNDLED_DATA)) {
    trace(`seed skipped: bundled=${BUNDLED_DATA} exists=${fs.existsSync(BUNDLED_DATA)}`);
    return;
  }
  // 用标记文件判断是否初始化过：Electron 自己也会在 userData 下建缓存目录，
  // 不能拿 .cortexia 是否存在当判据。
  const marker = path.join(DATA_DIR, '.cortexia', '.seeded');
  if (fs.existsSync(marker)) return;
  trace(`seeding user data from ${BUNDLED_DATA}`);
  fs.mkdirSync(path.join(DATA_DIR, '.cortexia'), { recursive: true });
  for (const entry of SEED_ENTRIES) {
    const src = path.join(BUNDLED_DATA, entry);
    if (!fs.existsSync(src)) {
      trace(`seed ${entry}: not bundled`);
      continue;
    }
    try {
      fs.cpSync(src, path.join(DATA_DIR, entry), { recursive: true, force: false, errorOnExist: false });
    } catch (error) {
      trace(`seed ${entry} failed: ${error instanceof Error ? error.message : String(error)}`);
    }
  }
  try {
    fs.writeFileSync(marker, new Date().toISOString(), 'utf-8');
  } catch {
    // 标记写不进去下次会重试，不影响使用
  }
}
// 代码根：打包后是 resources/app（含 .next-desktop 与 backend/）
const APP_DIR = PACKAGED ? path.join(process.resourcesPath, 'app') : WEB_DIR;
const BACKEND_EXE = path.join(process.resourcesPath, 'backend', 'cortexia-backend.exe');

const children: ChildProcess[] = [];

function trace(message: string): void {
  try {
    fs.mkdirSync(path.join(DATA_DIR, '.cortexia'), { recursive: true });
    fs.appendFileSync(path.join(DATA_DIR, '.cortexia', 'desktop_main.log'), `${new Date().toISOString()} ${message}
`);
  } catch {
    // 日志失败不影响启动
  }
}

trace(`boot packaged=${PACKAGED} data=${DATA_DIR} app=${APP_DIR}`);
let mainWindow: BrowserWindow | null = null;
let quitting = false;

// ---------------------------------------------------------------------------
// 子进程管理
// ---------------------------------------------------------------------------

function spawnChild(
  command: string,
  args: string[],
  options: { cwd: string; env?: Record<string, string>; label: string }
): ChildProcess {
  const logDir = path.join(DATA_DIR, '.cortexia');
  fs.mkdirSync(logDir, { recursive: true });
  const logFile = path.join(logDir, `desktop_${options.label}.log`);
  const out = fs.openSync(logFile, 'w');

  const child = spawn(command, args, {
    cwd: options.cwd,
    windowsHide: true,
    stdio: ['ignore', out, out],
    env: {
      ...process.env,
      ...options.env,
      PYTHONIOENCODING: 'utf-8',
      PYTHONUTF8: '1',
    },
  });
  child.on('exit', (code) => {
    if (!quitting) console.warn(`[desktop] ${options.label} 退出，code=${code}`);
  });
  children.push(child);
  return child;
}

function killChildren(): void {
  for (const child of children) {
    if (child.exitCode !== null) continue;
    try {
      if (process.platform === 'win32' && child.pid) {
        // Next/Python 会派生孙进程，必须整棵树杀掉。
        // 用同步版：异步 spawn 在 before-quit/exit 里跑，主进程先退走，taskkill 还没执行完
        // 子进程就成了孤儿（下次启动会静默复用旧后端/旧前端服务）。
        spawnSync('taskkill', ['/pid', String(child.pid), '/T', '/F'], {
          windowsHide: true,
          stdio: 'ignore',
        });
      } else {
        child.kill('SIGTERM');
      }
    } catch {
      // 忽略回收失败
    }
  }
  children.length = 0;
}

function waitForPort(port: number, timeoutMs: number): Promise<void> {
  const deadline = Date.now() + timeoutMs;
  return new Promise((resolve, reject) => {
    const attempt = () => {
      const socket = net.connect({ host: '127.0.0.1', port });
      socket.once('connect', () => {
        socket.destroy();
        resolve();
      });
      socket.once('error', () => {
        socket.destroy();
        if (Date.now() > deadline) {
          reject(new Error(`端口 ${port} 在 ${timeoutMs / 1000}s 内未就绪`));
        } else {
          setTimeout(attempt, 400);
        }
      });
    };
    attempt();
  });
}

function nextBuildId(): string | null {
  try {
    return fs.readFileSync(path.join(APP_DIR, NEXT_DIST_DIR, 'BUILD_ID'), 'utf-8').trim();
  } catch {
    return null;
  }
}

function buildNext(): Promise<void> {
  // 打包版没有 node 也没有源码依赖，构建必须在打包阶段完成
  if (PACKAGED) {
    return Promise.reject(new Error('安装包内缺少前端构建产物，请重新安装'));
  }
  trace('building next (production)');
  return new Promise((resolve, reject) => {
    const child = spawnChild(process.env.CORTEXIA_NODE || 'node', [require.resolve('next/dist/bin/next'), 'build'], {
      cwd: APP_DIR,
      label: 'build',
      env: { CORTEXIA_NEXT_DIST_DIR: NEXT_DIST_DIR, NODE_ENV: 'production' },
    });
    child.on('exit', (code) => {
      if (code === 0) resolve();
      else reject(new Error(`next build 失败（退出码 ${code}），详见 .cortexia/desktop_build.log`));
    });
  });
}

function startNext(): Promise<void> {
  // 没有构建产物就先构建一次；之后每次启动都直接复用
  if (!nextBuildId() && !PACKAGED) return buildNext().then(() => startNextServer());
  return startNextServer();
}

function portBusy(port: number): Promise<boolean> {
  return new Promise((resolve) => {
    const socket = net.connect({ host: '127.0.0.1', port });
    socket.once('connect', () => {
      socket.destroy();
      resolve(true);
    });
    socket.once('error', () => {
      socket.destroy();
      resolve(false);
    });
  });
}

async function startNextServer(): Promise<void> {
  // 5001 被上次崩溃残留的进程占着时，下面的 next 会绑定失败，但 waitForPort 照样通过，
  // 界面就一直跑旧构建。留一条日志，别让它静默发生。
  if (await portBusy(PORT)) trace(`port ${PORT} 已被占用，复用现有服务（可能是旧构建）`);
  // 打包版依赖在 .next-desktop/node_modules 下，主进程从 app.asar/electron-dist
  // 往上解析不到，必须显式拼路径
  const nextBin = PACKAGED
    ? path.join(APP_DIR, NEXT_DIST_DIR, 'node_modules', 'next', 'dist', 'bin', 'next')
    : require.resolve('next/dist/bin/next');
  const args = [nextBin, 'start', '-H', '127.0.0.1', '-p', String(PORT)];

  trace(`starting next: ${args.join(' ')}`);
  // 打包版用 Electron 自带的 node（ELECTRON_RUN_AS_NODE），用户机器不需要装 node；
  // 源码版用系统 node，别让 Electron 主进程再派生一套 Chromium 进程树。
  const nodeBin = PACKAGED ? process.execPath : process.env.CORTEXIA_NODE || 'node';
  spawnChild(nodeBin, args, {
    cwd: APP_DIR,
    label: 'next',
    env: {
      PORT: String(PORT),
      NODE_ENV: 'production',
      CORTEXIA_NEXT_DIST_DIR: NEXT_DIST_DIR,
      // BFF 读写数据根、调 CLI 都靠这几个变量
      CORTEXIA_ROOT: DATA_DIR,
      CORTEXIA_HOME: DATA_DIR,
      CORTEXIA_BACKEND_EXE: PACKAGED ? BACKEND_EXE : '',
      CORTEXIA_MANAGED_BACKEND: '1',
      ...(PACKAGED ? { ELECTRON_RUN_AS_NODE: '1' } : {}),
    },
  });

  await waitForPort(PORT, 30_000);
}

function startPython(): void {
  // 端口已被占用（例如手动跑着 cortexia_api.py）就不重复拉起
  const probe = net.connect({ host: '127.0.0.1', port: 8765 });
  probe.once('connect', () => probe.destroy());
  probe.once('error', () => {
    probe.destroy();
    const env: Record<string, string> = { CORTEXIA_HOME: DATA_DIR };
    if (PACKAGED) {
      spawnChild(BACKEND_EXE, ['api', '--port', '8765'], {
        cwd: DATA_DIR,
        label: 'api',
        env,
      });
    } else {
      spawnChild(process.env.CORTEXIA_PYTHON || 'python', ['cortexia_api.py', '--port', '8765'], {
        cwd: ROOT_DIR,
        label: 'api',
        env,
      });
    }
  });
}

function startDaemon(): void {
  // 主动守护进程（含空闲后台工作者）；单实例锁在 daemon.lock，重复启动会自行退出
  const env: Record<string, string> = { CORTEXIA_HOME: DATA_DIR };
  if (PACKAGED) {
    spawnChild(BACKEND_EXE, ['daemon'], {
      cwd: DATA_DIR,
      label: 'daemon',
      env,
    });
  } else {
    spawnChild(process.env.CORTEXIA_PYTHON || 'python', ['-u', 'cortexia_proactive_daemon.py'], {
      cwd: ROOT_DIR,
      label: 'daemon',
      env,
    });
  }
}

// ---------------------------------------------------------------------------
// 窗口
// ---------------------------------------------------------------------------

interface WindowBounds {
  x?: number;
  y?: number;
  width: number;
  height: number;
}

function boundsFile(): string {
  return path.join(DATA_DIR, '.cortexia', 'window.json');
}

function loadWindowBounds(): WindowBounds | null {
  try {
    const data = JSON.parse(fs.readFileSync(boundsFile(), 'utf-8')) as WindowBounds;
    if (typeof data.width !== 'number' || typeof data.height !== 'number') return null;
    return data;
  } catch {
    return null;
  }
}

function saveWindowBounds(): void {
  if (!mainWindow || mainWindow.isMaximized() || mainWindow.isMinimized()) return;
  try {
    const { x, y, width, height } = mainWindow.getBounds();
    fs.mkdirSync(path.dirname(boundsFile()), { recursive: true });
    fs.writeFileSync(boundsFile(), JSON.stringify({ x, y, width, height }), 'utf-8');
  } catch {
    // 记不住位置不影响使用
  }
}

function createWindow(): void {
  const bounds = loadWindowBounds();
  mainWindow = new BrowserWindow({
    width: bounds?.width ?? 1440,
    height: bounds?.height ?? 900,
    x: bounds?.x,
    y: bounds?.y,
    minWidth: 960,
    minHeight: 640,
    show: false,
    backgroundColor: '#0b0f14',
    title: 'Cortexia',
    icon: path.join(__dirname, 'icon.ico'),
    // 去掉系统标题栏，页面顶部自己当标题栏（拖拽区由 CSS -webkit-app-region 指定）
    frame: false,
    autoHideMenuBar: true,
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: false,
      // 最小化后 Chromium 默认把定时器/动画降到 1Hz，聊天流式更新会卡着不动；
      // 桌面应用常驻后台，关掉节流让流继续渲染。
      backgroundThrottling: false,
    },
  });

  // 关闭窗口即退出，后台不留进程
  mainWindow.once('ready-to-show', () => mainWindow?.show());
  mainWindow.on('close', () => saveWindowBounds());
  mainWindow.on('closed', () => {
    mainWindow = null;
  });

  // 外部链接交给系统浏览器，别在应用里开
  mainWindow.webContents.setWindowOpenHandler(({ url }) => {
    if (/^https?:/.test(url)) void shell.openExternal(url);
    return { action: 'deny' };
  });

  void mainWindow.loadURL(URL);
}

function focusMainWindow(): void {
  if (!mainWindow) {
    createWindow();
    return;
  }
  if (mainWindow.isMinimized()) mainWindow.restore();
  mainWindow.show();
  mainWindow.focus();
}

/**
 * 主动消息轮询：每 30 秒问一次本机 API，有可投递消息就弹系统通知。
 * 放在主进程里，窗口隐藏/最小化也能工作。
 */
function startOutboxPoller(): void {
  if (!Notification.isSupported()) return;
  const seen = new Set<string>();
  let running = false;

  const tick = async () => {
    if (running) return;
    running = true;
    try {
      const res = await fetch(`${API_URL}/proactive/outbox?channel=desktop`, {
        cache: 'no-store',
        signal: AbortSignal.timeout(3000),
      });
      if (!res.ok) return;
      const json = (await res.json()) as { items?: unknown };
      const items = Array.isArray(json.items) ? json.items : [];
      if (seen.size > 500) seen.clear();
      for (const raw of items) {
        if (!raw || typeof raw !== 'object') continue;
        const item = raw as {
          id?: unknown;
          kind?: unknown;
          title?: unknown;
          plain?: unknown;
          body?: unknown;
        };
        const id = typeof item.id === 'string' ? item.id : '';
        const kind = typeof item.kind === 'string' ? item.kind : 'notice';
        // 火花由会话页显示（带「火花」收藏按钮并由会话页回执），主进程不弹通知、不回执
        if (kind === 'spark') continue;
        if (!id || seen.has(id)) continue;
        seen.add(id);
        const title = typeof item.title === 'string' ? item.title : 'Cortexia';
        const text =
          typeof item.plain === 'string'
            ? item.plain
            : typeof item.body === 'string'
              ? item.body
              : '';
        const notification = new Notification({
          title,
          body: text.slice(0, 300),
        });
        notification.on('click', () => {
          focusMainWindow();
          const href =
            kind === 'digest' || kind === 'brief' ? '/session' : '/schedule';
          mainWindow?.webContents.send('desktop:navigate', href);
        });
        notification.show();
        void fetch(`${API_URL}/proactive/ack`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ item_id: id, channel: 'desktop' }),
        }).catch(() => {});
      }
    } catch {
      // 后端还没起来时静默重试
    } finally {
      running = false;
    }
  };

  setTimeout(() => void tick(), 8_000);
  setInterval(() => void tick(), 30_000);
}

// ---------------------------------------------------------------------------
// IPC：系统集成
// ---------------------------------------------------------------------------

function registerIpc(): void {
  ipcMain.handle('desktop:openFiles', async (_event, options?: { title?: string; filters?: { name: string; extensions: string[] }[] }) => {
    if (!mainWindow) return { canceled: true, paths: [] };
    const result = await dialog.showOpenDialog(mainWindow, {
      title: options?.title ?? '选择文件',
      properties: ['openFile', 'multiSelections'],
      filters: options?.filters,
    });
    return { canceled: result.canceled, paths: result.filePaths };
  });

  ipcMain.handle('desktop:openPath', async (_event, target: unknown) => {
    if (typeof target !== 'string' || !target) return { ok: false, error: '路径为空' };
    const error = await shell.openPath(target);
    return error ? { ok: false, error } : { ok: true };
  });

  ipcMain.handle('desktop:showInFolder', async (_event, target: unknown) => {
    if (typeof target === 'string' && target) shell.showItemInFolder(target);
  });

  ipcMain.handle('desktop:notify', (_event, title: unknown, body: unknown) => {
    if (!Notification.isSupported()) return;
    new Notification({
      title: typeof title === 'string' ? title : 'Cortexia',
      body: typeof body === 'string' ? body : '',
    }).show();
  });

  // 无边框窗口的窗口控制
  ipcMain.handle('desktop:minimize', () => mainWindow?.minimize());
  ipcMain.handle('desktop:toggleMaximize', () => {
    if (!mainWindow) return false;
    if (mainWindow.isMaximized()) mainWindow.unmaximize();
    else mainWindow.maximize();
    return mainWindow.isMaximized();
  });
  ipcMain.handle('desktop:close', () => mainWindow?.close());
  ipcMain.handle('desktop:isMaximized', () => mainWindow?.isMaximized() ?? false);
}

// ---------------------------------------------------------------------------
// 生命周期
// ---------------------------------------------------------------------------

if (!app.requestSingleInstanceLock()) {
  app.quit();
} else {
  app.on('second-instance', () => {
    if (!mainWindow) return;
    if (mainWindow.isMinimized()) mainWindow.restore();
    mainWindow.focus();
  });

  // 任务栏图标靠 AUMID 关联开始菜单里同 ID 的快捷方式，图标从快捷方式读。
// 源码模式用独立 AUMID：与安装包（electron-builder 用 appId 写快捷方式）同 ID 时，
// 壳会解析到其中任意一条，安装版残留的快捷方式会让源码版显示成默认图标。
const APP_AUMID = PACKAGED ? 'com.cortexia.desktop' : 'com.cortexia.desktop.dev';
const DEV_ICON = path.join(__dirname, 'icon.ico');

/**
 * 源码模式没有安装包，自己写一条开始菜单快捷方式，任务栏才取得到图标。
 *
 * 壳在窗口出现时还会按进程 AUMID 自己补一条以 exe 名为准的快捷方式（Electron.lnk），
 * 那条不带图标；任务栏按 AUMID 解析时可能取到它，就退回 exe 的默认图标。
 * 所以除了写自己这条，还要把所有起本程序的快捷方式都补上图标。
 */
function ensureDevShortcut(): void {
  const programs = path.join(app.getPath('appData'), 'Microsoft', 'Windows', 'Start Menu', 'Programs');
  try {
    // 'create' 在已存在时覆盖；'replace' 在文件不存在时静默失败，不能用来首次创建
    shell.writeShortcutLink(path.join(programs, 'Cortexia Dev.lnk'), 'create', {
      target: process.execPath,
      args: `"${WEB_DIR}"`,
      icon: DEV_ICON,
      iconIndex: 0,
      appUserModelId: APP_AUMID,
      description: 'Cortexia Desktop (source mode)',
    });
  } catch (error) {
    trace(`dev shortcut failed: ${error instanceof Error ? error.message : String(error)}`);
  }
}

/** 把开始菜单里所有指向本程序的快捷方式补上图标。壳那条在窗口出现后才生成，要多跑几次。 */
function patchDevShortcuts(): void {
  if (PACKAGED) return;
  const programs = path.join(app.getPath('appData'), 'Microsoft', 'Windows', 'Start Menu', 'Programs');
  let names: string[];
  try {
    names = fs.readdirSync(programs);
  } catch {
    return;
  }
  const execPath = process.execPath.toLowerCase();
  for (const name of names) {
    if (!name.toLowerCase().endsWith('.lnk')) continue;
    const file = path.join(programs, name);
    let link: Electron.ShortcutDetails;
    try {
      link = shell.readShortcutLink(file);
    } catch {
      continue;
    }
    if (!link.target || path.resolve(link.target).toLowerCase() !== execPath) continue;
    if (link.icon && path.resolve(link.icon).toLowerCase() === DEV_ICON.toLowerCase()) continue;
    try {
      shell.writeShortcutLink(file, 'update', {
        target: link.target,
        args: link.args || `"${WEB_DIR}"`,
        icon: DEV_ICON,
        iconIndex: 0,
      });
      trace(`patched shortcut icon: ${name}`);
    } catch (error) {
      trace(`patch ${name} failed: ${error instanceof Error ? error.message : String(error)}`);
    }
  }
}

app.whenReady().then(async () => {
    // Windows 任务栏靠 AUMID 关联开始菜单快捷方式里的图标：
    // 安装包由打包器写快捷方式，源码模式靠上面的 ensureDevShortcut 写。
    if (process.platform === 'win32') {
      app.setAppUserModelId(APP_AUMID);
      if (!PACKAGED) ensureDevShortcut();
    }
    trace('ready');
    seedUserData();
    registerIpc();
    startPython();
    startDaemon();
    try {
      await startNext();
    } catch (error) {
      const message = error instanceof Error ? error.message : String(error);
      trace(`startNext failed: ${message}`);
      dialog.showErrorBox(
        'Cortexia 启动失败',
        `${message}\n\n日志目录：${path.join(DATA_DIR, '.cortexia')}`
      );
      app.quit();
      return;
    }
    trace('next ready, creating window');
    createWindow();
    startOutboxPoller();
    if (process.platform === 'win32' && !PACKAGED) {
      // 壳补的那条快捷方式是窗口出现时生成的，隔几秒再补两次兜住
      patchDevShortcuts();
      setTimeout(patchDevShortcuts, 1_500);
      setTimeout(patchDevShortcuts, 5_000);
    }

    app.on('activate', () => {
      if (BrowserWindow.getAllWindows().length === 0) createWindow();
    });
  });

  app.on('before-quit', () => {
    quitting = true;
    killChildren();
  });

  app.on('window-all-closed', () => {
    app.quit();
  });

  // 主进程异常退出时也要回收子进程，避免 5001/8765 残留
  process.on('exit', () => {
    quitting = true;
    killChildren();
  });
}
