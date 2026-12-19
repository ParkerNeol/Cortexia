'use client';

import {
  Radio,
  Plug,
  PlugZap,
  Send,
  Plus,
  Trash2,
  RefreshCw,
  AlertTriangle,
  CheckCircle2,
  ArrowDownLeft,
  ArrowUpRight,
  Circle,
} from 'lucide-react';
import { useCallback, useEffect, useRef, useState } from 'react';
import { mqttStreamUrl, type MqttMessage, type MqttStatus } from '@/lib/mqtt-types';

const MAX_MESSAGES = 500;

/** 所有操作走 BFF 的 /api/mqtt，浏览器不直接碰 Python 端口。 */
async function mqttApi<T>(body: Record<string, unknown>): Promise<T> {
  const res = await fetch('/api/mqtt', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  const json = (await res.json()) as T & { error?: string };
  if (!res.ok || json.error) throw new Error(json.error || `请求失败 (${res.status})`);
  return json;
}

async function mqttStatus(): Promise<MqttStatus> {
  const res = await fetch('/api/mqtt', { cache: 'no-store' });
  const json = (await res.json()) as MqttStatus & { error?: string };
  if (!res.ok || json.error) throw new Error(json.error || `请求失败 (${res.status})`);
  return json;
}

async function mqttHistory(): Promise<{ messages: MqttMessage[] }> {
  const res = await fetch(`/api/mqtt?action=messages&since=0&limit=${MAX_MESSAGES}`, {
    cache: 'no-store',
  });
  const json = (await res.json()) as { messages?: MqttMessage[]; error?: string };
  if (!res.ok || json.error) throw new Error(json.error || `请求失败 (${res.status})`);
  return { messages: json.messages ?? [] };
}

function fmtTime(ts: number): string {
  const d = new Date(ts * 1000);
  return d.toLocaleTimeString('zh-CN', { hour12: false }) +
    '.' + String(d.getMilliseconds()).padStart(3, '0');
}

export default function MqttPage() {
  const [status, setStatus] = useState<MqttStatus | null>(null);
  const [messages, setMessages] = useState<MqttMessage[]>([]);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<{ kind: 'ok' | 'err'; text: string } | null>(null);
  const [configReady, setConfigReady] = useState(false);
  const [saveState, setSaveState] = useState<'idle' | 'saving' | 'saved' | 'error'>('idle');
  const hydratedRef = useRef(false);

  // 连接表单
  const [host, setHost] = useState('localhost');
  const [port, setPort] = useState('1883');
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [clientId, setClientId] = useState('');
  const [tls, setTls] = useState(false);

  // 订阅 / 发布
  const [subTopic, setSubTopic] = useState('');
  const [subQos, setSubQos] = useState('0');
  const [pubTopic, setPubTopic] = useState('');
  const [pubPayload, setPubPayload] = useState('');
  const [pubQos, setPubQos] = useState('0');
  const [pubRetain, setPubRetain] = useState(false);

  const [filter, setFilter] = useState('');
  const [autoScroll, setAutoScroll] = useState(true);
  const streamRef = useRef<EventSource | null>(null);
  const listRef = useRef<HTMLDivElement | null>(null);
  const lastSeqRef = useRef(0);

  const flash = useCallback((kind: 'ok' | 'err', text: string) => {
    setNotice({ kind, text });
    window.setTimeout(() => setNotice(null), 4000);
  }, []);

  const refreshStatus = useCallback(async () => {
    try {
      const s = await mqttStatus();
      setStatus(s);
      if (!hydratedRef.current) {
        hydratedRef.current = true;
        setHost(s.config.host || 'localhost');
        setPort(String(s.config.port || 1883));
        setUsername(s.config.username || '');
        setClientId(s.config.client_id || '');
        setTls(Boolean(s.config.tls));
        setConfigReady(true);
      }
    } catch (error) {
      flash('err', error instanceof Error ? error.message : String(error));
    }
  }, [flash]);

  const appendMessages = useCallback((incoming: MqttMessage[]) => {
    if (!incoming.length) return;
    setMessages((prev) => {
      const seen = new Set(prev.map((m) => m.seq));
      const merged = [...prev];
      for (const m of incoming) {
        if (!seen.has(m.seq)) merged.push(m);
      }
      merged.sort((a, b) => a.seq - b.seq);
      return merged.slice(-MAX_MESSAGES);
    });
    const maxSeq = Math.max(...incoming.map((m) => m.seq));
    if (maxSeq > lastSeqRef.current) lastSeqRef.current = maxSeq;
  }, []);

  useEffect(() => {
    void refreshStatus();
  }, [refreshStatus]);

  // 连接参数改完 700ms 自动落盘，不建立连接
  useEffect(() => {
    if (!configReady) return;
    setSaveState('saving');
    const timer = window.setTimeout(() => {
      const body: Record<string, unknown> = {
        action: 'save_config',
        host: host.trim() || 'localhost',
        port: Number(port) || 1883,
        username: username.trim(),
        client_id: clientId.trim(),
        tls,
      };
      if (password) body.password = password;
      void mqttApi(body)
        .then(() => {
          setSaveState('saved');
          void refreshStatus();
        })
        .catch((error) => {
          setSaveState('error');
          flash('err', error instanceof Error ? error.message : String(error));
        });
    }, 700);
    return () => window.clearTimeout(timer);
  }, [configReady, host, port, username, password, clientId, tls, flash, refreshStatus]);

  // SSE 实时消息流
  useEffect(() => {
    if (!status?.connected) {
      streamRef.current?.close();
      streamRef.current = null;
      return;
    }
    const es = new EventSource(mqttStreamUrl(0));
    streamRef.current = es;
    es.onmessage = (event) => {
      try {
        appendMessages([JSON.parse(event.data) as MqttMessage]);
      } catch {
        /* 心跳行或坏数据，忽略 */
      }
    };
    es.onerror = () => {
      // EventSource 自带重连，这里只记录，不主动关闭
    };
    return () => {
      es.close();
      streamRef.current = null;
    };
  }, [status?.connected, appendMessages]);

  // 连接状态轮询：SSE 只管消息，连接状态还是要靠轮询
  useEffect(() => {
    const timer = window.setInterval(() => void refreshStatus(), 5000);
    return () => window.clearInterval(timer);
  }, [refreshStatus]);

  useEffect(() => {
    if (autoScroll && listRef.current) {
      listRef.current.scrollTop = listRef.current.scrollHeight;
    }
  }, [messages, autoScroll]);

  const handleConnect = async () => {
    setBusy(true);
    try {
      const res = await mqttApi<{ ok: boolean; error?: string; client_id?: string }>({
        action: 'connect',
        host: host.trim() || 'localhost',
        port: Number(port) || 1883,
        username: username.trim() || undefined,
        password: password || undefined,
        client_id: clientId.trim() || undefined,
        tls,
      });
      if (!res.ok) throw new Error(res.error || '连接失败');
      flash('ok', `已连接 ${host}:${port}`);
      setPassword('');
      await refreshStatus();
    } catch (error) {
      flash('err', error instanceof Error ? error.message : String(error));
    } finally {
      setBusy(false);
    }
  };

  const handleDisconnect = async () => {
    setBusy(true);
    try {
      await mqttApi({ action: 'disconnect' });
      flash('ok', '已断开');
      await refreshStatus();
    } catch (error) {
      flash('err', error instanceof Error ? error.message : String(error));
    } finally {
      setBusy(false);
    }
  };

  const handleSubscribe = async (topic: string, qos: number) => {
    if (!topic.trim()) return;
    try {
      const res = await mqttApi<{ ok: boolean; error?: string }>({
        action: 'subscribe',
        topic: topic.trim(),
        qos,
      });
      if (!res.ok) throw new Error(res.error || '订阅失败');
      flash('ok', `已订阅 ${topic}`);
      setSubTopic('');
      await refreshStatus();
    } catch (error) {
      flash('err', error instanceof Error ? error.message : String(error));
    }
  };

  const handleUnsubscribe = async (topic: string) => {
    try {
      const res = await mqttApi<{ ok: boolean; error?: string }>({
        action: 'unsubscribe',
        topic,
      });
      if (!res.ok) throw new Error(res.error || '取消订阅失败');
      await refreshStatus();
    } catch (error) {
      flash('err', error instanceof Error ? error.message : String(error));
    }
  };

  const handlePublish = async () => {
    if (!pubTopic.trim()) {
      flash('err', '发布主题不能为空');
      return;
    }
    try {
      const res = await mqttApi<{ ok: boolean; error?: string; mid?: number }>({
        action: 'publish',
        topic: pubTopic.trim(),
        payload: pubPayload,
        qos: Number(pubQos) || 0,
        retain: pubRetain,
      });
      if (!res.ok) throw new Error(res.error || '发布失败');
      flash('ok', `已发布到 ${pubTopic}`);
    } catch (error) {
      flash('err', error instanceof Error ? error.message : String(error));
    }
  };

  const handleLoadHistory = async () => {
    try {
      const res = await mqttHistory();
      appendMessages(res.messages);
      flash('ok', `已加载 ${res.messages.length} 条历史`);
    } catch (error) {
      flash('err', error instanceof Error ? error.message : String(error));
    }
  };

  const connected = Boolean(status?.connected);
  const subscriptions = Object.entries(status?.subscriptions ?? {});
  const visible = filter.trim()
    ? messages.filter((m) => m.topic.includes(filter.trim()) || m.payload.includes(filter.trim()))
    : messages;

  return (
    <div className="p-8 space-y-6">
      <div className="flex items-center justify-between">
        <div className="flex items-center gap-4">
          <Radio className="w-8 h-8 text-primary" />
          <div>
            <h1 className="text-2xl font-bold text-foreground">MQTT 调试</h1>
            <p className="text-sm text-muted-foreground">
              连接 broker，收发消息，让 Cortexia 直接控制物理设备
            </p>
          </div>
        </div>
        <div className="flex items-center gap-2">
          <span
            className={`flex items-center gap-1.5 rounded-full px-3 py-1 text-xs font-medium ${
              connected
                ? 'bg-[#00ff88]/10 text-[#00ff88]'
                : 'bg-muted text-muted-foreground'
            }`}
          >
            <Circle className={`w-2 h-2 ${connected ? 'fill-current' : ''}`} />
            {connected ? '已连接' : '未连接'}
          </span>
          <button
            onClick={() => void refreshStatus()}
            className="rounded-lg border border-border p-2 text-muted-foreground hover:text-primary"
            title="刷新状态"
          >
            <RefreshCw className="w-4 h-4" />
          </button>
        </div>
      </div>

      {notice && (
        <div
          className={`flex items-center gap-2 rounded-lg border px-4 py-2 text-sm ${
            notice.kind === 'ok'
              ? 'border-[#00ff88]/40 bg-[#00ff88]/10 text-[#00ff88]'
              : 'border-[#ff4757]/40 bg-[#ff4757]/10 text-[#ff4757]'
          }`}
        >
          {notice.kind === 'ok' ? (
            <CheckCircle2 className="w-4 h-4" />
          ) : (
            <AlertTriangle className="w-4 h-4" />
          )}
          {notice.text}
        </div>
      )}

      {status && !status.paho_available && (
        <div className="flex items-center gap-2 rounded-lg border border-[#ffb347]/40 bg-[#ffb347]/10 px-4 py-2 text-sm text-[#ffb347]">
          <AlertTriangle className="w-4 h-4" />
          paho-mqtt 未安装，请运行 pip install paho-mqtt
        </div>
      )}

      {status?.error && (
        <div className="flex items-center gap-2 rounded-lg border border-[#ff4757]/40 bg-[#ff4757]/10 px-4 py-2 text-sm text-[#ff4757]">
          <AlertTriangle className="w-4 h-4" />
          {status.error}
        </div>
      )}

      <div className="grid grid-cols-1 gap-6 lg:grid-cols-[380px_1fr]">
        {/* 左栏：连接 + 订阅 + 发布 */}
        <div className="space-y-4">
          <section className="rounded-xl border border-border bg-card p-4">
            <h2 className="mb-3 flex items-center gap-2 text-sm font-semibold text-foreground">
              <Plug className="w-4 h-4 text-primary" />
              Broker 连接
            </h2>
            <div className="space-y-3">
              <div className="grid grid-cols-[1fr_90px] gap-2">
                <input
                  value={host}
                  onChange={(e) => setHost(e.target.value)}
                  placeholder="主机地址"
                  className="rounded-lg border border-border bg-background px-3 py-2 text-sm"
                />
                <input
                  value={port}
                  onChange={(e) => setPort(e.target.value)}
                  placeholder="端口"
                  className="rounded-lg border border-border bg-background px-3 py-2 text-sm"
                />
              </div>
              <div className="grid grid-cols-2 gap-2">
                <input
                  value={username}
                  onChange={(e) => setUsername(e.target.value)}
                  placeholder="用户名（可选）"
                  className="rounded-lg border border-border bg-background px-3 py-2 text-sm"
                />
                <input
                  value={password}
                  onChange={(e) => setPassword(e.target.value)}
                  type="password"
                  placeholder={status?.has_password ? '密码已保存（留空保留）' : '密码（可选）'}
                  className="rounded-lg border border-border bg-background px-3 py-2 text-sm"
                />
              </div>
              <input
                value={clientId}
                onChange={(e) => setClientId(e.target.value)}
                placeholder="Client ID（留空自动生成）"
                className="w-full rounded-lg border border-border bg-background px-3 py-2 text-sm"
              />
              <div className="flex items-center justify-between gap-2">
                <label className="flex items-center gap-2 text-sm text-muted-foreground">
                  <input
                    type="checkbox"
                    checked={tls}
                    onChange={(e) => setTls(e.target.checked)}
                    className="accent-primary"
                  />
                  启用 TLS
                </label>
                <span
                  className={`flex items-center gap-1 text-[11px] ${
                    saveState === 'error'
                      ? 'text-[#ff4757]'
                      : 'text-muted-foreground'
                  }`}
                >
                  {saveState === 'saving' && (
                    <>
                      <RefreshCw className="h-3 w-3 animate-spin" />
                      保存中…
                    </>
                  )}
                  {saveState === 'saved' && (
                    <>
                      <CheckCircle2 className="h-3 w-3 text-[#00ff88]" />
                      已自动保存
                    </>
                  )}
                  {saveState === 'error' && (
                    <>
                      <AlertTriangle className="h-3 w-3" />
                      保存失败
                    </>
                  )}
                </span>
              </div>
              <button
                onClick={() => void (connected ? handleDisconnect() : handleConnect())}
                disabled={busy}
                className={`flex w-full items-center justify-center gap-2 rounded-lg px-4 py-2 text-sm font-medium transition-all disabled:opacity-50 ${
                  connected
                    ? 'border border-[#ff4757]/40 text-[#ff4757] hover:bg-[#ff4757]/10'
                    : 'bg-primary text-primary-foreground hover:bg-primary/90'
                }`}
              >
                {connected ? <PlugZap className="w-4 h-4" /> : <Plug className="w-4 h-4" />}
                {connected ? '断开连接' : '连接'}
              </button>
            </div>
          </section>

          <section className="rounded-xl border border-border bg-card p-4">
            <h2 className="mb-3 flex items-center gap-2 text-sm font-semibold text-foreground">
              <Plus className="w-4 h-4 text-primary" />
              订阅主题
            </h2>
            <div className="mb-3 flex gap-2">
              <input
                value={subTopic}
                onChange={(e) => setSubTopic(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === 'Enter') void handleSubscribe(subTopic, Number(subQos) || 0);
                }}
                placeholder="home/+/temperature"
                disabled={!connected}
                className="flex-1 rounded-lg border border-border bg-background px-3 py-2 text-sm disabled:opacity-50"
              />
              <select
                value={subQos}
                onChange={(e) => setSubQos(e.target.value)}
                disabled={!connected}
                className="rounded-lg border border-border bg-background px-2 py-2 text-sm disabled:opacity-50"
              >
                <option value="0">QoS 0</option>
                <option value="1">QoS 1</option>
                <option value="2">QoS 2</option>
              </select>
              <button
                onClick={() => void handleSubscribe(subTopic, Number(subQos) || 0)}
                disabled={!connected || !subTopic.trim()}
                className="rounded-lg bg-primary px-3 py-2 text-primary-foreground disabled:opacity-50"
              >
                <Plus className="w-4 h-4" />
              </button>
            </div>
            {subscriptions.length === 0 ? (
              <p className="text-xs text-muted-foreground">还没有订阅</p>
            ) : (
              <ul className="space-y-1">
                {subscriptions.map(([topic, qos]) => (
                  <li
                    key={topic}
                    className="flex items-center justify-between rounded-lg bg-muted/40 px-3 py-1.5 text-sm"
                  >
                    <span className="truncate font-mono text-xs">{topic}</span>
                    <div className="flex items-center gap-2">
                      <span className="text-[10px] text-muted-foreground">Q{qos}</span>
                      <button
                        onClick={() => void handleUnsubscribe(topic)}
                        className="text-muted-foreground hover:text-[#ff4757]"
                        title="取消订阅"
                      >
                        <Trash2 className="w-3.5 h-3.5" />
                      </button>
                    </div>
                  </li>
                ))}
              </ul>
            )}
          </section>

          <section className="rounded-xl border border-border bg-card p-4">
            <h2 className="mb-3 flex items-center gap-2 text-sm font-semibold text-foreground">
              <Send className="w-4 h-4 text-primary" />
              发布消息
            </h2>
            <div className="space-y-2">
              <input
                value={pubTopic}
                onChange={(e) => setPubTopic(e.target.value)}
                placeholder="home/livingroom/light"
                disabled={!connected}
                className="w-full rounded-lg border border-border bg-background px-3 py-2 text-sm disabled:opacity-50"
              />
              <textarea
                value={pubPayload}
                onChange={(e) => setPubPayload(e.target.value)}
                placeholder='{"state":"ON"}'
                rows={4}
                disabled={!connected}
                className="w-full resize-y rounded-lg border border-border bg-background px-3 py-2 font-mono text-sm disabled:opacity-50"
              />
              <div className="flex items-center gap-2">
                <select
                  value={pubQos}
                  onChange={(e) => setPubQos(e.target.value)}
                  disabled={!connected}
                  className="rounded-lg border border-border bg-background px-2 py-2 text-sm disabled:opacity-50"
                >
                  <option value="0">QoS 0</option>
                  <option value="1">QoS 1</option>
                  <option value="2">QoS 2</option>
                </select>
                <label className="flex items-center gap-1.5 text-xs text-muted-foreground">
                  <input
                    type="checkbox"
                    checked={pubRetain}
                    onChange={(e) => setPubRetain(e.target.checked)}
                    disabled={!connected}
                    className="accent-primary"
                  />
                  retain
                </label>
                <button
                  onClick={() => void handlePublish()}
                  disabled={!connected || !pubTopic.trim()}
                  className="ml-auto flex items-center gap-1.5 rounded-lg bg-primary px-4 py-2 text-sm text-primary-foreground disabled:opacity-50"
                >
                  <Send className="w-3.5 h-3.5" />
                  发布
                </button>
              </div>
            </div>
          </section>
        </div>

        {/* 右栏：消息流 */}
        <section className="flex min-h-[600px] flex-col rounded-xl border border-border bg-card">
          <div className="flex items-center gap-2 border-b border-border px-4 py-3">
            <h2 className="text-sm font-semibold text-foreground">消息流</h2>
            <span className="rounded-full bg-muted px-2 py-0.5 text-[10px] text-muted-foreground">
              {visible.length}
            </span>
            <input
              value={filter}
              onChange={(e) => setFilter(e.target.value)}
              placeholder="按主题或内容过滤"
              className="ml-2 w-48 rounded-lg border border-border bg-background px-2 py-1 text-xs"
            />
            <label className="ml-auto flex items-center gap-1.5 text-xs text-muted-foreground">
              <input
                type="checkbox"
                checked={autoScroll}
                onChange={(e) => setAutoScroll(e.target.checked)}
                className="accent-primary"
              />
              自动滚动
            </label>
            <button
              onClick={() => void handleLoadHistory()}
              className="rounded-lg border border-border px-2 py-1 text-xs text-muted-foreground hover:text-primary"
            >
              加载历史
            </button>
            <button
              onClick={() => setMessages([])}
              className="rounded-lg border border-border px-2 py-1 text-xs text-muted-foreground hover:text-[#ff4757]"
            >
              清空
            </button>
          </div>

          <div ref={listRef} className="flex-1 overflow-y-auto p-2 font-mono text-xs">
            {visible.length === 0 ? (
              <p className="p-4 text-center text-muted-foreground">
                {connected ? '等待消息…' : '连接 broker 后开始接收消息'}
              </p>
            ) : (
              <ul className="space-y-1">
                {visible.map((m) => (
                  <li
                    key={m.seq}
                    className={`rounded-lg border px-3 py-2 ${
                      m.direction === 'out'
                        ? 'border-primary/30 bg-primary/5'
                        : 'border-border bg-background'
                    }`}
                  >
                    <div className="flex items-center gap-2 text-[10px] text-muted-foreground">
                      {m.direction === 'out' ? (
                        <ArrowUpRight className="w-3 h-3 text-primary" />
                      ) : (
                        <ArrowDownLeft className="w-3 h-3 text-[#00ff88]" />
                      )}
                      <span>{fmtTime(m.ts)}</span>
                      <span className="rounded bg-muted px-1">Q{m.qos}</span>
                      {m.retain && <span className="rounded bg-muted px-1">retain</span>}
                      <span className="ml-auto text-muted-foreground/60">#{m.seq}</span>
                    </div>
                    <div className="mt-1 break-all text-primary">{m.topic}</div>
                    <div className="mt-0.5 whitespace-pre-wrap break-all text-foreground/80">
                      {m.payload}
                    </div>
                  </li>
                ))}
              </ul>
            )}
          </div>
        </section>
      </div>
    </div>
  );
}
