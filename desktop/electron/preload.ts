/**
 * Electron preload：只暴露白名单能力，不暴露 Node。
 * 渲染进程通过 window.cortexiaDesktop 调用系统集成。
 */

import { contextBridge, ipcRenderer, webFrame, webUtils } from 'electron';
import type { IpcRendererEvent } from 'electron';

// 给所有发往本机 Next 服务的请求打上 Desktop 标记，BFF 据此放行本机工具。
// contextIsolation 下 preload 的 window 和页面不是同一个对象，直接改 window.fetch
// 页面看不到，必须在主世界执行。
const DESKTOP_HEADER_SCRIPT = `
(() => {
  if (window.__cortexiaDesktopFetchPatched) return;
  window.__cortexiaDesktopFetchPatched = true;
  const originalFetch = window.fetch.bind(window);
  window.fetch = (input, init) => {
    const target = typeof input === 'string' ? input
      : input instanceof URL ? input.href : input.url;
    if (target.startsWith('/') || target.startsWith('http://127.0.0.1') || target.startsWith('http://localhost')) {
      const headers = new Headers(init && init.headers);
      headers.set('x-cortexia-desktop', '1');
      return originalFetch(input, { ...(init || {}), headers });
    }
    return originalFetch(input, init);
  };
})();
`;

function patchMainWorldFetch(): void {
  // 页面每次导航都会重置主世界，所以每个 frame 都要注入一次
  const run = () => {
    void webFrame.executeJavaScript(DESKTOP_HEADER_SCRIPT).catch(() => {
      // 注入失败不阻断 preload 其余能力
    });
  };
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', run, { once: true });
  } else {
    run();
  }
}

patchMainWorldFetch();

contextBridge.exposeInMainWorld('cortexiaDesktop', {
  isDesktop: true as const,
  platform: process.platform,
  versions: {
    electron: process.versions.electron,
    chrome: process.versions.chrome,
    node: process.versions.node,
  },
  openFiles: (options?: { title?: string; filters?: { name: string; extensions: string[] }[] }) =>
    ipcRenderer.invoke('desktop:openFiles', options),
  openPath: (target: string) => ipcRenderer.invoke('desktop:openPath', target),
  showInFolder: (target: string) => ipcRenderer.invoke('desktop:showInFolder', target),
  notify: (title: string, body: string) => ipcRenderer.invoke('desktop:notify', title, body),
  getPathForFile: (file: File) => webUtils.getPathForFile(file),
  minimize: () => ipcRenderer.invoke('desktop:minimize'),
  toggleMaximize: () => ipcRenderer.invoke('desktop:toggleMaximize'),
  close: () => ipcRenderer.invoke('desktop:close'),
  isMaximized: () => ipcRenderer.invoke('desktop:isMaximized'),
  onNavigate: (callback: (href: string) => void) => {
    const handler = (_event: IpcRendererEvent, href: unknown) => {
      if (typeof href === 'string') callback(href);
    };
    ipcRenderer.on('desktop:navigate', handler);
    return () => ipcRenderer.removeListener('desktop:navigate', handler);
  },
});
