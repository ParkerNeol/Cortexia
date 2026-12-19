'use client';

/**
 * Electron preload 注入的桌面桥接。前端只跑在桌面壳里，
 * 通过 window.cortexiaDesktop 访问本地能力。
 */

export interface DesktopOpenResult {
  canceled: boolean;
  paths: string[];
}

export interface CortexiaDesktopBridge {
  isDesktop: true;
  platform: string;
  versions: { electron: string; chrome: string; node: string };
  /** 打开系统文件选择框，返回绝对路径 */
  openFiles(options?: { title?: string; filters?: { name: string; extensions: string[] }[] }): Promise<DesktopOpenResult>;
  /** 用系统默认程序打开路径 */
  openPath(target: string): Promise<{ ok: boolean; error?: string }>;
  /** 在资源管理器中定位文件 */
  showInFolder(target: string): Promise<void>;
  /** 发系统通知 */
  notify(title: string, body: string): Promise<void>;
  /** 获取拖入文件的绝对路径（Electron 32+ 移除了 File.path） */
  getPathForFile(file: File): string;
  /** 无边框窗口控制 */
  minimize(): Promise<void>;
  toggleMaximize(): Promise<boolean>;
  close(): Promise<void>;
  isMaximized(): Promise<boolean>;
  /** 主进程通知页面跳转（点击系统通知时） */
  onNavigate(callback: (href: string) => void): () => void;
}

declare global {
  interface Window {
    cortexiaDesktop?: CortexiaDesktopBridge;
  }
}

export function desktop(): CortexiaDesktopBridge | null {
  if (typeof window === 'undefined') return null;
  return window.cortexiaDesktop ?? null;
}
