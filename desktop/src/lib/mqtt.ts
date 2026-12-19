/**
 * MQTT 服务端数据层。只在 API route（Node 运行时）里用，
 * 客户端组件请 import './mqtt-types'。
 */

import { CORTEXIA_API_URL, ensureBackend } from './python-backend';
import type { MqttMessage, MqttStatus } from './mqtt-types';

export type { MqttConfig, MqttMessage, MqttStatus } from './mqtt-types';

export interface MqttConnectInput {
  host?: string;
  port?: number;
  username?: string;
  password?: string;
  client_id?: string;
  keepalive?: number;
  tls?: boolean;
}

async function call<T>(path: string, init?: RequestInit): Promise<T> {
  await ensureBackend();
  const res = await fetch(`${CORTEXIA_API_URL}${path}`, {
    ...init,
    cache: 'no-store',
    signal: AbortSignal.timeout(20_000),
  });
  const text = await res.text();
  let json: T & { detail?: unknown };
  try {
    json = JSON.parse(text) as T & { detail?: unknown };
  } catch {
    throw new Error(`MQTT 后端返回 ${res.status}：${text.slice(0, 200) || '(空响应)'}`);
  }
  if (!res.ok) {
    throw new Error(
      typeof json.detail === 'string' ? json.detail : `MQTT 后端返回 ${res.status}`
    );
  }
  return json;
}

function post<T>(path: string, body: unknown): Promise<T> {
  return call<T>(path, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
}

export function getMqttStatus(): Promise<MqttStatus> {
  return call<MqttStatus>('/mqtt/status');
}

export function connectMqtt(input: MqttConnectInput) {
  return post<{ ok: boolean; error?: string; client_id?: string }>('/mqtt/connect', input);
}

export function saveMqttConfig(input: MqttConnectInput): Promise<MqttStatus> {
  return post<MqttStatus>('/mqtt/config', input);
}

export function disconnectMqtt() {
  return post<{ ok: boolean }>('/mqtt/disconnect', {});
}

export function subscribeMqtt(topic: string, qos = 0) {
  return post<{ ok: boolean; error?: string }>('/mqtt/subscribe', { topic, qos });
}

export function unsubscribeMqtt(topic: string) {
  return post<{ ok: boolean; error?: string }>('/mqtt/unsubscribe', { topic, qos: 0 });
}

export function publishMqtt(topic: string, payload: string, qos = 0, retain = false) {
  return post<{ ok: boolean; error?: string; mid?: number }>('/mqtt/publish', {
    topic,
    payload,
    qos,
    retain,
  });
}

export function getMqttMessages(since = 0, limit = 200): Promise<{ messages: MqttMessage[] }> {
  return call<{ messages: MqttMessage[] }>(
    `/mqtt/messages?since=${since}&limit=${limit}`
  );
}
