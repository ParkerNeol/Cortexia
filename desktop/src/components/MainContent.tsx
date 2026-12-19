'use client';

import { cn } from '@/lib/utils';
import { useSidebar } from '@/lib/sidebar-context';

export function MainContent({ children }: { children: React.ReactNode }) {
  const { collapsed } = useSidebar();
  return (
    <main
      className={cn(
        'flex-1 transition-[margin] duration-200',
        collapsed ? 'ml-14' : 'ml-56'
      )}
    >
      {children}
    </main>
  );
}
