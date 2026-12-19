'use client';

import { Minus, Square, X } from 'lucide-react';
import { desktop } from '@/lib/runtime';

/**
 * 无边框窗口的控制按钮，固定在右上角，所有页面共享。
 * 桥接不存在时返回 null（理论上只在桌面壳里运行）。
 */
export function WindowControls() {
  const bridge = desktop();
  if (!bridge) return null;

  const noDrag = { WebkitAppRegion: 'no-drag' } as React.CSSProperties;

  return (
    <div
      className="fixed right-0 top-0 z-50 flex items-center"
      style={{ WebkitAppRegion: 'drag' } as React.CSSProperties}
    >
      <button
        onClick={() => void bridge.minimize()}
        title="最小化"
        style={noDrag}
        className="flex h-8 w-10 items-center justify-center text-muted-foreground hover:bg-sidebar-accent hover:text-foreground"
      >
        <Minus className="h-3.5 w-3.5" />
      </button>
      <button
        onClick={() => void bridge.toggleMaximize()}
        title="最大化 / 还原"
        style={noDrag}
        className="flex h-8 w-10 items-center justify-center text-muted-foreground hover:bg-sidebar-accent hover:text-foreground"
      >
        <Square className="h-3 w-3" />
      </button>
      <button
        onClick={() => void bridge.close()}
        title="关闭"
        style={noDrag}
        className="flex h-8 w-10 items-center justify-center text-muted-foreground hover:bg-[#ff4757] hover:text-white"
      >
        <X className="h-3.5 w-3.5" />
      </button>
    </div>
  );
}
