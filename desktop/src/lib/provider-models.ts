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

export type ModelModality =
  | 'multimodal'
  | 'text'
  | 'image_understand'
  | 'image_generate'
  | 'image_both'
  | 'decision'
  | 'embedding';

export const MODEL_MODALITIES: { value: ModelModality; label: string }[] = [
  { value: 'multimodal', label: '多模态' },
  { value: 'text', label: '纯文本' },
  { value: 'image_understand', label: '图像（理解）' },
  { value: 'image_generate', label: '图像（生成）' },
  { value: 'image_both', label: '图像（理解+生成）' },
  { value: 'decision', label: '决策' },
  { value: 'embedding', label: '向量' },
];

export function modalityLabel(value: string | undefined): string {
  return MODEL_MODALITIES.find((item) => item.value === value)?.label ?? '';
}

export function modalitySupports(modality: string | undefined, requirement: string | undefined): boolean {
  const req = (requirement ?? '').trim().toLowerCase();
  if (!req) return true;
  const mod = modality || 'text';
  if (req === 'chat') return mod !== 'embedding';
  if (req === 'vision') {
    return mod === 'multimodal' || mod === 'image_understand' || mod === 'image_both';
  }
  if (req === 'embedding') return mod === 'embedding';
  return true;
}

export interface ProviderModel {
  id: string;
  tier: 'fast' | 'capable' | 'embedding';
  supports_image: boolean;
  multimodal: boolean;
  /** 模型模态：多模态/纯文本/图像理解/图像生成/图像理解+生成/决策/向量 */
  modality?: ModelModality;
  /** 空字符串表示跟随供应商的 API 格式（旧字段，仅作兼容） */
  type: ProviderModelApiType;
  /** 选用的 API 格式 id，对应 provider.apis[].id */
  api?: string;
  /** chat 或 embedding；embedding 模型不进聊天 failover */
  kind?: 'chat' | 'embedding';
  /** 留空表示使用全局 LLM_MAX_TOKENS */
  max_tokens?: number;
}

export function deriveModality(model: {
  modality?: unknown;
  kind?: unknown;
  tier?: unknown;
  supports_image?: unknown;
  multimodal?: unknown;
}): ModelModality {
  const explicit = typeof model.modality === 'string' ? model.modality : '';
  if (MODEL_MODALITIES.some((item) => item.value === explicit)) {
    return explicit as ModelModality;
  }
  if (model.kind === 'embedding' || model.tier === 'embedding') return 'embedding';
  if (model.supports_image === true || model.multimodal === true) return 'multimodal';
  return 'text';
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
    kind: unknown = 'chat',
    modality: unknown = ''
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
    const modelModality = deriveModality({
      modality,
      kind: modelKind,
      tier: modelTier,
      supports_image: supports,
      multimodal,
    });
    models.push({
      id: modelId,
      tier: modelTier,
      supports_image: supports,
      multimodal,
      modality: modelModality,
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
        item.kind,
        item.modality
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
      modality: 'text',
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
