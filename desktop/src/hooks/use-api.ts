'use client';

import { useCallback, useEffect, useState } from 'react';

export function useApi<T>(url: string) {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);

  const reload = useCallback(async () => {
    setLoading(true);
    try {
      const res = await fetch(url, { cache: 'no-store' });
      const json: unknown = await res.json();
      if (!res.ok) {
        const message =
          typeof json === 'object' && json && 'error' in json
            ? String((json as { error: unknown }).error)
            : `请求失败 (${res.status})`;
        throw new Error(message);
      }
      setData(json as T);
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setLoading(false);
    }
  }, [url]);

  useEffect(() => {
    void reload();
  }, [reload]);

  return { data, error, loading, reload };
}
