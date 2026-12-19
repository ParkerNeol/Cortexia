'use client';

import { useCallback, useEffect, useRef, useState } from 'react';
import { JobPanel } from '@/components/extraction-panel';
import type { ExtractionJob } from '@/components/extraction-panel';

/** 轮询知识摄入任务；有任务刚结束就回调 onFinished 让页面刷新知识列表 */
export function useIngestJobs(onFinished: (job: ExtractionJob) => void) {
  const [jobs, setJobs] = useState<ExtractionJob[]>([]);
  const finishedRef = useRef(onFinished);
  const doneSeen = useRef<Set<string>>(new Set());

  useEffect(() => {
    finishedRef.current = onFinished;
  }, [onFinished]);

  const refresh = useCallback(async () => {
    try {
      const res = await fetch('/api/sessions/extract', { cache: 'no-store' });
      if (!res.ok) return;
      const json = (await res.json()) as { jobs?: ExtractionJob[] };
      const next = (json.jobs ?? []).filter((j) => j.kind === 'knowledge');
      for (const job of next) {
        if (job.status === 'running' || doneSeen.current.has(job.id)) continue;
        doneSeen.current.add(job.id);
        finishedRef.current(job);
      }
      setJobs(next);
    } catch {
      // 下次轮询再来
    }
  }, []);

  const running = jobs.some((j) => j.status === 'running');

  useEffect(() => {
    void refresh();
  }, [refresh]);

  useEffect(() => {
    if (!running) return;
    const timer = setInterval(() => void refresh(), 1500);
    return () => clearInterval(timer);
  }, [running, refresh]);

  const start = useCallback(async (input: { path: string; backend?: string }) => {
    const res = await fetch('/api/knowledge/ingest', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(input),
    });
    const json = (await res.json()) as ExtractionJob & { error?: string };
    if (!res.ok) throw new Error(json.error ?? `启动摄入失败 (${res.status})`);
    setJobs((prev) => [json, ...prev.filter((j) => j.id !== json.id)]);
    return json;
  }, []);

  const dismiss = useCallback(async (id: string) => {
    try {
      await fetch('/api/sessions/extract', {
        method: 'DELETE',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ id }),
      });
      setJobs((prev) => prev.filter((j) => j.id !== id));
    } catch {
      // 忽略
    }
  }, []);

  return { jobs, refresh, start, dismiss };
}

export function IngestJobs({ jobs, onDismiss }: { jobs: ExtractionJob[]; onDismiss: (id: string) => void }) {
  if (jobs.length === 0) return null;
  return (
    <div className="mb-6 space-y-3">
      {jobs.map((job) => (
        <JobPanel key={job.id} job={job} onDismiss={onDismiss} />
      ))}
    </div>
  );
}
