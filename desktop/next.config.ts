import type { NextConfig } from 'next';

const nextConfig: NextConfig = {
  // 桌面壳用独立的构建目录，避免和浏览器版 dev server 抢 .next 锁
  distDir: process.env.CORTEXIA_NEXT_DIST_DIR || '.next',
  // 关压缩：SSE（/api/chat/stream）被 gzip 包住时 zlib 会攒到流结束才吐，
  // 工具进度和最终回答就变成"长时间无输出，最后一次性出现"。本机应用压缩没收益。
  compress: false,
  // outputFileTracingRoot: path.resolve(__dirname, '../../'),  // Uncomment and add 'import path from "path"' if needed
  /* config options here */
  allowedDevOrigins: ['*.dev.coze.site'],
  images: {
    remotePatterns: [
      {
        protocol: 'https',
        hostname: '*',
        pathname: '/**',
      },
    ],
  },
};

export default nextConfig;
