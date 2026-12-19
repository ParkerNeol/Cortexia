# Cortexia Desktop 壳

同一个 Next.js 前端，两种运行形态：

| 形态 | 启动方式 | 能力 |
|------|----------|------|
| Web | 浏览器打开 `127.0.0.1:5000` | 聊天、知识检索、图谱、只读浏览；本机工具强制关闭 |
| Desktop | 双击 Electron 应用 | 以上全部 + 本机工具、文件选择、拖拽摄入、打开目录、系统通知 |

## 结构

```
desktop/
├── electron/
│   ├── main.ts        # 主进程：窗口、子进程、系统集成
│   └── preload.ts     # 白名单桥接 window.cortexiaDesktop
├── electron-dist/     # esbuild 产物（gitignore）
└── src/lib/runtime.ts # 前端判断 isDesktop / 调用桥接
```

主进程只做壳，不碰数据：

```
Electron 主进程
  ├── 首次启动：next build → .next-desktop
  ├── 拉起 Next 生产服务（系统 node，127.0.0.1:5001）
  ├── 拉起 cortexia_api.py（8765，若未运行）
  └── 退出时 taskkill /T 回收整棵进程树
```

Next 用系统 node 跑，不用 `process.execPath`，否则 Electron 会再派生一套 Chromium 进程。
BFF 通过 `CORTEXIA_MANAGED_BACKEND=1` 知道 Python 由主进程管理，只等待不重复拉起。

数据读写仍然全部发生在 Next BFF 里，桌面壳只是多了一层系统能力。

## 启动

双击项目根目录的 `启动Cortexia.vbs`，或：

```bash
cd desktop
corepack pnpm desktop          # 构建主进程包并启动
```

首次启动如果没有 `.next-desktop/BUILD_ID`，主进程会自动跑一次 `next build`（约 1-3 分钟，
日志在 `.cortexia/desktop_build.log`），之后每次都是秒开。

桌面壳始终跑生产构建。开发调试用浏览器版：

```bash
corepack pnpm dev:local        # 端口 5000
```

两者用不同的 `.next` 目录，可以同时跑。

## 内存

桌面壳常驻进程约 600MB：Electron 主进程 + 渲染进程 + GPU/utility 子进程 + 一个 node
（Next 生产服务）+ 一个 python（cortexia_api）。

不要用 `next dev` 跑桌面壳：dev 模式每访问一个页面就常驻一个 webpack 子进程，
十几个 node 进程能吃掉几个 GB。生产构建只有一个 node 进程。

日志：

- `.cortexia/desktop_main.log` — 主进程启动轨迹
- `.cortexia/desktop_next.log` — Next 输出
- `.cortexia/desktop_api.log` — Python API 输出

## 桌面专属能力

| 能力 | 前端入口 | 实现 |
|------|----------|------|
| 本机工具开关 | 会话页「本机工具」下拉 | 只有带 `x-cortexia-desktop: 1` 头的请求才放行，BFF 兜底 |
| 摄入本机文件 | 会话页按钮 / 拖拽到聊天区 | `dialog.showOpenDialog` → `/api/knowledge/import-local` 直接复制进 `待处理/` |
| 导入本机会话记录 | 历史页「导入本机文件」 | `/api/sessions/import-local` |
| 知识页导入 | 知识页「导入本机文件」 | 同上，大文件不走浏览器上传 |
| 打开项目根目录 | 设置页「系统信息」 | `shell.openPath` |

`import-local` 接口绕开浏览器 multipart，单文件上限 200MB，扩展名白名单与上传接口一致。

## 安全边界

- `contextIsolation: true`、`nodeIntegration: false`，渲染进程只能看到 preload 暴露的白名单方法
- 外部链接一律交给系统浏览器
- 本机工具仍受 `cortexia_permissions.py` 的 off/readonly/ask/auto 与危险命令拦截约束
- Web 壳即使伪造请求头也拿不到工具：preload 的 fetch 包装只存在于 Electron 渲染进程里，
  普通浏览器无法注入自定义头到同源请求之外（BFF 只认这个头，且 Web 页面没有代码去设置它）

## 打包（待做）

现在靠 `启动Cortexia.vbs` 从源码目录启动，依赖本机已装 Node、Python、pnpm 依赖。
要发给别人或做成安装包，还需要用 electron-builder 把 `desktop`、`node_modules`、
`.next-desktop` 和 Python 解释器一起打进 asar/exe。
