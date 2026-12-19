'use client';

import { useEffect } from 'react';
import { useRouter } from 'next/navigation';
import { desktop } from '@/lib/runtime';

/**
 * 主进程点击系统通知后发来 desktop:navigate，这里转成前端路由跳转。
 */
export function DesktopBridge() {
  const router = useRouter();

  useEffect(() => {
    const bridge = desktop();
    if (!bridge?.onNavigate) return;
    return bridge.onNavigate((href) => router.push(href));
  }, [router]);

  return null;
}
