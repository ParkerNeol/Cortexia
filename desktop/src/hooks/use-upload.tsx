'use client';

import { useCallback, useRef, useState } from 'react';

export interface UploadedFile {
  name: string;
  path: string;
  size: number;
}

/** multipart 上传到指定接口；返回落盘的文件列表 */
export function useUpload(endpoint: string) {
  const [uploading, setUploading] = useState(false);
  const inputRef = useRef<HTMLInputElement | null>(null);
  const resolveRef = useRef<((files: File[]) => void) | null>(null);

  const pick = useCallback(
    (accept: string, multiple = true) =>
      new Promise<File[]>((resolve) => {
        const input = inputRef.current;
        if (!input) return resolve([]);
        input.accept = accept;
        input.multiple = multiple;
        input.value = '';
        resolveRef.current = resolve;
        input.click();
      }),
    []
  );

  const upload = useCallback(
    async (files: File[]): Promise<UploadedFile[]> => {
      if (files.length === 0) return [];
      setUploading(true);
      try {
        const form = new FormData();
        for (const file of files) form.append('file', file, file.name);
        const res = await fetch(endpoint, { method: 'POST', body: form });
        const json = (await res.json()) as { files?: UploadedFile[]; error?: string };
        if (!res.ok) throw new Error(json.error ?? `上传失败 (${res.status})`);
        return json.files ?? [];
      } finally {
        setUploading(false);
      }
    },
    [endpoint]
  );

  /** 选文件并上传，一步到位 */
  const pickAndUpload = useCallback(
    async (accept: string, multiple = true) => {
      const files = await pick(accept, multiple);
      return upload(files);
    },
    [pick, upload]
  );

  const input = (
    <input
      ref={inputRef}
      type="file"
      className="hidden"
      onChange={(e) => {
        const files = Array.from(e.target.files ?? []);
        // 先清空再回调：用户取消选择时不会残留旧的文件列表
        e.target.value = '';
        const resolve = resolveRef.current;
        resolveRef.current = null;
        resolve?.(files);
      }}
    />
  );

  return { uploading, pick, upload, pickAndUpload, input };
}
