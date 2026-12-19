import Image from 'next/image';

/**
 * Cortexia 标志：青色原子图标，与窗口/任务栏图标同源（public/logo.png）。
 * 用 next/image 走静态优化，尺寸由 className 控制。
 */
export function AtomLogo({ className }: { className?: string }) {
  return (
    <Image
      src="/logo.png"
      alt="Cortexia"
      width={256}
      height={256}
      priority
      className={className}
    />
  );
}
