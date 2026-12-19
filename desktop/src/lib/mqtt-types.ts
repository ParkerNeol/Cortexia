/**
 * MQTT 客户端类型与纯函数。这个文件不能引入任何 node: 模块，
 * 因为客户端组件（mqtt/page.tsx）会直接 import 它。
 */

export interface MqttConfig {
  host: string;
  port: number;
  username: string;
  client_id: string;
  keepalive: number;
  tls: boolean;
}

export interface MqttStatus {
  connected: boolean;
  error: string;
  config: MqttConfig;
  has_password: boolean;
  subscriptions: Record<string, number>;
  message_count: number;
  paho_available: boolean;
}

export interface MqttMessage {
  seq: number;
  topic: string;
  payload: string;
  qos: number;
  retain: boolean;
  ts: number;
  direction: 'in' | 'out';
}

/** Python 后端地址。浏览器直连 SSE 用，和 python-backend.ts 里的常量保持一致。 */
export const CORTEXIA_API_URL =
  process.env.NEXT_PUBLIC_CORTEXIA_API_URL ?? 'http://127.0.0.1:8765';

/** SSE 地址给浏览器直连用。浏览器不能走 BFF 转发 SSE（会缓冲）。 */
export function mqttStreamUrl(since = 0): string {
  return `${CORTEXIA_API_URL}/mqtt/stream?since=${since}`;
}
