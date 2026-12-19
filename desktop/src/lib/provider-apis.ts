// 供应商多 API 格式的纯数据逻辑。
// 不能在浏览器侧引入 Node 模块：这里只做结构规范化与解析。

export type ProviderApiFormat = 'openai' | 'openai_compat' | 'anthropic';

export interface ProviderApi {
  /** 稳定标识，模型通过它选择 API 格式 */
  id: string;
  label: string;
  type: ProviderApiFormat;
  endpoint: string;
  auth_header: string;
  auth_prefix: string;
}

export const API_FORMATS: { value: ProviderApiFormat; label: string }[] = [
  { value: 'openai_compat', label: 'OpenAI 兼容' },
  { value: 'openai', label: 'OpenAI 官方' },
  { value: 'anthropic', label: 'Anthropic' },
];

export const AUTH_HEADERS = ['Authorization', 'x-api-key', 'api-key'];

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function asString(value: unknown, fallback = ''): string {
  return typeof value === 'string' ? value : fallback;
}

export function normApiType(value: unknown): ProviderApiFormat {
  return value === 'anthropic' || value === 'openai' || value === 'openai_compat'
    ? value
    : 'openai_compat';
}

function authDefaults(apiType: ProviderApiFormat): [string, string] {
  return apiType === 'anthropic'
    ? ['x-api-key', '']
    : ['Authorization', 'Bearer '];
}

/**
 * 规范化供应商的 API 格式列表。
 * 旧配置没有 apis 字段时，用 endpoint/type/auth 合成一条 id=default 的。
 */
export function normalizeApis(raw: Record<string, unknown>): ProviderApi[] {
  const out: ProviderApi[] = [];
  const seen = new Set<string>();
  if (Array.isArray(raw.apis)) {
    raw.apis.forEach((item, index) => {
      if (!isRecord(item)) return;
      const endpoint = asString(item.endpoint ?? item.url).trim();
      if (!endpoint) return;
      const type = normApiType(item.type ?? raw.type);
      let id = asString(item.id ?? item.name, `api${index + 1}`).trim() || `api${index + 1}`;
      if (seen.has(id)) id = `${id}-${index + 1}`;
      seen.add(id);
      const defaultHeader = authDefaults(type)[0];
      const header = asString(item.auth_header, defaultHeader).trim() || defaultHeader;
      const prefix =
        'auth_prefix' in item
          ? asString(item.auth_prefix)
          : header.toLowerCase() === 'authorization'
            ? 'Bearer '
            : '';
      out.push({
        id,
        label: asString(item.label ?? item.note),
        type,
        endpoint,
        auth_header: header,
        auth_prefix: prefix,
      });
    });
  }
  if (out.length > 0) return out;

  const endpoint = asString(raw.endpoint).trim();
  if (!endpoint) return [];
  const type = normApiType(raw.type);
  const [defaultHeader] = authDefaults(type);
  const header = asString(raw.auth_header, defaultHeader).trim() || defaultHeader;
  const prefix =
    'auth_prefix' in raw
      ? asString(raw.auth_prefix)
      : header.toLowerCase() === 'authorization'
        ? 'Bearer '
        : '';
  return [{ id: 'default', label: '默认', type, endpoint, auth_header: header, auth_prefix: prefix }];
}

/** 按模型的 api 字段找 API 格式；找不到退回第一条。 */
export function resolveApi(
  apis: ProviderApi[],
  apiId?: string
): ProviderApi | undefined {
  if (apis.length === 0) return undefined;
  const wanted = (apiId ?? '').trim();
  if (wanted) {
    const hit = apis.find((api) => api.id === wanted);
    if (hit) return hit;
  }
  return apis[0];
}

/** 保证每个模型都指向存在的 API 格式，缺失的补成第一条。 */
export function ensureModelApis<T extends { api?: string }>(models: T[], apis: ProviderApi[]): T[] {
  if (apis.length === 0) return models;
  const ids = new Set(apis.map((api) => api.id));
  return models.map((model) =>
    model.api && ids.has(model.api) ? model : { ...model, api: apis[0].id }
  );
}
