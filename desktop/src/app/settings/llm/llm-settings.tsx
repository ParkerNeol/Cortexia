'use client';

import {
  Activity,
  AlertTriangle,
  Brain,
  BrainCircuit,
  CheckCircle2,
  Clock,
  Code2,
  Eye,
  EyeOff,
  FlaskConical,
  Globe,
  KeyRound,
  Plus,
  RefreshCw,
  Server,
  Star,
  Trash2,
  Zap,
} from 'lucide-react';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import type { ReactNode } from 'react';
import type {
  LlmModelVariable,
  LlmOperation,
  Provider,
  ProviderApi,
  ProviderApiFormat,
  ProviderTestResult,
  ProvidersData,
} from '@/lib/cortexia';
import type { ModelModality, ProviderModel, ProviderModelApiType } from '@/lib/provider-models';
import {
  MODEL_MODALITIES,
  deriveModality,
  modalityLabel,
  modalitySupports,
  modelsToLegacy,
  normalizeProviderModels,
} from '@/lib/provider-models';
import { ensureModelApis, normalizeApis, resolveApi } from '@/lib/provider-apis';
import { Breadcrumbs } from '@/components/Breadcrumbs';
import { TokenUsageChart } from './usage-chart';
import Link from 'next/link';

const API_FORMATS: { value: ProviderApiFormat; label: string }[] = [
  { value: 'openai_compat', label: 'OpenAI 兼容' },
  { value: 'openai', label: 'OpenAI 官方' },
  { value: 'anthropic', label: 'Anthropic' },
];

const AUTH_HEADERS = ['Authorization', 'x-api-key', 'api-key'];

const RECOMMEND_META: Record<
  LlmOperation['recommend'],
  { label: string; className: string }
> = {
  basic: { label: '基础模型即可', className: 'bg-[#00ff88]/15 text-[#00ff88]' },
  balanced: { label: '建议中档模型', className: 'bg-[#ffb347]/15 text-[#ffb347]' },
  strong: { label: '建议强模型', className: 'bg-[#ff4757]/15 text-[#ff4757]' },
};

const TABS = [
  { key: 'connection', label: '连接' },
  { key: 'model', label: '模型' },
  { key: 'operations', label: '操作模型' },
  { key: 'scheduling', label: '调度' },
  { key: 'advanced', label: '高级' },
] as const;

type TabKey = (typeof TABS)[number]['key'];

type LlmPageKey = 'model' | 'operations' | 'usage';

const LLM_PAGES = [
  {
    key: 'model' as const,
    label: '模型配置',
    href: '/settings/llm/model',
    title: '模型配置',
    subtitle: '供应商、模型列表与调度参数，改动自动写入',
    icon: BrainCircuit,
  },
  {
    key: 'operations' as const,
    label: '模型操作',
    href: '/settings/llm/operations',
    title: '模型操作',
    subtitle: '给每个模型操作指定主模型、副模型和兜底模型，留空按默认模型调度',
    icon: FlaskConical,
  },
  {
    key: 'usage' as const,
    label: 'Token 流量',
    href: '/settings/llm/usage',
    title: 'Token 流量',
    subtitle: '每天各模型的 token 消耗和平均响应时间，来自本机计量日志',
    icon: Activity,
  },
];

const MODEL_TABS = TABS.filter((tab) => tab.key !== 'operations');

const USAGE_RANGES = [7, 14, 30] as const;

interface UsageRow {
  date: string;
  backend: string;
  model: string;
  calls: number;
  okCalls: number;
  promptTokens: number;
  completionTokens: number;
  totalTokens: number;
  avgMs: number;
}

interface UsageData {
  days: number;
  generatedAt: string;
  rows: UsageRow[];
  totals: {
    calls: number;
    okCalls: number;
    promptTokens: number;
    completionTokens: number;
    totalTokens: number;
    avgMs: number;
  };
}

function formatCount(value: number): string {
  return value.toLocaleString('zh-CN');
}

function avgMsClass(ms: number): string {
  if (!ms) return 'text-muted-foreground';
  if (ms > 5000) return 'text-[#ff4757]';
  if (ms > 2000) return 'text-[#ffb347]';
  return 'text-[#00ff88]';
}

const inputCls =
  'w-full rounded-lg border border-border bg-background px-3.5 py-2.5 text-sm text-foreground placeholder:text-muted-foreground/60 focus:border-primary focus:outline-none';
const monoCls = `${inputCls} font-mono`;
const labelCls = 'mb-1.5 block text-sm font-medium text-foreground';
const hintCls = 'mt-1.5 text-xs text-muted-foreground';

interface ModelChoice {
  value: string;
  label: string;
  model: string;
  backend: string;
  supportsImage: boolean;
  multimodal: boolean;
  modality: ModelModality;
  tier: 'fast' | 'capable';
}

/** 所有启用供应商的模型，value 用 backend::model 保存映射关系 */
function modelChoicesFor(providers: Provider[]): ModelChoice[] {
  const enabled = providers.filter((p) => p.enabled);
  const pool = enabled.length > 0 ? enabled : providers;
  const rows: ModelChoice[] = [];
  const seen = new Set<string>();
  for (const p of pool) {
    const models =
      p.models.length > 0
        ? p.models
        : [
            {
              id: p.model,
              tier: p.tier,
              supports_image: p.supports_vision,
              multimodal: false,
              modality: deriveModality({
                supports_image: p.supports_vision,
                multimodal: false,
              }),
              type: '',
              kind: 'chat' as const,
            },
          ];
    for (const model of models) {
      const id = model.id.trim();
      if (!id) continue;
      const modality = deriveModality(model);
      // 向量模型不是对话模型，不进操作模型的可选列表
      if (modality === 'embedding' || (model.kind ?? 'chat') === 'embedding' || model.tier === 'embedding') continue;
      const value = `${p.name}::${id}`;
      if (seen.has(value)) continue;
      seen.add(value);
      rows.push({
        value,
        label: `${id}（${p.name}）`,
        model: id,
        backend: p.name,
        supportsImage: model.supports_image === true || modalitySupports(modality, 'vision'),
        multimodal: model.multimodal === true,
        modality,
        tier: model.tier,
      });
    }
  }
  return rows.sort((a, b) => a.label.localeCompare(b.label, 'zh-CN'));
}

function choiceSupportsOp(choice: ModelChoice, op: LlmOperation): boolean {
  const requirement = op.modality || (op.key === 'vision.recognize' ? 'vision' : '');
  return modalitySupports(choice.modality, requirement);
}

function opModalityLabel(op: LlmOperation): string {
  const requirement = op.modality || (op.key === 'vision.recognize' ? 'vision' : '');
  if (requirement === 'vision') return '需图像理解能力';
  if (requirement === 'chat') return '需对话/推理模型';
  if (requirement === 'embedding') return '需向量模型';
  return '';
}

function modelValue(backend: string, model: string): string {
  if (model) return `${backend}::${model}`;
  if (backend) return `${backend}::`;
  return '';
}

function splitModelValue(value: string): { backend: string; model: string } {
  if (!value) return { backend: '', model: '' };
  const split = value.indexOf('::');
  return split >= 0
    ? { backend: value.slice(0, split), model: value.slice(split + 2) }
    : { backend: '', model: value };
}

function modelOptionsWithCurrent(
  choices: ModelChoice[],
  backend: string,
  model: string
): { value: string; label: string }[] {
  const value = modelValue(backend, model);
  if ((backend || model) && !choices.some((choice) => choice.value === value)) {
    const label = model
      ? `${model}${backend ? `（${backend}）` : ''}（当前）`
      : `后端默认模型（${backend}）`;
    return [{ value, label }, ...choices];
  }
  return choices;
}

function normalizeOps(ops: LlmOperation[]): LlmOperation[] {
  return ops.map((op) => ({
    ...op,
    fallback_backend:
      typeof op.fallback_backend === 'string' ? op.fallback_backend : '',
    fallback_model: typeof op.fallback_model === 'string' ? op.fallback_model : '',
    backstop_backend:
      typeof op.backstop_backend === 'string' ? op.backstop_backend : '',
    backstop_model: typeof op.backstop_model === 'string' ? op.backstop_model : '',
  }));
}

function maskKey(key: string): string {
  if (!key) return '未设置';
  if (key.length <= 8) return '••••';
  return `${key.slice(0, 4)}••••${key.slice(-2)}`;
}

function isHttpUrl(value: string): boolean {
  return /^https?:\/\//i.test(value);
}

function coerceProvider(raw: Record<string, unknown>, fallbackName: string): Provider {
  const apis = normalizeApis(raw);
  const firstApi = apis[0];
  const type: ProviderApiFormat =
    firstApi?.type ??
    (raw.type === 'anthropic' || raw.type === 'openai' || raw.type === 'openai_compat'
      ? raw.type
      : 'openai_compat');
  const defaultAuth = type === 'anthropic' ? 'x-api-key' : 'Authorization';
  const authHeader =
    firstApi?.auth_header ??
    (typeof raw.auth_header === 'string' && raw.auth_header ? raw.auth_header : defaultAuth);
  const prefixDefault = authHeader.toLowerCase() === 'authorization' ? 'Bearer ' : '';
  const defaultTier = raw.tier === 'capable' ? 'capable' : 'fast';
  const models = ensureModelApis(
    normalizeProviderModels(raw, defaultTier, raw.supports_vision === true),
    apis
  );
  const legacy = modelsToLegacy(models, defaultTier);

  return {
    ...raw,
    name: typeof raw.name === 'string' ? raw.name : fallbackName,
    note: typeof raw.note === 'string' ? raw.note : '',
    website: typeof raw.website === 'string' ? raw.website : '',
    api_key: typeof raw.api_key === 'string' ? raw.api_key : '',
    apis,
    endpoint: firstApi?.endpoint ?? (typeof raw.endpoint === 'string' ? raw.endpoint : ''),
    type,
    auth_header: authHeader,
    auth_prefix:
      firstApi?.auth_prefix ??
      (typeof raw.auth_prefix === 'string' ? raw.auth_prefix : prefixDefault),
    model: legacy.model,
    model_map: legacy.model_map,
    models,
    tier: legacy.tier,
    priority:
      typeof raw.priority === 'number' ? raw.priority : Number(raw.priority) || 1,
    capacity:
      typeof raw.capacity === 'number' ? raw.capacity : Number(raw.capacity) || 1,
    enabled: typeof raw.enabled === 'boolean' ? raw.enabled : true,
    supports_vision: legacy.supports_vision,
  };
}

function blankProvider(existing: Provider[]): Provider {
  let name = '新供应商';
  let index = 2;
  while (existing.some((p) => p.name === name)) {
    name = `新供应商 ${index}`;
    index += 1;
  }
  const apis: ProviderApi[] = [
    {
      id: 'default',
      label: '默认',
      type: 'openai_compat',
      endpoint: 'https://api.openai.com/v1',
      auth_header: 'Authorization',
      auth_prefix: 'Bearer ',
    },
  ];
  return {
    name,
    note: '',
    website: '',
    api_key: '',
    apis,
    endpoint: apis[0].endpoint,
    type: apis[0].type,
    auth_header: apis[0].auth_header,
    auth_prefix: apis[0].auth_prefix,
    model: '',
    model_map: {},
    models: [
      { id: '', tier: 'fast', supports_image: false, multimodal: false, modality: 'text', type: '', api: apis[0].id },
    ],
    tier: 'fast',
    priority: existing.length + 1,
    capacity: 1,
    enabled: true,
    supports_vision: false,
  };
}

function Section({
  icon,
  title,
  description,
  children,
}: {
  icon: ReactNode;
  title: string;
  description?: string;
  children: ReactNode;
}) {
  return (
    <div className="neural-card no-hover p-6">
      <div className="mb-5 flex items-start gap-3">
        <span className="mt-0.5 text-primary">{icon}</span>
        <div>
          <h2 className="text-base font-semibold text-foreground">{title}</h2>
          {description && (
            <p className="mt-1 text-xs text-muted-foreground">{description}</p>
          )}
        </div>
      </div>
      {children}
    </div>
  );
}

export default function LlmSettingsPage({
  page = 'model',
}: {
  page?: LlmPageKey;
}) {
  const [providers, setProviders] = useState<Provider[]>([]);
  const [primary, setPrimary] = useState('');
  const [configPath, setConfigPath] = useState('');
  const [updatedAt, setUpdatedAt] = useState<string | null>(null);
  const [selectedName, setSelectedName] = useState<string | null>(null);
  const [draft, setDraft] = useState<Provider | null>(null);
  // 当前正在编辑的 API 格式（纯 UI 状态，不写进配置）
  const [activeApiId, setActiveApiId] = useState<string>('');
  const [jsonText, setJsonText] = useState('');
  const [dirty, setDirty] = useState(false);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [testingModel, setTestingModel] = useState<number | null>(null);
  const [modelTestResults, setModelTestResults] = useState<
    Record<number, ProviderTestResult>
  >({});
  const [removing, setRemoving] = useState(false);
  const [showKey, setShowKey] = useState(false);
  const [activeTab, setActiveTab] = useState<TabKey>('connection');
  const [message, setMessage] = useState<{ type: 'ok' | 'err'; text: string } | null>(null);
  const [ops, setOps] = useState<LlmOperation[]>([]);
  const [opsEnabled, setOpsEnabled] = useState(true);
  const [opsDirty, setOpsDirty] = useState(false);
  const [modelVariables, setModelVariables] = useState<LlmModelVariable[]>([]);
  const [newVariableName, setNewVariableName] = useState('');
  const [newVariableModel, setNewVariableModel] = useState('');
  const [saveError, setSaveError] = useState(false);
  const [savedAt, setSavedAt] = useState<string | null>(null);
  const [usage, setUsage] = useState<UsageData | null>(null);
  const [usageDays, setUsageDays] = useState<number>(7);
  const [usageLoading, setUsageLoading] = useState(false);
  const [usageError, setUsageError] = useState('');

  const draftRef = useRef<Provider | null>(null);
  const providersRef = useRef<Provider[]>([]);
  const opsRef = useRef<LlmOperation[]>([]);
  const draftRevRef = useRef(0);
  const opsRevRef = useRef(0);
  const modelTestTokenRef = useRef(0);
  const saveInFlightRef = useRef(false);

  useEffect(() => {
    draftRef.current = draft;
  }, [draft]);
  useEffect(() => {
    providersRef.current = providers;
  }, [providers]);
  useEffect(() => {
    opsRef.current = ops;
  }, [ops]);

  const opsGroups = useMemo(() => [...new Set(ops.map((op) => op.group))], [ops]);
  const modelChoices = useMemo(() => modelChoicesFor(providers), [providers]);
  const customOps = ops.filter((op) =>
    op.backend ||
    op.model ||
    op.model_variable ||
    op.fallback_backend ||
    op.fallback_model ||
    op.fallback_model_variable ||
    op.backstop_backend ||
    op.backstop_model ||
    op.backstop_model_variable
  ).length;
  const hasChanges = dirty || opsDirty;
  const enabledCount = providers.filter((p) =>
    draft && p.name === selectedName ? draft.enabled : p.enabled
  ).length;
  const activeApi = draft
    ? draft.apis.find((api) => api.id === activeApiId) ?? draft.apis[0]
    : undefined;

  const selectProvider = useCallback((name: string, list: Provider[]) => {
    const found = list.find((p) => p.name === name);
    if (!found) return;
    const copy = {
      ...found,
      apis: found.apis.map((api) => ({ ...api })),
      model_map: { ...found.model_map },
      models: found.models.map((model) => ({ ...model })),
    };
    setSelectedName(name);
    setDraft(copy);
    setActiveApiId(found.apis[0]?.id ?? '');
    setJsonText(JSON.stringify(copy, null, 2));
    setDirty(false);
    modelTestTokenRef.current += 1;
    setModelTestResults({});
    setTestingModel(null);
    setShowKey(false);
  }, []);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const [providersRes, opsRes] = await Promise.all([
        fetch('/api/settings/providers', { cache: 'no-store' }),
        fetch('/api/settings/llm-operations', { cache: 'no-store' }),
      ]);
      const providersJson = (await providersRes.json()) as ProvidersData & { error?: string };
      if (!providersRes.ok) throw new Error(providersJson.error ?? '读取供应商失败');
      const opsJson = (await opsRes.json()) as {
        enabled?: boolean;
        operations?: LlmOperation[];
        modelVariables?: LlmModelVariable[];
        error?: string;
      };
      if (opsRes.ok) {
        setOps(Array.isArray(opsJson.operations) ? normalizeOps(opsJson.operations) : []);
        setOpsEnabled(opsJson.enabled !== false);
        setOpsDirty(false);
        setModelVariables(
          Array.isArray(opsJson.modelVariables) ? opsJson.modelVariables : []
        );
      }
      setProviders(providersJson.providers);
      setPrimary(providersJson.primaryBackend);
      setConfigPath(providersJson.configPath);
      setUpdatedAt(providersJson.updatedAt);
      draftRevRef.current += 1;
      opsRevRef.current += 1;
      setSaveError(false);
      const first = providersJson.providers.find(
        (p) => p.name === providersJson.primaryBackend
      ) ?? providersJson.providers[0];
      if (first) selectProvider(first.name, providersJson.providers);
      else {
        setDraft(null);
        setSelectedName(null);
      }
    } catch (error) {
      setMessage({
        type: 'err',
        text: error instanceof Error ? error.message : String(error),
      });
    } finally {
      setLoading(false);
    }
  }, [selectProvider]);

  useEffect(() => {
    void load();
  }, [load]);

  const loadUsage = useCallback(async (days: number) => {
    setUsageLoading(true);
    setUsageError('');
    try {
      const res = await fetch(`/api/llm/usage?days=${days}`, { cache: 'no-store' });
      const json = (await res.json()) as UsageData & { error?: string };
      if (!res.ok) throw new Error(json.error ?? `读取流量失败 (${res.status})`);
      setUsage(json);
    } catch (error) {
      setUsageError(error instanceof Error ? error.message : String(error));
    } finally {
      setUsageLoading(false);
    }
  }, []);

  useEffect(() => {
    void loadUsage(usageDays);
  }, [loadUsage, usageDays]);

  async function flushPending(): Promise<boolean> {
    if (!dirty && !opsDirty) return true;
    return saveAll({ silent: true });
  }

  async function chooseProvider(name: string) {
    if (name === selectedName) return;
    if (!(await flushPending())) {
      if (!window.confirm('自动保存失败，仍然切换？当前未保存的修改会丢失。')) return;
    }
    selectProvider(name, providersRef.current);
    setActiveTab('connection');
  }

  function toggleProviderEnabled(name: string, enabled: boolean) {
    const enabledCount = providersRef.current.filter((p) => p.enabled).length;
    if (!enabled && enabledCount <= 1) return;
    if (draft && name === selectedName) {
      updateDraft({ enabled });
      return;
    }
    draftRevRef.current += 1;
    const list = providersRef.current.map((p) =>
      p.name === name ? { ...p, enabled } : p
    );
    providersRef.current = list;
    setProviders(list);
    setDirty(true);
    setSaveError(false);
    setMessage(null);
  }

  function updateDraft(patch: Partial<Provider>) {
    if (!draft) return;
    const next = { ...draft, ...patch };
    draftRef.current = next;
    draftRevRef.current += 1;
    setDraft(next);
    setJsonText(JSON.stringify(next, null, 2));
    setDirty(true);
    setSaveError(false);
    setMessage(null);
  }

  function updateApi(patch: Partial<ProviderApi>) {
    if (!draft) return;
    const targetId = activeApiId || draft.apis[0]?.id || '';
    const apis = draft.apis.map((api) =>
      api.id === targetId ? { ...api, ...patch } : api
    );
    const first = apis[0];
    updateDraft({
      apis,
      endpoint: first?.endpoint ?? draft.endpoint,
      type: first?.type ?? draft.type,
      auth_header: first?.auth_header ?? draft.auth_header,
      auth_prefix: first?.auth_prefix ?? draft.auth_prefix,
    });
  }

  function addApi() {
    if (!draft) return;
    const used = new Set(draft.apis.map((api) => api.id));
    let index = draft.apis.length + 1;
    let id = `api${index}`;
    while (used.has(id)) {
      index += 1;
      id = `api${index}`;
    }
    const api: ProviderApi = {
      id,
      label: '',
      type: 'openai_compat',
      endpoint: '',
      auth_header: 'Authorization',
      auth_prefix: 'Bearer ',
    };
    updateDraft({ apis: [...draft.apis, api] });
    setActiveApiId(id);
  }

  function removeApi(id: string) {
    if (!draft || draft.apis.length <= 1) return;
    const apis = draft.apis.filter((api) => api.id !== id);
    const models = ensureModelApis(draft.models, apis);
    const first = apis[0];
    updateDraft({
      apis,
      models,
      endpoint: first.endpoint,
      type: first.type,
      auth_header: first.auth_header,
      auth_prefix: first.auth_prefix,
    });
    if (activeApiId === id) setActiveApiId(first.id);
  }

  function syncModels(models: ProviderModel[]) {
    if (!draft) return;
    modelTestTokenRef.current += 1;
    setModelTestResults({});
    setTestingModel(null);
    const defaultTier = draft.tier === 'capable' ? 'capable' : 'fast';
    const legacy = modelsToLegacy(models, defaultTier);
    updateDraft({
      models,
      model: legacy.model,
      model_map: legacy.model_map,
      supports_vision: legacy.supports_vision,
      tier: legacy.tier,
    });
  }

  function updateModel(index: number, patch: Partial<ProviderModel>) {
    if (!draft) return;
    syncModels(
      draft.models.map((model, current) =>
        current === index ? { ...model, ...patch } : model
      )
    );
  }

  function addModel() {
    if (!draft) return;
    syncModels([
      ...draft.models,
      {
        id: '',
        tier: 'fast',
        supports_image: false,
        multimodal: false,
        modality: 'text',
        type: '',
        api: draft.apis[0]?.id ?? '',
      },
    ]);
  }

  function changeModelModality(index: number, modality: ModelModality) {
    if (!draft) return;
    const vision = modalitySupports(modality, 'vision');
    const embedding = modality === 'embedding';
    const model = draft.models[index];
    if (!model) return;
    updateModel(index, {
      modality,
      supports_image: vision,
      multimodal: modality === 'multimodal',
      ...(embedding
        ? { tier: 'embedding', kind: 'embedding' }
        : model.tier === 'embedding'
          ? { tier: 'fast', kind: 'chat' }
          : {}),
    });
  }

  function removeModel(index: number) {
    if (!draft || draft.models.length <= 1) return;
    syncModels(draft.models.filter((_, current) => current !== index));
  }

  function changeFormat(type: ProviderApiFormat) {
    if (!draft) return;
    const current =
      draft.apis.find((api) => api.id === activeApiId) ?? draft.apis[0];
    const standard = ['Authorization', 'x-api-key', 'api-key', ''];
    const nextAuth =
      current && standard.includes(current.auth_header)
        ? type === 'anthropic'
          ? 'x-api-key'
          : 'Authorization'
        : (current?.auth_header ?? draft.auth_header);
    updateApi({
      type,
      auth_header: nextAuth,
      auth_prefix: nextAuth.toLowerCase() === 'authorization' ? 'Bearer ' : '',
    });
  }

  function applyJson() {
    if (!draft) return;
    try {
      const parsed = JSON.parse(jsonText) as unknown;
      if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
        throw new Error('JSON 必须是一个对象');
      }
      const next = coerceProvider(parsed as Record<string, unknown>, draft.name);
      draftRef.current = next;
      draftRevRef.current += 1;
      setDraft(next);
      setJsonText(JSON.stringify(next, null, 2));
      setDirty(true);
      setSaveError(false);
      setMessage({ type: 'ok', text: 'JSON 已应用到表单，马上自动保存' });
    } catch (error) {
      setMessage({
        type: 'err',
        text: `JSON 解析失败：${error instanceof Error ? error.message : String(error)}`,
      });
    }
  }

  async function addProvider() {
    if (!(await flushPending())) {
      if (!window.confirm('自动保存失败，仍然新增？当前未保存的修改会丢失。')) return;
    }
    const next = blankProvider(providersRef.current);
    const list = [...providersRef.current, next];
    providersRef.current = list;
    draftRef.current = {
      ...next,
      model_map: { ...next.model_map },
      models: next.models.map((model) => ({ ...model })),
    };
    draftRevRef.current += 1;
    setProviders(list);
    setSelectedName(next.name);
    setDraft(draftRef.current);
    setJsonText(JSON.stringify(next, null, 2));
    setDirty(true);
    modelTestTokenRef.current += 1;
    setModelTestResults({});
    setTestingModel(null);
    setActiveTab('connection');
    setMessage({ type: 'ok', text: '已添加供应商，填写后自动保存' });
  }

  async function removeProvider(name: string) {
    if (removing) return;
    const warn = dirty ? '当前供应商的未保存修改会一并丢弃。' : '';
    if (!window.confirm(`删除供应商「${name}」？立即写入配置。${warn}`)) return;
    setRemoving(true);
    setMessage(null);
    try {
      const res = await fetch('/api/settings/providers', {
        method: 'DELETE',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ name }),
      });
      const json = (await res.json()) as ProvidersData & { error?: string };
      if (!res.ok) throw new Error(json.error ?? `删除失败 (${res.status})`);

      providersRef.current = json.providers;
      setProviders(json.providers);
      setPrimary(json.primaryBackend);
      setConfigPath(json.configPath);
      setUpdatedAt(json.updatedAt);
      draftRevRef.current += 1;
      setDirty(false);
      setSaveError(false);

      const next =
        json.providers.find((p) => p.name === json.primaryBackend) ?? json.providers[0];
      if (next) {
        selectProvider(next.name, json.providers);
      } else {
        setDraft(null);
        setSelectedName(null);
        setJsonText('');
      }
      setMessage({ type: 'ok', text: `已删除供应商「${name}」` });
    } catch (error) {
      setMessage({
        type: 'err',
        text: error instanceof Error ? error.message : String(error),
      });
    } finally {
      setRemoving(false);
    }
  }

  function makePrimary(name: string) {
    draftRevRef.current += 1;
    setPrimary(name);
    setDirty(true);
    setSaveError(false);
    setMessage({ type: 'ok', text: `默认供应商切换为「${name}」，马上自动保存` });
  }

  async function saveAll(opts: { silent?: boolean } = {}): Promise<boolean> {
    if (saveInFlightRef.current) return true;
    if (!dirty && !opsDirty) return true;
    saveInFlightRef.current = true;
    setSaving(true);
    if (!opts.silent) setMessage(null);

    const providerRev = draftRevRef.current;
    const opsRev = opsRevRef.current;
    const providerDirty = dirty;
    const opsDirtyNow = opsDirty;
    let savedName: string | null = null;
    let failed = false;

    try {
      if (providerDirty) {
        const currentDraft = draftRef.current;
        const nextProviders = providersRef.current.map((p) =>
          currentDraft && p.name === selectedName ? currentDraft : p
        );
        let nextPrimary = primary;
        if (currentDraft && primary === selectedName && currentDraft.name !== selectedName) {
          nextPrimary = currentDraft.name;
        }
        if (!nextProviders.some((p) => p.name === nextPrimary)) {
          nextPrimary = nextProviders.find((p) => p.enabled)?.name ?? nextProviders[0]?.name ?? '';
        }

        const res = await fetch('/api/settings/providers', {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ primaryBackend: nextPrimary, providers: nextProviders }),
        });
        const json = (await res.json()) as ProvidersData & { error?: string };
        if (!res.ok) throw new Error(json.error ?? `保存失败 (${res.status})`);

        providersRef.current = json.providers;
        setProviders(json.providers);
        setConfigPath(json.configPath);
        setUpdatedAt(json.updatedAt);
        savedName = currentDraft
          ? json.providers.find((p) => p.name === currentDraft.name)?.name ??
            json.providers[0]?.name ??
            null
          : null;

        if (draftRevRef.current === providerRev) {
          setPrimary(json.primaryBackend);
          setDirty(false);
          const saved = savedName
            ? json.providers.find((p) => p.name === savedName)
            : json.providers[0];
          if (saved) {
            const copy = {
              ...saved,
              apis: saved.apis.map((api) => ({ ...api })),
              model_map: { ...saved.model_map },
              models: saved.models.map((model) => ({ ...model })),
            };
            draftRef.current = copy;
            setSelectedName(saved.name);
            setDraft(copy);
            setActiveApiId(saved.apis[0]?.id ?? '');
          }
        } else if (savedName) {
          setSelectedName(savedName);
        }
      }

      if (opsDirtyNow) {
        const operations: Record<
          string,
          {
            backend: string;
            model: string;
            fallback_backend: string;
            fallback_model: string;
            model_variable: string;
            fallback_model_variable: string;
            backstop_backend: string;
            backstop_model: string;
            backstop_model_variable: string;
          }
        > = {};
        for (const op of opsRef.current) {
          operations[op.key] = {
            backend: op.backend.trim(),
            model: op.model.trim(),
            fallback_backend: op.fallback_backend.trim(),
            fallback_model: op.fallback_model.trim(),
            model_variable: (op.model_variable ?? '').trim(),
            fallback_model_variable: (op.fallback_model_variable ?? '').trim(),
            backstop_backend: op.backstop_backend.trim(),
            backstop_model: op.backstop_model.trim(),
            backstop_model_variable: (op.backstop_model_variable ?? '').trim(),
          };
        }
        const res = await fetch('/api/settings/llm-operations', {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            enabled: opsEnabled,
            operations,
            modelVariables,
          }),
        });
        const json = (await res.json()) as {
          enabled?: boolean;
          operations?: LlmOperation[];
          modelVariables?: LlmModelVariable[];
          error?: string;
        };
        if (!res.ok) throw new Error(json.error ?? `保存操作模型失败 (${res.status})`);

        if (opsRevRef.current === opsRev) {
          if (Array.isArray(json.operations)) {
            opsRef.current = json.operations;
            setOps(normalizeOps(json.operations));
          }
          if (Array.isArray(json.modelVariables)) {
            setModelVariables(json.modelVariables);
          }
          setOpsEnabled(json.enabled !== false);
          setOpsDirty(false);
        }
      }

      setSaveError(false);
      setSavedAt(new Date().toLocaleTimeString('zh-CN', { hour12: false }));
      if (!opts.silent) setMessage(null);
      return true;
    } catch (error) {
      failed = true;
      setSaveError(true);
      setMessage({
        type: 'err',
        text: `${opts.silent ? '自动保存失败' : '保存失败'}：${
          error instanceof Error ? error.message : String(error)
        }`,
      });
      return false;
    } finally {
      saveInFlightRef.current = false;
      setSaving(false);
      const stillPending =
        (providerDirty && draftRevRef.current !== providerRev) ||
        (opsDirtyNow && opsRevRef.current !== opsRev);
      if (!failed && stillPending) {
        window.setTimeout(() => {
          void saveAllRef.current({ silent: true });
        }, 400);
      }
    }
  }

  const saveAllRef = useRef(saveAll);
  useEffect(() => {
    saveAllRef.current = saveAll;
  });

  useEffect(() => {
    if (!dirty && !opsDirty) return;
    // 新增模型行还没填 ID 时不保存，否则空行会在服务端规范化时被丢掉
    if (draft?.models.some((model) => !model.id.trim())) return;
    const timer = window.setTimeout(() => {
      void saveAllRef.current({ silent: true });
    }, 900);
    return () => window.clearTimeout(timer);
  }, [draft, providers, ops, opsEnabled, primary, dirty, opsDirty]);

  async function testModel(index: number) {
    if (!draft || testingModel !== null) return;
    const model = draft.models[index];
    const modelId = model?.id.trim() ?? '';
    if (!modelId) return;
    const token = modelTestTokenRef.current + 1;
    modelTestTokenRef.current = token;
    setTestingModel(index);
    setModelTestResults((prev) => {
      const next = { ...prev };
      delete next[index];
      return next;
    });

    try {
      const payload = {
        ...draft,
        model: modelId,
        model_map: {},
        type: model.type || draft.type,
      };
      const res = await fetch('/api/settings/providers/test', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ provider: payload }),
      });
      const json = (await res.json()) as ProviderTestResult & { error?: string };
      if (!res.ok) throw new Error(json.error ?? `测试失败 (${res.status})`);
      if (modelTestTokenRef.current !== token) return;
      setModelTestResults((prev) => ({ ...prev, [index]: json }));
    } catch (error) {
      if (modelTestTokenRef.current !== token) return;
      setModelTestResults((prev) => ({
        ...prev,
        [index]: {
          ok: false,
          status: null,
          error: error instanceof Error ? error.message : String(error),
        },
      }));
    } finally {
      if (modelTestTokenRef.current === token) {
        setTestingModel(null);
      }
    }
  }

  function updateOp(key: string, patch: Partial<LlmOperation>) {
    opsRevRef.current += 1;
    setOps((prev) => prev.map((op) => (op.key === key ? { ...op, ...patch } : op)));
    setOpsDirty(true);
    setSaveError(false);
    setMessage(null);
  }

  // 模型变量：给一组模型起别名，操作引用变量名，改变量指向时所有引用跟着变
  function addModelVariable(name: string, choice: ModelChoice | undefined) {
    const trimmed = name.trim();
    if (!trimmed || !choice) return;
    if (modelVariables.some((v) => v.name === trimmed)) {
      setMessage({ type: 'err', text: `变量名「${trimmed}」已存在` });
      return;
    }
    opsRevRef.current += 1;
    setModelVariables((prev) => [
      ...prev,
      { name: trimmed, backend: choice.backend, model: choice.model },
    ]);
    setOpsDirty(true);
    setSaveError(false);
    setMessage(null);
  }

  function updateModelVariable(name: string, choice: ModelChoice | undefined) {
    if (!choice) return;
    opsRevRef.current += 1;
    setModelVariables((prev) =>
      prev.map((v) => (v.name === name ? { ...v, backend: choice.backend, model: choice.model } : v))
    );
    setOpsDirty(true);
    setSaveError(false);
    setMessage(null);
  }

  function removeModelVariable(name: string) {
    const usage = ops.filter(
      (op) =>
        op.model_variable === name ||
        op.fallback_model_variable === name ||
        op.backstop_model_variable === name
    ).length;
    const warn =
      usage > 0
        ? `有 ${usage} 个操作引用了「${name}」，删除后这些操作会退回默认模型。`
        : '';
    if (!window.confirm(`删除模型变量「${name}」？${warn}`)) return;
    opsRevRef.current += 1;
    setModelVariables((prev) => prev.filter((v) => v.name !== name));
    // 引用它的操作一起清掉变量引用，避免指向不存在的变量
    setOps((prev) =>
      prev.map((op) => ({
        ...op,
        model_variable: op.model_variable === name ? '' : op.model_variable,
        fallback_model_variable:
          op.fallback_model_variable === name ? '' : op.fallback_model_variable,
        backstop_model_variable:
          op.backstop_model_variable === name ? '' : op.backstop_model_variable,
      }))
    );
    setOpsDirty(true);
    setSaveError(false);
    setMessage(null);
  }

  const operationsPanel = (
    <Section
      icon={<FlaskConical className="h-5 w-5" />}
      title="操作模型"
      description="给每个模型操作指定主模型、副模型和兜底模型（主、副都失败或冷却时才会轮到兜底，再往后才是其余启用后端），选项来自所有启用的供应商，也可以选「模型变量」——改变量的指向，所有引用它的操作一起跟着变。留空就按默认模型调度。标「可慢速」的操作可以分配给天翼这类响应慢的模型，标「响应敏感」的不要用慢模型。带模态要求的操作只能选择符合要求的模型。"
    >
      <div className="mb-4 flex flex-wrap items-center justify-between gap-3">
        <p className="text-xs text-muted-foreground">
          已自定义 <span className="text-foreground">{customOps}</span> / {ops.length} 个操作
        </p>
        <label className="flex cursor-pointer items-center gap-2 text-xs text-muted-foreground">
          <input
            type="checkbox"
            checked={opsEnabled}
            onChange={(e) => {
              opsRevRef.current += 1;
              setOpsEnabled(e.target.checked);
              setOpsDirty(true);
              setSaveError(false);
              setMessage(null);
            }}
            className="h-4 w-4 rounded border-border accent-primary"
          />
          启用操作级模型
        </label>
      </div>

      <p className="mb-4 rounded-lg border border-border/60 bg-background/40 px-3 py-2 text-[11px] leading-relaxed text-muted-foreground">
        这里覆盖登记在 cortexia_llm_ops 的全部 {ops.length} 个模型操作，包括主回答、工具循环、
        三层提取、晨报/摘要、路由、分词、重排、图片识别等。留空的操作按默认模型调度。
      </p>

      {ops.length > 0 && (
        <div className="mb-5 rounded-lg border border-primary/30 bg-primary/5 p-3">
          <div className="mb-3 flex flex-wrap items-center justify-between gap-3">
            <div>
              <h3 className="text-xs font-semibold text-foreground">模型变量</h3>
              <p className="mt-1 text-[11px] text-muted-foreground">
                给模型起个名字，操作里选变量名而不是具体模型。改变量的指向，所有引用它的操作一起跟着变。
              </p>
            </div>
            <span className="rounded bg-primary/15 px-1.5 py-0.5 text-[11px] text-primary">
              {modelVariables.length} 个
            </span>
          </div>

          {modelVariables.length > 0 && (
            <div className="mb-3 space-y-2">
              {modelVariables.map((variable) => {
                const target = modelChoices.find(
                  (choice) =>
                    choice.backend === variable.backend && choice.model === variable.model
                );
                const usage = ops.filter(
                  (op) =>
                    op.model_variable === variable.name ||
                    op.fallback_model_variable === variable.name ||
                    op.backstop_model_variable === variable.name
                ).length;
                return (
                  <div
                    key={variable.name}
                    className="flex flex-wrap items-center gap-2 rounded-lg border border-border/60 bg-background/40 px-3 py-2"
                  >
                    <span className="flex h-5 min-w-[4.5rem] items-center rounded bg-primary/15 px-2 font-mono text-xs font-medium text-primary">
                      {variable.name}
                    </span>
                    <select
                      value={target?.value ?? ''}
                      onChange={(e) => {
                        const choice = modelChoices.find((c) => c.value === e.target.value);
                        updateModelVariable(variable.name, choice);
                      }}
                      className="flex-1 rounded-lg border border-border bg-background px-3 py-1.5 text-sm text-foreground focus:border-primary focus:outline-none"
                    >
                      {!target && (variable.backend || variable.model) && (
                        <option value="">
                          {variable.model || '后端默认'}（{variable.backend}）（当前）
                        </option>
                      )}
                      {modelChoices.map((choice) => (
                        <option key={choice.value} value={choice.value}>
                          {choice.label}
                        </option>
                      ))}
                    </select>
                    {usage > 0 && (
                      <span className="text-[11px] text-muted-foreground">
                        {usage} 个操作在用
                      </span>
                    )}
                    <button
                      type="button"
                      onClick={() => removeModelVariable(variable.name)}
                      className="rounded-md border border-border px-2 py-1 text-[11px] text-muted-foreground transition-colors hover:border-[#ff4757]/50 hover:text-[#ff4757]"
                      title="删除这个变量"
                    >
                      <Trash2 className="h-3.5 w-3.5" />
                    </button>
                  </div>
                );
              })}
            </div>
          )}

          <div className="flex flex-wrap items-end gap-2">
            <label className="block min-w-[160px] flex-1">
              <span className="mb-1 block text-xs font-medium text-foreground">变量名</span>
              <input
                value={newVariableName}
                onChange={(e) => setNewVariableName(e.target.value)}
                placeholder="例如：强模型"
                className="w-full rounded-lg border border-border bg-background px-3 py-1.5 text-sm text-foreground focus:border-primary focus:outline-none"
              />
            </label>
            <label className="block min-w-[220px] flex-1">
              <span className="mb-1 block text-xs font-medium text-foreground">指向模型</span>
              <select
                value={newVariableModel}
                onChange={(e) => setNewVariableModel(e.target.value)}
                className="w-full rounded-lg border border-border bg-background px-3 py-1.5 text-sm text-foreground focus:border-primary focus:outline-none"
              >
                <option value="">选择模型</option>
                {modelChoices.map((choice) => (
                  <option key={choice.value} value={choice.value}>
                    {choice.label} · {modalityLabel(choice.modality)}
                  </option>
                ))}
              </select>
            </label>
            <button
              type="button"
              onClick={() => {
                const choice = modelChoices.find((c) => c.value === newVariableModel);
                addModelVariable(newVariableName, choice);
                if (choice) {
                  setNewVariableName('');
                  setNewVariableModel('');
                }
              }}
              disabled={!newVariableName.trim() || !newVariableModel}
              className="rounded-lg bg-primary/15 px-4 py-1.5 text-sm font-medium text-primary transition-colors hover:bg-primary hover:text-primary-foreground disabled:cursor-not-allowed disabled:opacity-40"
            >
              添加变量
            </button>
          </div>
          {modelChoices.length === 0 && (
            <p className="mt-2 text-[11px] text-[#ffb347]">
              没有可用模型，请先到模型页添加模型。
            </p>
          )}
        </div>
      )}

      {ops.length === 0 ? (
        <p className="text-sm text-muted-foreground">暂无可配置的操作。</p>
      ) : (
        <div>
          <div className="hidden grid-cols-[minmax(0,1fr)_200px_200px_200px] gap-3 px-3 pb-1 text-[11px] text-muted-foreground md:grid">
            <span>操作</span>
            <span>主模型</span>
            <span>副模型（主模型失败时）</span>
            <span>兜底模型（主副都失败时）</span>
          </div>
          <div className="space-y-5">
            {opsGroups.map((group) => (
              <div key={group}>
                <h3 className="mb-2 text-xs font-semibold uppercase tracking-wide text-muted-foreground">
                  {group}
                </h3>
                <div className="space-y-2">
                {ops
                  .filter((op) => op.group === group)
                  .map((op) => {
                    const meta = RECOMMEND_META[op.recommend];
                    const opChoices = modelChoices.filter((choice) =>
                      choiceSupportsOp(choice, op)
                    );
                    const modalityText = opModalityLabel(op);
                    // 变量模式：value 用 var:<名字>，指向的模型由变量展开
                    const primaryValue = op.model_variable
                      ? `var:${op.model_variable}`
                      : modelValue(op.backend, op.model);
                    const fallbackValue = op.fallback_model_variable
                      ? `var:${op.fallback_model_variable}`
                      : modelValue(op.fallback_backend, op.fallback_model);
                    const backstopValue = op.backstop_model_variable
                      ? `var:${op.backstop_model_variable}`
                      : modelValue(op.backstop_backend, op.backstop_model);
                    const primaryVar = op.model_variable
                      ? modelVariables.find((v) => v.name === op.model_variable)
                      : undefined;
                    const fallbackVar = op.fallback_model_variable
                      ? modelVariables.find((v) => v.name === op.fallback_model_variable)
                      : undefined;
                    const backstopVar = op.backstop_model_variable
                      ? modelVariables.find((v) => v.name === op.backstop_model_variable)
                      : undefined;
                    const primaryVarChoice = primaryVar
                      ? modelChoices.find(
                          (c) => c.backend === primaryVar.backend && c.model === primaryVar.model
                        )
                      : undefined;
                    const fallbackVarChoice = fallbackVar
                      ? modelChoices.find(
                          (c) => c.backend === fallbackVar.backend && c.model === fallbackVar.model
                        )
                      : undefined;
                    const backstopVarChoice = backstopVar
                      ? modelChoices.find(
                          (c) => c.backend === backstopVar.backend && c.model === backstopVar.model
                        )
                      : undefined;
                    const variableOptions = modelVariables.map((variable) => {
                      const choice = modelChoices.find(
                        (c) => c.backend === variable.backend && c.model === variable.model
                      );
                      return {
                        value: `var:${variable.name}`,
                        label: `${variable.name} → ${
                          choice ? choice.label : variable.model || '后端默认'
                        }`,
                        eligible: choice ? choiceSupportsOp(choice, op) : false,
                      };
                    });
                    const primaryOptions = modelOptionsWithCurrent(
                      opChoices,
                      op.backend,
                      op.model
                    );
                    const fallbackOptions = modelOptionsWithCurrent(
                      opChoices,
                      op.fallback_backend,
                      op.fallback_model
                    );
                    const backstopOptions = modelOptionsWithCurrent(
                      opChoices,
                      op.backstop_backend,
                      op.backstop_model
                    );
                    const primaryEligible = op.model_variable
                      ? Boolean(primaryVarChoice && choiceSupportsOp(primaryVarChoice, op))
                      : !(op.backend || op.model) ||
                        opChoices.some((choice) => choice.value === primaryValue);
                    const fallbackEligible = op.fallback_model_variable
                      ? Boolean(fallbackVarChoice && choiceSupportsOp(fallbackVarChoice, op))
                      : !(op.fallback_backend || op.fallback_model) ||
                        opChoices.some((choice) => choice.value === fallbackValue);
                    const backstopEligible = op.backstop_model_variable
                      ? Boolean(backstopVarChoice && choiceSupportsOp(backstopVarChoice, op))
                      : !(op.backstop_backend || op.backstop_model) ||
                        opChoices.some((choice) => choice.value === backstopValue);
                    const invalidPrimary = !primaryEligible;
                    const invalidFallback = !fallbackEligible;
                    const invalidBackstop = !backstopEligible;
                    const customized = Boolean(
                      op.backend ||
                        op.model ||
                        op.model_variable ||
                        op.fallback_backend ||
                        op.fallback_model ||
                        op.fallback_model_variable ||
                        op.backstop_backend ||
                        op.backstop_model ||
                        op.backstop_model_variable
                    );
                    return (
                      <div
                        key={op.key}
                        className="grid grid-cols-1 items-center gap-3 rounded-lg border border-border/60 bg-background/40 p-3 md:grid-cols-[minmax(0,1fr)_200px_200px_200px]"
                      >
                        <div className="min-w-0">
                          <div className="flex flex-wrap items-center gap-2">
                            <span className="text-sm font-medium text-foreground">
                              {op.label}
                            </span>
                            <code className="rounded bg-muted px-1.5 py-0.5 text-[11px] text-muted-foreground">
                              {op.key}
                            </code>
                            <span
                              className={`rounded px-1.5 py-0.5 text-[11px] ${meta.className}`}
                            >
                              {meta.label}
                            </span>
                            {op.latency_sensitive === false ? (
                              <span
                                className="rounded bg-[#00ff88]/15 px-1.5 py-0.5 text-[11px] text-[#00ff88]"
                                title="后台/批处理操作，可以使用响应慢的模型"
                              >
                                可慢速
                              </span>
                            ) : (
                              <span
                                className="rounded bg-muted px-1.5 py-0.5 text-[11px] text-muted-foreground"
                                title="在回答链路上，建议使用响应快的模型"
                              >
                                响应敏感
                              </span>
                            )}
                            {modalityText && (
                              <span
                                className="rounded bg-[#ffb347]/15 px-1.5 py-0.5 text-[11px] text-[#ffb347]"
                                title="该操作只能选择符合模态要求的模型"
                              >
                                {modalityText}
                              </span>
                            )}
                            {customized && (
                              <button
                                onClick={() =>
                                  updateOp(op.key, {
                                    backend: '',
                                    model: '',
                                    model_variable: '',
                                    fallback_backend: '',
                                    fallback_model: '',
                                    fallback_model_variable: '',
                                    backstop_backend: '',
                                    backstop_model: '',
                                    backstop_model_variable: '',
                                  })
                                }
                                className="text-[11px] text-muted-foreground underline-offset-2 hover:text-primary hover:underline"
                              >
                                重置
                              </button>
                            )}
                          </div>
                          <p className="mt-1 line-clamp-2 text-xs text-muted-foreground">
                            {op.description}
                          </p>
                          {opChoices.length === 0 && (
                            <p className="mt-1 text-xs text-[#ffb347]">
                              {modalityText
                                ? `没有符合「${modalityText}」的模型，请先到模型页设置模型模态。`
                                : '没有可用模型，请先到模型页添加模型。'}
                            </p>
                          )}
                          {invalidPrimary && (
                            <p className="mt-1 text-xs text-[#ff4757]">
                              {modalityText
                                ? `当前主模型不符合「${modalityText}」，请重新选择。`
                                : '当前主模型不可用，请重新选择。'}
                            </p>
                          )}
                          {invalidFallback && (
                            <p className="mt-1 text-xs text-[#ff4757]">
                              {modalityText
                                ? `当前副模型不符合「${modalityText}」，请重新选择。`
                                : '当前副模型不可用，请重新选择。'}
                            </p>
                          )}
                          {invalidBackstop && (
                            <p className="mt-1 text-xs text-[#ff4757]">
                              {modalityText
                                ? `当前兜底模型不符合「${modalityText}」，请重新选择。`
                                : '当前兜底模型不可用，请重新选择。'}
                            </p>
                          )}
                        </div>
                        <select
                          value={primaryValue}
                          onChange={(e) => {
                            const value = e.target.value;
                            if (!value) {
                              updateOp(op.key, {
                                backend: '',
                                model: '',
                                model_variable: '',
                              });
                              return;
                            }
                            if (value.startsWith('var:')) {
                              updateOp(op.key, {
                                backend: '',
                                model: '',
                                model_variable: value.slice(4),
                              });
                              return;
                            }
                            const { backend, model } = splitModelValue(value);
                            updateOp(op.key, { backend, model, model_variable: '' });
                          }}
                          className="w-full rounded-lg border border-border bg-background px-3 py-2 text-sm text-foreground focus:border-primary focus:outline-none"
                        >
                          <option value="">默认模型</option>
                          {op.model_variable && !primaryVar && (
                            <option value={primaryValue} disabled>
                              变量 {op.model_variable}（不存在）
                            </option>
                          )}
                          {variableOptions.map((option) => (
                            <option
                              key={option.value}
                              value={option.value}
                              disabled={!option.eligible}
                            >
                              {option.label}
                            </option>
                          ))}
                          {primaryOptions.map((choice) => (
                            <option key={choice.value} value={choice.value}>
                              {choice.label}
                            </option>
                          ))}
                        </select>
                        <select
                          value={fallbackValue}
                          onChange={(e) => {
                            const value = e.target.value;
                            if (!value) {
                              updateOp(op.key, {
                                fallback_backend: '',
                                fallback_model: '',
                                fallback_model_variable: '',
                              });
                              return;
                            }
                            if (value.startsWith('var:')) {
                              updateOp(op.key, {
                                fallback_backend: '',
                                fallback_model: '',
                                fallback_model_variable: value.slice(4),
                              });
                              return;
                            }
                            const { backend, model } = splitModelValue(value);
                            updateOp(op.key, {
                              fallback_backend: backend,
                              fallback_model: model,
                              fallback_model_variable: '',
                            });
                          }}
                          className="w-full rounded-lg border border-border bg-background px-3 py-2 text-sm text-foreground focus:border-primary focus:outline-none"
                        >
                          <option value="">无</option>
                          {op.fallback_model_variable && !fallbackVar && (
                            <option value={fallbackValue} disabled>
                              变量 {op.fallback_model_variable}（不存在）
                            </option>
                          )}
                          {variableOptions.map((option) => (
                            <option
                              key={option.value}
                              value={option.value}
                              disabled={!option.eligible}
                            >
                              {option.label}
                            </option>
                          ))}
                          {fallbackOptions.map((choice) => (
                            <option key={choice.value} value={choice.value}>
                              {choice.label}
                            </option>
                          ))}
                        </select>
                        <select
                          value={backstopValue}
                          onChange={(e) => {
                            const value = e.target.value;
                            if (!value) {
                              updateOp(op.key, {
                                backstop_backend: '',
                                backstop_model: '',
                                backstop_model_variable: '',
                              });
                              return;
                            }
                            if (value.startsWith('var:')) {
                              updateOp(op.key, {
                                backstop_backend: '',
                                backstop_model: '',
                                backstop_model_variable: value.slice(4),
                              });
                              return;
                            }
                            const { backend, model } = splitModelValue(value);
                            updateOp(op.key, {
                              backstop_backend: backend,
                              backstop_model: model,
                              backstop_model_variable: '',
                            });
                          }}
                          className="w-full rounded-lg border border-border bg-background px-3 py-2 text-sm text-foreground focus:border-primary focus:outline-none"
                        >
                          <option value="">无（失败后按其余启用后端兜底）</option>
                          {op.backstop_model_variable && !backstopVar && (
                            <option value={backstopValue} disabled>
                              变量 {op.backstop_model_variable}（不存在）
                            </option>
                          )}
                          {variableOptions.map((option) => (
                            <option
                              key={option.value}
                              value={option.value}
                              disabled={!option.eligible}
                            >
                              {option.label}
                            </option>
                          ))}
                          {backstopOptions.map((choice) => (
                            <option key={choice.value} value={choice.value}>
                              {choice.label}
                            </option>
                          ))}
                        </select>
                      </div>
                    );
                  })}
              </div>
            </div>
          ))}
          </div>
        </div>
      )}
    </Section>
  );

  const tabDirty: Record<TabKey, boolean> = {
    connection: dirty,
    model: dirty,
    operations: opsDirty,
    scheduling: dirty,
    advanced: dirty,
  };

  const pageMeta = LLM_PAGES.find((item) => item.key === page) ?? LLM_PAGES[0];
  const PageIcon = pageMeta.icon;
  const headerBusy = page === 'usage' ? usageLoading : loading;
  const crumbs =
    page === 'model'
      ? [
          { label: '设置', href: '/settings' },
          { label: pageMeta.title },
        ]
      : [
          { label: '设置', href: '/settings' },
          { label: 'LLM 配置', href: '/settings/llm/model' },
          { label: pageMeta.title },
        ];

  return (
    <div className="p-8">
      <Breadcrumbs items={crumbs} />

      <div className="mb-5 flex flex-wrap items-center justify-between gap-4">
        <div className="flex items-center gap-4">
          <PageIcon className="h-8 w-8 text-primary" />
          <div>
            <h1 className="text-2xl font-bold text-foreground">{pageMeta.title}</h1>
            <p className="text-sm text-muted-foreground">
              {pageMeta.subtitle}
              {page === 'model'
                ? ` ${configPath || '.cortexia/config.json'}`
                : ''}
            </p>
          </div>
        </div>
        <button
          onClick={() => {
            if (page === 'usage') void loadUsage(usageDays);
            else void load();
          }}
          disabled={headerBusy}
          className="flex items-center gap-2 rounded-lg bg-muted px-4 py-2 text-muted-foreground transition-all hover:bg-primary hover:text-primary-foreground disabled:opacity-50"
        >
          <RefreshCw className={`h-4 w-4 ${headerBusy ? 'animate-spin' : ''}`} />
          <span className="font-medium">重新读取</span>
        </button>
      </div>

      <div className="mb-6 flex flex-wrap gap-1 rounded-xl bg-muted/60 p-1">
        {LLM_PAGES.map((item) => (
          <Link
            key={item.key}
            href={item.href}
            className={`flex items-center gap-1.5 rounded-lg px-4 py-1.5 text-sm font-medium transition-colors ${
              page === item.key
                ? 'bg-background text-foreground shadow-sm'
                : 'text-muted-foreground hover:text-foreground'
            }`}
          >
            {item.label}
          </Link>
        ))}
      </div>

      {message && (
        <div
          className={`mb-4 flex items-start gap-2 rounded-xl border p-4 ${
            message.type === 'ok'
              ? 'border-[#00ff88] bg-[#00ff88]/10'
              : 'border-[#ff4757] bg-[#ff4757]/10'
          }`}
        >
          {message.type === 'ok' ? (
            <CheckCircle2 className="mt-0.5 h-4 w-4 text-[#00ff88]" />
          ) : (
            <AlertTriangle className="mt-0.5 h-4 w-4 text-[#ff4757]" />
          )}
          <p
            className={`text-sm ${
              message.type === 'ok' ? 'text-[#00ff88]' : 'text-[#ff4757]'
            }`}
          >
            {message.text}
          </p>
        </div>
      )}

      {page === 'usage' && (
      <div className="neural-card no-hover mb-6 p-6">
        <div className="mb-4 flex flex-wrap items-center justify-end gap-3">
          <div className="flex items-center gap-2">
            <select
              value={usageDays}
              onChange={(e) => setUsageDays(Number(e.target.value))}
              className="rounded-lg border border-border bg-background px-3 py-1.5 text-sm text-foreground focus:border-primary focus:outline-none"
            >
              {USAGE_RANGES.map((days) => (
                <option key={days} value={days}>
                  近 {days} 天
                </option>
              ))}
            </select>
            <button
              onClick={() => void loadUsage(usageDays)}
              disabled={usageLoading}
              className="rounded-lg bg-muted p-2 text-muted-foreground transition-colors hover:bg-primary hover:text-primary-foreground disabled:opacity-50"
              title="刷新流量"
            >
              <RefreshCw className={`h-4 w-4 ${usageLoading ? 'animate-spin' : ''}`} />
            </button>
          </div>
        </div>

        {usageError && (
          <p className="mb-3 flex items-center gap-1.5 text-xs text-[#ff4757]">
            <AlertTriangle className="h-3.5 w-3.5" />
            {usageError}
          </p>
        )}

        <div className="mb-4 grid grid-cols-1 gap-3 sm:grid-cols-3">
          {[
            ['总调用', usage ? formatCount(usage.totals.calls) : '—'],
            ['总 Token', usage ? formatCount(usage.totals.totalTokens) : '—'],
            [
              '平均响应',
              usage && usage.totals.okCalls ? `${formatCount(usage.totals.avgMs)} ms` : '—',
            ],
          ].map(([label, value]) => (
            <div key={label} className="rounded-lg border border-border/60 bg-background/40 px-3 py-2.5">
              <p className="text-[11px] text-muted-foreground">{label}</p>
              <p className="mt-0.5 font-mono text-lg text-foreground">{value}</p>
            </div>
          ))}
        </div>

        {usage && usage.rows.length > 0 && (
          <TokenUsageChart rows={usage.rows} days={usage.days} />
        )}

        {usageLoading && !usage ? (
          <p className="py-6 text-center text-sm text-muted-foreground">读取流量中…</p>
        ) : !usage || usage.rows.length === 0 ? (
          <p className="py-6 text-center text-sm text-muted-foreground">
            还没有调用记录。聊天或后台任务跑过之后就会出现在这里。
          </p>
        ) : (
          <div className="overflow-x-auto">
            <p className="mb-2 mt-4 text-[11px] text-muted-foreground">明细</p>
            <table className="w-full text-sm">
              <thead>
                <tr className="border-b border-border text-left text-[11px] text-muted-foreground">
                  <th className="pb-2 pr-3 font-medium">日期</th>
                  <th className="pb-2 pr-3 font-medium">模型</th>
                  <th className="pb-2 pr-3 text-right font-medium">调用</th>
                  <th className="pb-2 pr-3 text-right font-medium">输入</th>
                  <th className="pb-2 pr-3 text-right font-medium">输出</th>
                  <th className="pb-2 pr-3 text-right font-medium">合计</th>
                  <th className="pb-2 text-right font-medium">平均响应</th>
                </tr>
              </thead>
              <tbody>
                {usage.rows.map((row) => (
                  <tr
                    key={`${row.date}-${row.backend}-${row.model}`}
                    className="border-b border-border/40 last:border-0"
                  >
                    <td className="py-2 pr-3 font-mono text-xs text-muted-foreground">{row.date}</td>
                    <td className="py-2 pr-3">
                      <div className="text-foreground">{row.backend}</div>
                      <div className="font-mono text-[11px] text-muted-foreground">
                        {row.model || '—'}
                      </div>
                    </td>
                    <td className="py-2 pr-3 text-right font-mono">{formatCount(row.calls)}</td>
                    <td className="py-2 pr-3 text-right font-mono text-muted-foreground">
                      {formatCount(row.promptTokens)}
                    </td>
                    <td className="py-2 pr-3 text-right font-mono text-muted-foreground">
                      {formatCount(row.completionTokens)}
                    </td>
                    <td className="py-2 pr-3 text-right font-mono text-primary">
                      {formatCount(row.totalTokens)}
                    </td>
                    <td className={`py-2 text-right font-mono ${avgMsClass(row.avgMs)}`}>
                      {row.avgMs ? `${formatCount(row.avgMs)} ms` : '—'}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
        {usage && usage.rows.length > 0 && (
          <p className="mt-3 text-[11px] text-muted-foreground">
            平均响应只统计成功调用；绿色 &lt; 2 秒，黄色 &lt; 5 秒，红色 ≥ 5 秒。
          </p>
        )}
      </div>
      )}

      {page === 'model' && (
      <div className="grid grid-cols-1 gap-6 xl:grid-cols-[300px_minmax(0,1fr)]">
        <aside className="neural-card no-hover self-start p-4 xl:sticky xl:top-6">
          <div className="mb-3 flex items-center justify-between gap-2">
            <div className="flex items-center gap-2">
              <Server className="h-4 w-4 text-primary" />
              <h2 className="text-sm font-semibold text-foreground">供应商</h2>
              <span className="rounded bg-muted px-1.5 py-0.5 text-[11px] text-muted-foreground">
                {providers.length}
              </span>
            </div>
            <button
              onClick={addProvider}
              className="flex items-center gap-1 rounded-md bg-primary/15 px-2 py-1 text-xs font-medium text-primary transition-colors hover:bg-primary hover:text-primary-foreground"
            >
              <Plus className="h-3 w-3" />
              新增
            </button>
          </div>

          {loading ? (
            <p className="px-1 py-6 text-center text-sm text-muted-foreground">读取中…</p>
          ) : providers.length === 0 ? (
            <p className="px-1 py-6 text-center text-sm text-muted-foreground">还没有供应商</p>
          ) : (
            <div className="space-y-1.5">
              {providers.map((provider) => {
                const isSelected = provider.name === selectedName;
                const isPrimary = provider.name === primary;
                const isEnabled = isSelected && draft ? draft.enabled : provider.enabled;
                return (
                  <div
                    key={provider.name}
                    onClick={() => chooseProvider(provider.name)}
                    className={`cursor-pointer rounded-lg border p-3 transition-colors ${
                      isSelected
                        ? 'border-primary bg-primary/10'
                        : 'border-border/60 bg-background/30 hover:border-primary/40'
                    }`}
                  >
                    <div className="flex items-center gap-2">
                      <span
                        className={`h-1.5 w-1.5 shrink-0 rounded-full ${
                          isEnabled ? 'bg-[#00ff88]' : 'bg-muted-foreground/40'
                        }`}
                        title={isEnabled ? '已启用' : '已禁用'}
                      />
                      <span
                        className={`min-w-0 flex-1 truncate text-sm font-medium ${
                          isEnabled ? 'text-foreground' : 'text-muted-foreground'
                        }`}
                      >
                        {provider.name}
                      </span>
                      {isPrimary && (
                        <Star className="h-3.5 w-3.5 shrink-0 text-[#ffb347]" fill="currentColor" />
                      )}
                      <label
                        onClick={(e) => e.stopPropagation()}
                        title={
                          isEnabled && enabledCount <= 1
                            ? '至少启用一个供应商'
                            : isEnabled
                              ? '点击禁用'
                              : '点击启用'
                        }
                        className="ml-auto flex shrink-0 cursor-pointer items-center gap-1 text-[11px] text-muted-foreground"
                      >
                        <input
                          type="checkbox"
                          checked={isEnabled}
                          disabled={isEnabled && enabledCount <= 1}
                          onChange={(e) => toggleProviderEnabled(provider.name, e.target.checked)}
                          className="h-3.5 w-3.5 cursor-pointer rounded border-border accent-primary disabled:cursor-not-allowed disabled:opacity-40"
                        />
                        启用
                      </label>
                    </div>
                    <p className="mt-1 truncate pl-3.5 text-xs text-muted-foreground">
                      {provider.model || provider.endpoint || '未配置模型'}
                    </p>
                    <div className="mt-1.5 flex flex-wrap items-center gap-1.5 pl-3.5 text-[11px] text-muted-foreground">
                      <span className="rounded bg-primary/10 px-1.5 py-0.5 text-primary">
                        {API_FORMATS.find((f) => f.value === provider.type)?.label ??
                          provider.type}
                      </span>
                      {!isEnabled && (
                        <span className="rounded bg-[#ff4757]/15 px-1.5 py-0.5 text-[#ff4757]">
                          已禁用
                        </span>
                      )}
                    </div>
                  </div>
                );
              })}
            </div>
          )}

          <div className="mt-3 border-t border-border pt-3 text-[11px] leading-relaxed text-muted-foreground">
            <p>
              默认供应商：
              <span className="text-foreground">{primary || '未设置'}</span>
            </p>
            <p className="mt-1">
              配置：<span className="font-mono">{configPath || '.cortexia/config.json'}</span>
            </p>
            {updatedAt && (
              <p className="mt-0.5">
                更新：{new Date(updatedAt).toLocaleString('zh-CN', { hour12: false })}
              </p>
            )}
          </div>
        </aside>

        <section className="min-w-0 space-y-4">
          {!draft ? (
            <div className="neural-card no-hover p-12 text-center">
              <Server className="mx-auto mb-4 h-14 w-14 text-primary/20" />
              <p className="text-muted-foreground">选一个供应商编辑，或点左侧新增</p>
            </div>
          ) : (
            <>
              <div className="neural-card no-hover p-5">
                <div className="flex flex-wrap items-center gap-3">
                  <h2 className="text-lg font-semibold text-foreground">
                    {draft.name || '未命名供应商'}
                  </h2>
                  {draft.name === primary && (
                    <span className="flex items-center gap-1 rounded bg-[#ffb347]/15 px-2 py-0.5 text-[11px] text-[#ffb347]">
                      <Star className="h-3 w-3" fill="currentColor" />
                      默认
                    </span>
                  )}
                  {!draft.enabled && (
                    <span className="rounded bg-[#ff4757]/15 px-2 py-0.5 text-[11px] text-[#ff4757]">
                      已禁用
                    </span>
                  )}
                  {dirty && (
                    <span className="rounded bg-[#ffb347]/15 px-2 py-0.5 text-[11px] text-[#ffb347]">
                      未保存
                    </span>
                  )}

                  <span className="ml-auto" />
                  {draft.name !== primary && (
                    <button
                      onClick={() => makePrimary(draft.name)}
                      className="rounded-md border border-[#ffb347]/40 px-2.5 py-1 text-xs text-[#ffb347] transition-colors hover:bg-[#ffb347]/10"
                    >
                      设为默认
                    </button>
                  )}
                  <button
                    onClick={() => void removeProvider(draft.name)}
                    disabled={removing || providers.length <= 1}
                    title={
                      providers.length <= 1 ? '至少保留一个供应商' : `删除供应商「${draft.name}」`
                    }
                    className="flex items-center gap-1.5 rounded-md border border-[#ff4757]/40 px-2.5 py-1 text-xs text-[#ff4757] transition-colors hover:bg-[#ff4757]/15 disabled:cursor-not-allowed disabled:opacity-40"
                  >
                    <Trash2 className="h-3.5 w-3.5" />
                    {removing ? '删除中…' : '删除'}
                  </button>
                </div>
                <div className="mt-2 flex flex-wrap items-center gap-x-4 gap-y-1 text-xs text-muted-foreground">
                  <span className="truncate font-mono">{draft.endpoint || '未填写请求地址'}</span>
                  <span>{maskKey(draft.api_key)}</span>
                  <span>优先级 {draft.priority}</span>
                </div>
              </div>

              <div className="flex flex-wrap gap-1 rounded-xl bg-muted/60 p-1">
                {MODEL_TABS.map((tab) => {
                  const active = activeTab === tab.key;
                  return (
                    <button
                      key={tab.key}
                      onClick={() => setActiveTab(tab.key)}
                      className={`flex items-center gap-1.5 rounded-lg px-4 py-1.5 text-sm font-medium transition-colors ${
                        active
                          ? 'bg-background text-foreground shadow-sm'
                          : 'text-muted-foreground hover:text-foreground'
                      }`}
                    >
                      {tab.label}
                      {tabDirty[tab.key] && (
                        <span className="h-1.5 w-1.5 rounded-full bg-[#ffb347]" />
                      )}
                    </button>
                  );
                })}
              </div>

              {activeTab === 'connection' && (
                <Section
                  icon={<KeyRound className="h-5 w-5" />}
                  title="连接参数"
                  description="请求地址、API 格式和认证方式决定 Cortexia 怎么连到这个供应商"
                >
                  <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
                    <label className="block">
                      <span className={labelCls}>供应商名称</span>
                      <input
                        value={draft.name}
                        onChange={(e) => updateDraft({ name: e.target.value })}
                        className={inputCls}
                      />
                    </label>
                    <label className="block">
                      <span className={labelCls}>备注</span>
                      <input
                        value={draft.note}
                        onChange={(e) => updateDraft({ note: e.target.value })}
                        placeholder="例如：公司代理、备用模型"
                        className={inputCls}
                      />
                    </label>

                    <div className="md:col-span-2">
                      <span className={labelCls}>API 格式</span>
                      <div className="flex flex-wrap items-center gap-2">
                        {draft.apis.map((api) => {
                          const selected = api.id === (activeApi?.id ?? '');
                          return (
                            <span
                              key={api.id}
                              className={`inline-flex items-center gap-1 rounded-lg border px-2 py-1 text-xs ${
                                selected
                                  ? 'border-primary/60 bg-primary/15 text-primary'
                                  : 'border-border text-muted-foreground'
                              }`}
                            >
                              <button
                                type="button"
                                onClick={() => setActiveApiId(api.id)}
                                title={api.endpoint || '未填写请求地址'}
                              >
                                {api.label || api.id}
                              </button>
                              {draft.apis.length > 1 && (
                                <button
                                  type="button"
                                  onClick={() => removeApi(api.id)}
                                  className="text-muted-foreground hover:text-[#ff4757]"
                                  title="删除这个 API 格式"
                                >
                                  <Trash2 className="h-3 w-3" />
                                </button>
                              )}
                            </span>
                          );
                        })}
                        <button
                          type="button"
                          onClick={addApi}
                          className="inline-flex items-center gap-1 rounded-lg border border-dashed border-border px-2 py-1 text-xs text-muted-foreground hover:border-primary/50 hover:text-primary"
                        >
                          <Plus className="h-3 w-3" /> 新增
                        </button>
                      </div>
                      <p className={hintCls}>
                        同一个供应商可以有多套端点和协议（例如对话用 Anthropic、向量用 OpenAI 兼容），在模型里选择用哪一套。
                      </p>
                    </div>

                    <label className="block md:col-span-2">
                      <span className={labelCls}>请求地址</span>
                      <input
                        value={activeApi?.endpoint ?? draft.endpoint}
                        onChange={(e) => updateApi({ endpoint: e.target.value })}
                        placeholder="https://api.example.com/v1"
                        className={monoCls}
                      />
                      <p className={hintCls}>填到版本号为止，例如 /v1；不要带具体接口路径。</p>
                    </label>

                    <label className="block">
                      <span className={labelCls}>协议</span>
                      <select
                        value={activeApi?.type ?? draft.type}
                        onChange={(e) => changeFormat(e.target.value as ProviderApiFormat)}
                        className={inputCls}
                      >
                        {API_FORMATS.map((format) => (
                          <option key={format.value} value={format.value}>
                            {format.label}
                          </option>
                        ))}
                      </select>
                    </label>
                    <label className="block">
                      <span className={labelCls}>官网链接</span>
                      <div className="flex items-center gap-2">
                        <input
                          value={draft.website}
                          onChange={(e) => updateDraft({ website: e.target.value })}
                          placeholder="https://..."
                          className={inputCls}
                        />
                        {isHttpUrl(draft.website) && (
                          <a
                            href={draft.website}
                            target="_blank"
                            rel="noreferrer"
                            className="shrink-0 rounded-lg bg-muted p-2.5 text-primary hover:bg-primary/15"
                            title="打开官网"
                          >
                            <Globe className="h-4 w-4" />
                          </a>
                        )}
                      </div>
                    </label>

                    <label className="block">
                      <span className={labelCls}>认证字段</span>
                      <input
                        list="auth-header-options"
                        value={activeApi?.auth_header ?? draft.auth_header}
                        onChange={(e) => updateApi({ auth_header: e.target.value })}
                        placeholder="Authorization 或 x-api-key"
                        className={monoCls}
                      />
                      <datalist id="auth-header-options">
                        {AUTH_HEADERS.map((header) => (
                          <option key={header} value={header} />
                        ))}
                      </datalist>
                    </label>
                    <label className="block">
                      <span className={labelCls}>认证前缀</span>
                      <input
                        value={activeApi?.auth_prefix ?? draft.auth_prefix}
                        onChange={(e) => updateApi({ auth_prefix: e.target.value })}
                        placeholder="Authorization 通常填 Bearer （带空格）"
                        className={monoCls}
                      />
                    </label>

                    <label className="block md:col-span-2">
                      <span className={labelCls}>API Key</span>
                      <div className="flex items-center gap-2">
                        <input
                          type={showKey ? 'text' : 'password'}
                          value={draft.api_key}
                          onChange={(e) => updateDraft({ api_key: e.target.value })}
                          placeholder="sk-..."
                          className={monoCls}
                        />
                        <button
                          type="button"
                          onClick={() => setShowKey((v) => !v)}
                          className="shrink-0 rounded-lg bg-muted p-2.5 text-muted-foreground hover:text-primary"
                          title={showKey ? '隐藏密钥' : '显示密钥'}
                        >
                          {showKey ? <EyeOff className="h-4 w-4" /> : <Eye className="h-4 w-4" />}
                        </button>
                      </div>
                      <p className={hintCls}>密钥只保存在本机 {configPath}，不会离开这台电脑。</p>
                    </label>
                  </div>
                </Section>
              )}

              {activeTab === 'model' && (
                <Section
                  icon={<Brain className="h-5 w-5" />}
                  title="模型"
                  description="每个模型单独填写 ID、用途和模态类型；点「测试」测响应速度"
                >
                  <div className="space-y-3">
                    {draft.models.map((model, index) => {
                      const test = modelTestResults[index];
                      return (
                        <div
                          key={index}
                          className="rounded-lg border border-border/60 bg-background/40 p-3"
                        >
                          <div className="grid grid-cols-1 gap-3 md:grid-cols-[minmax(0,1fr)_120px_140px_auto]">
                            <label className="block">
                              <span className={labelCls}>模型 ID</span>
                              <input
                                value={model.id}
                                onChange={(e) =>
                                  updateModel(index, { id: e.target.value })
                                }
                                placeholder="例如：Deepseek4.1-flash1017-T"
                                className={monoCls}
                              />
                            </label>
                            <label className="block">
                              <span className={labelCls}>用途</span>
                              <select
                                value={model.tier === 'embedding' ? 'embedding' : 'chat'}
                                onChange={(e) => {
                                  const kind = e.target.value;
                                  updateModel(index, {
                                    tier: kind === 'embedding' ? 'embedding' : 'fast',
                                    kind: kind === 'embedding' ? 'embedding' : 'chat',
                                    modality:
                                      kind === 'embedding'
                                        ? 'embedding'
                                        : deriveModality(model) === 'embedding'
                                          ? 'text'
                                          : deriveModality(model),
                                  });
                                }}
                                className={inputCls}
                              >
                                <option value="chat">对话</option>
                                <option value="embedding">向量</option>
                              </select>
                            </label>
                            <label className="block">
                              <span className={labelCls}>API 格式</span>
                              <select
                                value={model.api ?? ''}
                                onChange={(e) => {
                                  const apiId = e.target.value;
                                  const api = draft.apis.find((item) => item.id === apiId);
                                  updateModel(index, {
                                    api: apiId,
                                    type: (api?.type ?? model.type) as ProviderModelApiType,
                                  });
                                }}
                                className={inputCls}
                              >
                                {draft.apis.map((api) => (
                                  <option key={api.id} value={api.id}>
                                    {api.label || api.id}
                                    {api.type === 'anthropic'
                                      ? '（Anthropic）'
                                      : api.type === 'openai'
                                        ? '（OpenAI）'
                                        : '（OpenAI 兼容）'}
                                  </option>
                                ))}
                              </select>
                            </label>
                            <div className="flex items-end gap-2">
                              <button
                                type="button"
                                onClick={() => void testModel(index)}
                                disabled={testingModel !== null || !model.id.trim()}
                                className="flex items-center gap-1.5 rounded-lg border border-border px-3 py-2 text-sm text-muted-foreground transition hover:border-primary/50 hover:text-primary disabled:cursor-not-allowed disabled:opacity-40"
                                title={
                                  model.id.trim()
                                    ? '测试这个模型的响应速度'
                                    : '先填写模型 ID'
                                }
                              >
                                {testingModel === index ? (
                                  <RefreshCw className="h-4 w-4 animate-spin" />
                                ) : (
                                  <FlaskConical className="h-4 w-4" />
                                )}
                                <span>{testingModel === index ? '测试中…' : '测试'}</span>
                              </button>
                              <button
                                type="button"
                                onClick={() => removeModel(index)}
                                disabled={draft.models.length <= 1}
                                className="rounded-lg border border-border px-3 py-2 text-sm text-muted-foreground transition hover:border-[#ff4757]/50 hover:text-[#ff4757] disabled:cursor-not-allowed disabled:opacity-40"
                                title="删除这个模型"
                              >
                                <Trash2 className="h-4 w-4" />
                              </button>
                            </div>
                          </div>
                          <div className="mt-3 flex flex-wrap items-end gap-5">
                            <label className="block">
                              <span className={labelCls}>模态类型</span>
                              <select
                                value={deriveModality(model)}
                                onChange={(e) =>
                                  changeModelModality(
                                    index,
                                    e.target.value as ModelModality
                                  )
                                }
                                className={inputCls}
                              >
                                {MODEL_MODALITIES.map((item) => (
                                  <option key={item.value} value={item.value}>
                                    {item.label}
                                  </option>
                                ))}
                              </select>
                            </label>
                            <label className="flex items-center gap-2 pb-2.5 text-sm text-foreground">
                              <span className="whitespace-nowrap">最大输出</span>
                              <input
                                type="number"
                                min={1}
                                value={model.max_tokens ?? ''}
                                onChange={(e) =>
                                  updateModel(index, {
                                    max_tokens: e.target.value
                                      ? Number(e.target.value)
                                      : undefined,
                                  })
                                }
                                className="w-24 rounded-lg border border-border bg-background px-2 py-1 text-sm text-foreground focus:border-primary focus:outline-none"
                                placeholder="默认"
                              />
                              <span className="text-xs text-muted-foreground">token</span>
                            </label>
                          </div>

                          {test && (
                            <div
                              className={`mt-3 rounded-lg border p-3 text-xs ${
                                test.ok
                                  ? 'border-[#00ff88]/50 bg-[#00ff88]/10'
                                  : 'border-[#ff4757]/50 bg-[#ff4757]/10'
                              }`}
                            >
                              <p className={test.ok ? 'text-[#00ff88]' : 'text-[#ff4757]'}>
                                {test.ok ? '连接成功' : '连接失败'}
                                {test.latencyMs != null
                                  ? ` · 响应 ${test.latencyMs} ms`
                                  : ''}
                                {test.status ? ` (HTTP ${test.status})` : ''}
                              </p>
                              {test.sample && (
                                <p className="mt-1 text-muted-foreground">
                                  返回：{test.sample}
                                </p>
                              )}
                              {test.error && (
                                <pre className="mt-1 max-h-24 overflow-auto whitespace-pre-wrap text-muted-foreground">
                                  {test.error}
                                </pre>
                              )}
                            </div>
                          )}
                        </div>
                      );
                    })}
                  </div>

                  <button
                    type="button"
                    onClick={addModel}
                    className="mt-4 flex items-center gap-2 rounded-lg border border-dashed border-border px-4 py-2 text-sm text-muted-foreground transition hover:border-primary/60 hover:text-primary"
                  >
                    <Plus className="h-4 w-4" />
                    增加模型
                  </button>
                  <p className={hintCls}>
                    模态类型决定模型能承担哪些操作：图像理解类操作（图片识别、界面定位、操作验证、
                    桌面任务督导）只能选择「多模态 / 图像（理解）/ 图像（理解+生成）」的模型；
                    向量模型不进对话调度。点每个模型的「测试」会发一次 ping，完成后显示响应耗时。
                    同一个供应商下的模型可以单独覆盖协议，例如天翼的 xing-vl2.0 要选「OpenAI 兼容」。
                    最大输出留空则使用全局上限，模型接口有更小限制时在这里填。
                  </p>
                </Section>
              )}



              {activeTab === 'scheduling' && (
                <Section
                  icon={<Zap className="h-5 w-5" />}
                  title="调度参数"
                  description="多个供应商同时可用时，Cortexia 按这些参数决定用哪个、并发多少"
                >
                  <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
                    <label className="block">
                      <span className={labelCls}>优先级</span>
                      <input
                        type="number"
                        min={0}
                        value={draft.priority}
                        onChange={(e) => updateDraft({ priority: Number(e.target.value) || 0 })}
                        className={inputCls}
                      />
                      <p className={hintCls}>数字越小越先被选中。</p>
                    </label>

                    <label className="block">
                      <span className={labelCls}>并行负载权重</span>
                      <input
                        type="number"
                        min={1}
                        value={draft.capacity}
                        onChange={(e) => updateDraft({ capacity: Number(e.target.value) || 1 })}
                        className={inputCls}
                      />
                      <p className={hintCls}>并发调度时占的份额，越大分到越多请求。</p>
                    </label>
                  </div>

                  <p className="mt-4 rounded-lg bg-muted/50 px-3 py-2 text-xs text-muted-foreground">
                    当前：优先级 {draft.priority} · 负载权重 {draft.capacity}
                    {' · '}模型 {draft.models.filter((model) => model.id.trim()).length} 个
                    {' · '}视觉能力{draft.supports_vision ? '已启用' : '未启用'}
                  </p>
                </Section>
              )}

              {activeTab === 'advanced' && (
                <Section
                  icon={<Code2 className="h-5 w-5" />}
                  title="配置 JSON"
                  description="这里是写入 llm_backends 的完整对象，可放表单没有覆盖的额外字段"
                >
                  <div className="mb-3 flex flex-wrap items-center justify-between gap-3">
                    <p className="text-xs text-muted-foreground">
                      改完点「应用 JSON」同步到表单，随后会自动保存。
                    </p>
                    <button
                      onClick={applyJson}
                      className="rounded-lg bg-muted px-3 py-1.5 text-sm text-muted-foreground transition-colors hover:bg-primary hover:text-primary-foreground"
                    >
                      应用 JSON
                    </button>
                  </div>
                  <textarea
                    value={jsonText}
                    onChange={(e) => setJsonText(e.target.value)}
                    rows={18}
                    spellCheck={false}
                    className="w-full resize-y rounded-lg border border-border bg-background px-4 py-3 font-mono text-xs text-foreground focus:border-primary focus:outline-none"
                  />
                </Section>
              )}

              <div className="neural-card no-hover !overflow-visible p-4">
                <div className="flex flex-wrap items-center gap-3">
                  {saveError && hasChanges && (
                    <button
                      onClick={() => void saveAll()}
                      disabled={saving}
                      className="flex items-center gap-2 rounded-lg border border-[#ff4757]/40 px-4 py-2.5 text-[#ff4757] transition-colors hover:bg-[#ff4757]/10 disabled:opacity-50"
                    >
                      <RefreshCw className="h-4 w-4" />
                      <span className="font-medium">重试保存</span>
                    </button>
                  )}

                  <span className="flex items-center gap-1.5 text-xs text-muted-foreground">
                    {saving ? (
                      <>
                        <RefreshCw className="h-3.5 w-3.5 animate-spin" />
                        正在自动保存…
                      </>
                    ) : saveError && hasChanges ? (
                      <span className="flex items-center gap-1.5 text-[#ff4757]">
                        <AlertTriangle className="h-3.5 w-3.5" />
                        自动保存失败，修改或点重试
                      </span>
                    ) : hasChanges ? (
                      <>
                        <Clock className="h-3.5 w-3.5" />
                        等待自动保存…
                      </>
                    ) : (
                      <>
                        <CheckCircle2 className="h-3.5 w-3.5 text-[#00ff88]" />
                        <span>
                          修改已自动保存{savedAt ? ` · ${savedAt}` : ''}
                        </span>
                      </>
                    )}
                  </span>
                </div>
              </div>
            </>
          )}
        </section>
      </div>
      )}

      {page === 'operations' && (
        <div className="mx-auto max-w-5xl">{operationsPanel}</div>
      )}
    </div>
  );
}