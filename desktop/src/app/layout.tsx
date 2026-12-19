import type { Metadata } from 'next';
import { Inspector } from 'react-dev-inspector';
import './globals.css';
import { Sidebar } from '@/components/Sidebar';
import { SidebarProvider } from '@/lib/sidebar-context';
import { MainContent } from '@/components/MainContent';
import { WindowControls } from '@/components/WindowControls';
import { DesktopBridge } from '@/components/DesktopBridge';

export const metadata: Metadata = {
  title: {
    default: 'Cortexia | 个人第二大脑',
    template: '%s | Cortexia',
  },
  icons: {
    icon: '/logo.png',
    apple: '/logo.png',
  },
  description:
    'Cortexia 是一个个人认知伙伴，融合链式记忆、对抗决策、脑手闭环、三层会话提取的个人AI框架。',
  keywords: [
    'Cortexia',
    'AI框架',
    '第二大脑',
    '链式记忆',
    '知识管理',
    '项目脚手架',
    '三层提取',
    '链图',
    '认知伙伴',
  ],
  authors: [{ name: 'Cortexia' }],
  generator: 'Coze Code',
  openGraph: {
    title: 'Cortexia | 个人第二大脑',
    description:
      '一个融合链式记忆、对抗决策、脑手闭环、三层会话提取的个人认知伙伴。',
    locale: 'zh_CN',
    type: 'website',
  },
  robots: {
    index: true,
    follow: true,
  },
};

export default function RootLayout({
  children,
}: Readonly<{
  children: React.ReactNode;
}>) {
  const isDev = process.env.COZE_PROJECT_ENV === 'DEV';

  return (
    <html lang="zh-CN">
      <body className={`antialiased neural-bg`}>
        {isDev && <Inspector />}
        <div className="flex min-h-screen">
          <SidebarProvider>
            <Sidebar />
            <MainContent>{children}</MainContent>
            <WindowControls />
            <DesktopBridge />
          </SidebarProvider>
        </div>
      </body>
    </html>
  );
}
