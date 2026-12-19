// 供应商模型目录的纯数据逻辑。
// 这个文件不能引入 node:fs / node:path 等 Node 模块：设置页是客户端组件，
// 会同时打包进浏览器侧；Node 相关逻辑留在 cortexia.ts。

export interface ProviderModelMap {
  fast?: string;
  capable?: string;
  primary?: string;
  default?: string;
  [key: string]: string | undefined;
}

export type ProviderModelApiType =
  | ''
  | 'openai'
  | 'openai_compat'
  | 'anthropic';

export interface ProviderModel {
  id: string;
  tier: 'fast' | 'capable' | 'embedding';
  supports_image: boolean;
  multimodal: boolean;
  /** 空字符串表示跟随供应商的 API 格式（旧字段，仅作兼容） */
  type: ProviderModelApiType;
  /** 选用的 API 格式 id，对应 provider.apis[].id */
  api?: string;
  /** chat 或 embedding；embedding 模型不进聊天 failover */
  kind?: 'chat' | 'embedding';
  /** 留空表示使用全局 LLM_MAX_TOKENS */
  max_tokens?: number;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

export function normalizeProviderModels(
  raw: Record<string, unknown>,
  defaultTier: 'fast' | 'capable',
  supportsVision: boolean
): ProviderModel[] {
  const models: ProviderModel[] = [];
  const seen = new Set<string>();
  const add = (
    id: unknown,
    tier: unknown,
    supports: boolean,
    multimodal: boolean,
    apiType: unknown = '',
    maxTokens: unknown = 0,
    api: unknown = '',
    kind: unknown = 'chat'
  ) => {
    const modelId = typeof id === 'string' ? id.trim() : '';
    if (!modelId || seen.has(modelId)) return;
    seen.add(modelId);
    const type: ProviderModelApiType =
      apiType === 'anthropic' ||
      apiType === 'openai' ||
      apiType === 'openai_compat'
        ? apiType
        : '';
    const parsedMax =
      typeof maxTokens === 'number' ? maxTokens : Number(maxTokens);
    const modelKind = kind === 'embedding' || tier === 'embedding' ? 'embedding' : 'chat';
    const modelTier =
      modelKind === 'embedding'
        ? 'embedding'
        : tier === 'capable'
          ? 'capable'
          : 'fast';
    models.push({
      id: modelId,
      tier: modelTier,
      supports_image: supports,
      multimodal,
      type,
      api: typeof api === 'string' ? api.trim() : '',
      kind: modelKind,
      max_tokens:
        Number.isFinite(parsedMax) && parsedMax > 0
          ? Math.floor(parsedMax)
          : undefined,
    });
  };

  if (Array.isArray(raw.models)) {
    for (const item of raw.models) {
      if (!isRecord(item)) continue;
      const supports =
        item.supports_image === true || item.supports_vision === true;
      add(
        item.id ?? item.model,
        item.tier,
        supports,
        item.multimodal === true || supports,
        item.type ?? item.api_type,
        item.max_tokens,
        item.api ?? item.api_id,
        item.kind
      );
    }
  }

  if (models.length === 0) {
    const mm = isRecord(raw.model_map) ? raw.model_map : {};
    add(raw.model, defaultTier, supportsVision, supportsVision);
    for (const tier of ['fast', 'capable'] as const) {
      add(mm[tier], tier, supportsVision, supportsVision);
    }
    add(mm.primary, defaultTier, supportsVision, supportsVision);
  }

  if (models.length === 0) {
    models.push({
      id: '',
      tier: defaultTier,
      supports_image: false,
      multimodal: false,
      type: '',
    });
  }
  return models;
}

export function modelsToLegacy(
  models: ProviderModel[],
  defaultTier: 'fast' | 'capable'
): {
  model: string;
  model_map: ProviderModelMap;
  supports_vision: boolean;
  tier: 'fast' | 'capable';
} {
  const filled = models.filter(
    (model) => model.id.trim() && (model.kind ?? 'chat') !== 'embedding'
  );
  const fast = filled.find((model) => model.tier === 'fast');
  const capable = filled.find((model) => model.tier === 'capable');
  const primary = capable ?? filled[0];
  const modelMap: ProviderModelMap = {};
  if (fast) modelMap.fast = fast.id.trim();
  if (capable) modelMap.capable = capable.id.trim();
  if (primary) modelMap.primary = primary.id.trim();
  return {
    model: primary?.id.trim() ?? '',
    model_map: modelMap,
    supports_vision: filled.some((model) => model.supports_image),
    tier: primary?.tier === 'capable' ? 'capable' : defaultTier,
  };
}
