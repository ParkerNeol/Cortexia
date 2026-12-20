'use client';

import { KeyRound, RefreshCw, Save, PlugZap, AlertTriangle, CheckCircle2, MapPin, MessageCircle, Cpu, CircuitBoard, GraduationCap, Boxes, Eye, EyeOff } from 'lucide-react';
import { useCallback, useEffect, useState } from 'react';
import type { ApiSettingsData } from '@/lib/cortexia';
import { Breadcrumbs } from '@/components/Breadcrumbs';

const TOOL_MODES = ['off', 'readonly', 'ask', 'auto', 'trust'];

const inputClass =
  'w-full rounded-lg border border-border bg-background px-3.5 py-2.5 text-sm text-foreground placeholder:text-muted-foreground/60 focus:border-primary focus:outline-none';

function maskKey(key: string): string {
  if (!key) return '未设置';
  if (key.length <= 8) return '••••';
  return `${key.slice(0, 4)}••••${key.slice(-2)}`;
}

function SecretInput({
  value,
  onChange,
  placeholder,
  mono,
}: {
  value: string;
  onChange: (value: string) => void;
  placeholder?: string;
  mono?: boolean;
}) {
  const [show, setShow] = useState(false);
  return (
    <div className="flex items-center gap-2">
      <input
        type={show ? 'text' : 'password'}
        value={value}
        onChange={(e) => onChange(e.target.value)}
        placeholder={placeholder}
        className={`${inputClass}${mono ? ' font-mono' : ''}`}
      />
      <button
        type="button"
        onClick={() => setShow((v) => !v)}
        className="shrink-0 rounded-lg bg-muted p-2.5 text-muted-foreground hover:text-primary"
        title={show ? '隐藏密钥' : '显示密钥'}
      >
        {show ? <EyeOff className="h-4 w-4" /> : <Eye className="h-4 w-4" />}
      </button>
    </div>
  );
}

function StatusBadge({ ok, okText, badText }: { ok: boolean; okText: string; badText: string }) {
  return (
    <span
      className={`rounded-full px-2 py-0.5 text-[11px] ${
        ok ? 'bg-[#00ff88]/15 text-[#00ff88]' : 'bg-[#ff4757]/15 text-[#ff4757]'
      }`}
    >
      {ok ? okText : badText}
    </span>
  );
}

function Card({
  icon: Icon,
  title,
  subtitle,
  children,
}: {
  icon: typeof KeyRound;
  title: string;
  subtitle: string;
  children: React.ReactNode;
}) {
  return (
    <div className="neural-card p-6">
      <div className="mb-4 flex items-center gap-3">
        <div className="flex h-9 w-9 items-center justify-center rounded-lg bg-primary/10">
          <Icon className="h-4 w-4 text-primary" />
        </div>
        <div>
          <h2 className="text-base font-semibold text-foreground">{title}</h2>
          <p className="text-xs text-muted-foreground">{subtitle}</p>
        </div>
      </div>
      {children}
    </div>
  );
}

export default function ApiSettingsPage() {
  const [data, setData] = useState<ApiSettingsData | null>(null);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const [testResult, setTestResult] = useState<Record<string, { ok: boolean; message: string }>>({});
  const [testing, setTesting] = useState<string | null>(null);

  const [amapKey, setAmapKey] = useState('');
  const [wecomBotId, setWecomBotId] = useState('');
  const [wecomSecret, setWecomSecret] = useState('');
  const [wecomApiBase, setWecomApiBase] = useState('');
  const [wecomUsers, setWecomUsers] = useState('');
  const [wecomToolMode, setWecomToolMode] = useState('ask');
  const [hubPort, setHubPort] = useState(5000);
  const [hubDir, setHubDir] = useState('');
  const [hubAutoStart, setHubAutoStart] = useState(true);
  const [lcscAppId, setLcscAppId] = useState('');
  const [lcscAccessKey, setLcscAccessKey] = useState('');
  const [lcscSecretKey, setLcscSecretKey] = useState('');
  const [hwHost, setHwHost] = useState('');
  const [hwPort, setHwPort] = useState(1883);
  const [hwUser, setHwUser] = useState('');
  const [hwPassword, setHwPassword] = useState('');
  const [edaExe, setEdaExe] = useState('');
  const [deepxivToken, setDeepxivToken] = useState('');
  const [searchProvider, setSearchProvider] = useState('');

  function applyData(d: ApiSettingsData) {
    setData(d);
    setAmapKey(d.amap.webservice_key);
    setWecomBotId(d.wecom.bot_id);
    setWecomSecret('');
    setWecomApiBase(d.wecom.api_base);
    setWecomUsers(d.wecom.allowed_users.join(', '));
    setWecomToolMode(d.wecom.tool_mode);
    setHubPort(d.componentHub.port);
    setHubDir(d.componentHub.project_dir);
    setHubAutoStart(d.componentHub.auto_start);
    setLcscAppId(d.componentHub.lcsc_app_id);
    setLcscAccessKey(d.componentHub.lcsc_access_key);
    setLcscSecretKey('');
    setHwHost(d.hardware.host);
    setHwPort(d.hardware.port);
    setHwUser(d.hardware.username);
    setHwPassword('');
    setEdaExe(d.eda.exe);
    setDeepxivToken(d.academic.deepxiv_token);
    setSearchProvider(d.academic.search_provider);
  }

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const res = await fetch('/api/settings/apis', { cache: 'no-store' });
      const d = (await res.json()) as ApiSettingsData & { error?: string };
      if (!res.ok) throw new Error(d.error || '读取 API 配置失败');
      applyData(d);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  async function save() {
    setSaving(true);
    setError(null);
    setMessage(null);
    try {
      const res = await fetch('/api/settings/apis', {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          amap: { webservice_key: amapKey },
          wecom: {
            bot_id: wecomBotId,
            secret: wecomSecret,
            api_base: wecomApiBase,
            allowed_users: wecomUsers,
            tool_mode: wecomToolMode,
          },
          componentHub: {
            port: hubPort,
            project_dir: hubDir,
            auto_start: hubAutoStart,
            lcsc: { appId: lcscAppId, accessKey: lcscAccessKey, secretKey: lcscSecretKey },
          },
          hardware: { host: hwHost, port: hwPort, username: hwUser, password: hwPassword },
          eda: { exe: edaExe },
          academic: { deepxiv_token: deepxivToken, search_provider: searchProvider },
        }),
      });
      const d = (await res.json()) as ApiSettingsData & { error?: string };
      if (!res.ok) throw new Error(d.error || '保存失败');
      applyData(d);
      setMessage('配置已保存');
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setSaving(false);
    }
  }

  async function test(target: string, payload: Record<string, unknown>) {
    setTesting(target);
    setTestResult((prev) => ({ ...prev, [target]: { ok: false, message: '测试中…' } }));
    try {
      const res = await fetch('/api/settings/apis/test', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ target, payload }),
      });
      const d = (await res.json()) as { ok: boolean; message: string };
      setTestResult((prev) => ({ ...prev, [target]: d }));
    } catch (err) {
      setTestResult((prev) => ({
        ...prev,
        [target]: { ok: false, message: err instanceof Error ? err.message : String(err) },
      }));
    } finally {
      setTesting(null);
    }
  }

  const labelClass = 'mb-1.5 block text-sm font-medium text-foreground';
  const rowClass = 'mb-3';

  function TestResult({ target }: { target: string }) {
    const r = testResult[target];
    if (!r) return null;
    return (
      <p className={`mt-2 text-xs ${r.ok ? 'text-[#00ff88]' : 'text-[#ff4757]'}`}>{r.message}</p>
    );
  }

  return (
    <div className="p-8">
      <Breadcrumbs items={[{ label: '设置', href: '/settings' }, { label: 'API 与插件配置' }]} />

      <div className="mb-6 flex flex-wrap items-center justify-between gap-4">
        <div className="flex items-center gap-4">
          <KeyRound className="h-8 w-8 text-primary" />
          <div>
            <h1 className="text-2xl font-bold text-foreground">API 与插件配置</h1>
            <p className="text-sm text-muted-foreground">插件和外部服务需要的密钥、地址与设备配置</p>
          </div>
        </div>
        <div className="flex items-center gap-2">
          <button
            onClick={() => void load()}
            disabled={loading}
            className="flex items-center gap-2 rounded-lg bg-muted px-4 py-2 text-muted-foreground transition-all hover:bg-primary hover:text-primary-foreground disabled:opacity-50"
          >
            <RefreshCw className={`h-4 w-4 ${loading ? 'animate-spin' : ''}`} />
            <span className="font-medium">重新读取</span>
          </button>
          <button
            onClick={() => void save()}
            disabled={saving || loading}
            className="flex items-center gap-2 rounded-lg bg-primary px-4 py-2 text-primary-foreground transition-all hover:opacity-90 disabled:opacity-50"
          >
            <Save className="h-4 w-4" />
            <span className="font-medium">{saving ? '保存中…' : '保存全部'}</span>
          </button>
        </div>
      </div>

      {message && (
        <div className="mb-4 flex items-start gap-2 rounded-xl border border-[#00ff88] bg-[#00ff88]/10 p-4">
          <CheckCircle2 className="mt-0.5 h-4 w-4 text-[#00ff88]" />
          <p className="text-sm text-[#00ff88]">{message}</p>
        </div>
      )}
      {error && (
        <div className="mb-4 flex items-start gap-2 rounded-xl border border-[#ff4757] bg-[#ff4757]/10 p-4">
          <AlertTriangle className="mt-0.5 h-4 w-4 text-[#ff4757]" />
          <p className="text-sm text-[#ff4757]">{error}</p>
        </div>
      )}

      {!data ? (
        <div className="neural-card p-10 text-center text-muted-foreground">
          {loading ? '正在读取配置…' : '没有可显示的配置'}
        </div>
      ) : (
        <div className="max-w-4xl space-y-4">
          <Card icon={MapPin} title="高德地图" subtitle="天气（高德供应商）、行程地图、美食/活动检索">
            <div className="mb-3 flex items-center gap-2">
              <StatusBadge ok={data.amap.configured} okText="已配置" badText="未配置" />
            </div>
            <div className={rowClass}>
              <label className={labelClass}>Web 服务 Key（amap.webservice_key）</label>
              <SecretInput
                value={amapKey}
                onChange={setAmapKey}
                placeholder="高德开放平台 Web 服务 Key"
                mono
              />
              <p className="mt-1.5 text-xs text-muted-foreground">当前：{maskKey(amapKey)}</p>
            </div>
            <button
              onClick={() => void test('amap', { webservice_key: amapKey })}
              disabled={testing === 'amap'}
              className="flex items-center gap-1.5 rounded-lg border border-border px-3 py-1.5 text-xs text-foreground hover:border-primary hover:text-primary disabled:opacity-50"
            >
              <PlugZap className="h-3.5 w-3.5" />
              测试连接
            </button>
            <TestResult target="amap" />
          </Card>

          <Card icon={MessageCircle} title="企业微信机器人" subtitle="手机远程对话网关（cortexia_wecom.py）">
            <div className="mb-3 flex items-center gap-2">
              <StatusBadge ok={data.wecom.configured} okText="已配置" badText="未配置" />
              {data.wecom.has_secret && (
                <span className="rounded-full bg-muted px-2 py-0.5 text-[11px] text-muted-foreground">
                  Secret 已保存
                </span>
              )}
            </div>
            <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
              <div>
                <label className={labelClass}>Bot ID</label>
                <input className={inputClass} value={wecomBotId} onChange={(e) => setWecomBotId(e.target.value)} />
              </div>
              <div>
                <label className={labelClass}>Secret（留空不修改）</label>
                <SecretInput
                  value={wecomSecret}
                  onChange={setWecomSecret}
                  placeholder={data.wecom.has_secret ? '已保存，留空保持不变' : '机器人 Secret'}
                  mono
                />
                {data.wecom.has_secret && (
                  <p className="mt-1.5 text-xs text-muted-foreground">当前：已保存（留空保持不变）</p>
                )}
              </div>
              <div>
                <label className={labelClass}>本地 API 地址</label>
                <input className={inputClass} value={wecomApiBase} onChange={(e) => setWecomApiBase(e.target.value)} />
              </div>
              <div>
                <label className={labelClass}>工具模式</label>
                <select className={inputClass} value={wecomToolMode} onChange={(e) => setWecomToolMode(e.target.value)}>
                  {TOOL_MODES.map((mode) => (
                    <option key={mode} value={mode}>
                      {mode}
                    </option>
                  ))}
                </select>
              </div>
              <div className="sm:col-span-2">
                <label className={labelClass}>允许的用户（逗号分隔）</label>
                <input className={inputClass} value={wecomUsers} onChange={(e) => setWecomUsers(e.target.value)} />
              </div>
            </div>
          </Card>

          <Card icon={Boxes} title="元器件库 / 立创商城" subtitle="component-hub 本地服务与 LCSC OpenAPI 凭据">
            <div className="mb-3 flex flex-wrap items-center gap-2">
              <StatusBadge ok={data.componentHub.service_running} okText="服务在线" badText="服务未运行" />
              <StatusBadge ok={data.componentHub.lcsc_configured} okText="LCSC 已配置" badText="LCSC 未配置" />
            </div>
            <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
              <div>
                <label className={labelClass}>服务端口</label>
                <input
                  className={inputClass}
                  type="number"
                  value={hubPort}
                  onChange={(e) => setHubPort(Number(e.target.value) || 5000)}
                />
              </div>
              <div>
                <label className={labelClass}>项目目录</label>
                <input className={inputClass} value={hubDir} onChange={(e) => setHubDir(e.target.value)} />
              </div>
              <div className="sm:col-span-2">
                <label className={labelClass}>App ID</label>
                <SecretInput
                  value={lcscAppId}
                  onChange={setLcscAppId}
                  placeholder="LCSC App ID"
                  mono
                />
              </div>
              <div>
                <label className={labelClass}>Access Key</label>
                <SecretInput
                  value={lcscAccessKey}
                  onChange={setLcscAccessKey}
                  placeholder="LCSC Access Key"
                  mono
                />
              </div>
              <div>
                <label className={labelClass}>Secret Key（留空不修改）</label>
                <SecretInput
                  value={lcscSecretKey}
                  onChange={setLcscSecretKey}
                  placeholder={data.componentHub.lcsc_has_secret ? '已保存，留空保持不变' : 'Secret Key'}
                  mono
                />
              </div>
              <label className="flex items-center gap-2 text-sm text-foreground">
                <input
                  type="checkbox"
                  checked={hubAutoStart}
                  onChange={(e) => setHubAutoStart(e.target.checked)}
                />
                服务未运行时自动拉起
              </label>
            </div>
            <button
              onClick={() => void test('componentHub', { port: hubPort })}
              disabled={testing === 'componentHub'}
              className="mt-3 flex items-center gap-1.5 rounded-lg border border-border px-3 py-1.5 text-xs text-foreground hover:border-primary hover:text-primary disabled:opacity-50"
            >
              <PlugZap className="h-3.5 w-3.5" />
              测试连接
            </button>
            <TestResult target="componentHub" />
          </Card>

          <Card icon={Cpu} title="硬件设备 MQTT" subtitle="hardware 插件的 broker 连接（设备清单在 hardware.json）">
            <div className="mb-3 flex items-center gap-2">
              <StatusBadge ok={data.hardware.configured} okText="已配置" badText="未配置" />
              <span className="text-xs text-muted-foreground">已登记设备 {data.hardware.devices.length} 个</span>
            </div>
            <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
              <div>
                <label className={labelClass}>Broker 地址</label>
                <input className={inputClass} value={hwHost} onChange={(e) => setHwHost(e.target.value)} />
              </div>
              <div>
                <label className={labelClass}>端口</label>
                <input
                  className={inputClass}
                  type="number"
                  value={hwPort}
                  onChange={(e) => setHwPort(Number(e.target.value) || 1883)}
                />
              </div>
              <div>
                <label className={labelClass}>用户名</label>
                <input className={inputClass} value={hwUser} onChange={(e) => setHwUser(e.target.value)} />
              </div>
              <div>
                <label className={labelClass}>密码（留空不修改）</label>
                <SecretInput
                  value={hwPassword}
                  onChange={setHwPassword}
                  placeholder={data.hardware.has_password ? '已保存，留空保持不变' : '密码'}
                />
              </div>
            </div>
            <button
              onClick={() => void test('hardware', { host: hwHost, port: hwPort })}
              disabled={testing === 'hardware'}
              className="mt-3 flex items-center gap-1.5 rounded-lg border border-border px-3 py-1.5 text-xs text-foreground hover:border-primary hover:text-primary disabled:opacity-50"
            >
              <PlugZap className="h-3.5 w-3.5" />
              测试连接
            </button>
            <TestResult target="hardware" />
          </Card>

          <Card icon={CircuitBoard} title="嘉立创 EDA" subtitle="eda 插件驱动的 lceda-pro 可执行文件路径">
            <div className="mb-3 flex items-center gap-2">
              <StatusBadge ok={data.eda.exists} okText="文件存在" badText="文件不存在" />
            </div>
            <div className={rowClass}>
              <label className={labelClass}>lceda-pro.exe 路径</label>
              <input className={inputClass} value={edaExe} onChange={(e) => setEdaExe(e.target.value)} />
            </div>
            <button
              onClick={() => void test('eda', { exe: edaExe })}
              disabled={testing === 'eda'}
              className="flex items-center gap-1.5 rounded-lg border border-border px-3 py-1.5 text-xs text-foreground hover:border-primary hover:text-primary disabled:opacity-50"
            >
              <PlugZap className="h-3.5 w-3.5" />
              检查路径
            </button>
            <TestResult target="eda" />
          </Card>

          <Card icon={GraduationCap} title="学术搜索与网络搜索" subtitle="DeepXiv Token 与 web_search 提供商">
            <div className="mb-3 flex items-center gap-2">
              <StatusBadge ok={data.academic.has_token} okText="Token 已配置" badText="Token 未配置" />
            </div>
            <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
              <div>
                <label className={labelClass}>DeepXiv Token</label>
                <SecretInput
                  value={deepxivToken}
                  onChange={setDeepxivToken}
                  placeholder="DEEPXIV_TOKEN"
                  mono
                />
                <p className="mt-1.5 text-xs text-muted-foreground">当前：{maskKey(deepxivToken)}</p>
              </div>
              <div>
                <label className={labelClass}>搜索提供商</label>
                <input
                  className={inputClass}
                  value={searchProvider}
                  onChange={(e) => setSearchProvider(e.target.value)}
                  placeholder="duckduckgo 或 custom:URL"
                />
              </div>
            </div>
          </Card>
        </div>
      )}
    </div>
  );
}
