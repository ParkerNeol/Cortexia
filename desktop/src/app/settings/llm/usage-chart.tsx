'use client';

import { useMemo, useRef, useState, type MouseEvent } from 'react';

export interface UsageRow {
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

// 深色卡片上的分类色，已对 #2a2f42 校验通过相邻对 CVD / 对比度
const SERIES_COLORS = [
  '#338ced',
  '#e76624',
  '#00a888',
  '#d28e05',
  '#e24d8b',
  '#0aac23',
  '#9887ef',
  '#eb6263',
] as const;
const OTHER_COLOR = '#94a3b8';

// 颜色跟着模型走：时间范围变化时，已有模型不换色
const SERIES_SLOT = new Map<string, number>();

function colorFor(label: string, isOther: boolean): string {
  if (isOther) return OTHER_COLOR;
  let slot = SERIES_SLOT.get(label);
  if (slot === undefined) {
    slot = SERIES_SLOT.size;
    SERIES_SLOT.set(label, slot);
  }
  return SERIES_COLORS[slot] ?? OTHER_COLOR;
}

function formatCount(value: number): string {
  return value.toLocaleString('zh-CN');
}

function formatCompact(value: number): string {
  if (value >= 1_000_000) {
    return `${(value / 1_000_000).toFixed(value >= 10_000_000 ? 0 : 1)}M`;
  }
  if (value >= 1_000) {
    return `${(value / 1_000).toFixed(value >= 10_000 ? 0 : 1)}K`;
  }
  return String(Math.round(value));
}

function niceCeil(value: number): number {
  if (!Number.isFinite(value) || value <= 0) return 1;
  const power = 10 ** Math.floor(Math.log10(value));
  const scaled = value / power;
  const step = [1, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10].find((n) => scaled <= n) ?? 10;
  return step * power;
}

interface Series {
  label: string;
  color: string;
  total: number;
  isOther: boolean;
  tokens: Map<string, number>;
  prompt: Map<string, number>;
  completion: Map<string, number>;
  calls: Map<string, number>;
}

export function TokenUsageChart({
  rows,
  days = 0,
}: {
  rows: UsageRow[];
  days?: number;
}) {
  const wrapRef = useRef<HTMLDivElement>(null);
  const [tip, setTip] = useState<{
    x: number;
    y: number;
    title: string;
    lines: string[];
  } | null>(null);

  const { dates, series, dailyTotals, maxTick } = useMemo(() => {
    const observed = [...new Set(rows.map((row) => row.date))].sort();
    const dates = (() => {
      if (days <= 0) return observed;
      const today = new Date();
      const list: string[] = [];
      for (let offset = days - 1; offset >= 0; offset -= 1) {
        const day = new Date(
          today.getFullYear(),
          today.getMonth(),
          today.getDate() - offset
        );
        list.push(
          `${day.getFullYear()}-${String(day.getMonth() + 1).padStart(2, '0')}-${String(
            day.getDate()
          ).padStart(2, '0')}`
        );
      }
      return list;
    })();
    const bySeries = new Map<string, Series>();
    for (const row of rows) {
      const label = (row.model || row.backend || '未知').trim() || '未知';
      let entry = bySeries.get(label);
      if (!entry) {
        entry = {
          label,
          color: '',
          total: 0,
          isOther: false,
          tokens: new Map(),
          prompt: new Map(),
          completion: new Map(),
          calls: new Map(),
        };
        bySeries.set(label, entry);
      }
      entry.total += row.totalTokens;
      entry.tokens.set(row.date, (entry.tokens.get(row.date) ?? 0) + row.totalTokens);
      entry.prompt.set(row.date, (entry.prompt.get(row.date) ?? 0) + row.promptTokens);
      entry.completion.set(
        row.date,
        (entry.completion.get(row.date) ?? 0) + row.completionTokens
      );
      entry.calls.set(row.date, (entry.calls.get(row.date) ?? 0) + row.calls);
    }

    let ordered = [...bySeries.values()].sort((a, b) =>
      a.label.localeCompare(b.label, 'zh-CN')
    );
    if (ordered.length > SERIES_COLORS.length) {
      const head = ordered.slice(0, SERIES_COLORS.length - 1);
      const rest = ordered.slice(SERIES_COLORS.length - 1);
      const other: Series = {
        label: '其他',
        color: OTHER_COLOR,
        total: 0,
        isOther: true,
        tokens: new Map(),
        prompt: new Map(),
        completion: new Map(),
        calls: new Map(),
      };
      for (const item of rest) {
        other.total += item.total;
        for (const [date, value] of item.tokens) {
          other.tokens.set(date, (other.tokens.get(date) ?? 0) + value);
        }
        for (const [date, value] of item.prompt) {
          other.prompt.set(date, (other.prompt.get(date) ?? 0) + value);
        }
        for (const [date, value] of item.completion) {
          other.completion.set(date, (other.completion.get(date) ?? 0) + value);
        }
        for (const [date, value] of item.calls) {
          other.calls.set(date, (other.calls.get(date) ?? 0) + value);
        }
      }
      ordered = [...head, other];
    }
    ordered = ordered.map((item) => ({
      ...item,
      color: colorFor(item.label, item.isOther),
    }));

    const dailyTotals = new Map<string, number>();
    for (const date of dates) {
      dailyTotals.set(
        date,
        ordered.reduce((sum, item) => sum + (item.tokens.get(date) ?? 0), 0)
      );
    }
    const maxRaw = Math.max(1, ...dates.map((date) => dailyTotals.get(date) ?? 0));
    return { dates, series: ordered, dailyTotals, maxTick: niceCeil(maxRaw) };
  }, [rows, days]);

  if (!rows.length) return null;

  function showTip(event: MouseEvent, date: string, item: Series, tokens: number) {
    const wrap = wrapRef.current;
    if (!wrap) return;
    const rect = wrap.getBoundingClientRect();
    const x = event.clientX - rect.left;
    const y = event.clientY - rect.top;
    setTip({
      x: Math.min(x + 12, Math.max(8, wrap.clientWidth - 190)),
      y: Math.max(76, y - 12),
      title: `${item.label} · ${date}`,
      lines: [
        `合计 ${formatCount(tokens)} tokens`,
        `输入 ${formatCount(item.prompt.get(date) ?? 0)} · 输出 ${formatCount(item.completion.get(date) ?? 0)}`,
        `调用 ${formatCount(item.calls.get(date) ?? 0)} 次`,
      ],
    });
  }

  return (
    <div ref={wrapRef} className="relative mb-5" onMouseLeave={() => setTip(null)}>
      <div className="mb-3 flex flex-wrap items-center gap-x-4 gap-y-2">
        {series.map((item) => (
          <span
            key={item.label}
            className="flex items-center gap-1.5 text-[11px] text-muted-foreground"
          >
            <span
              className="h-2.5 w-2.5 rounded-[2px]"
              style={{ background: item.color }}
            />
            {item.label}
          </span>
        ))}
      </div>

      <div className="flex gap-3">
        <div className="flex h-[200px] w-12 shrink-0 flex-col justify-between text-right font-mono text-[10px] text-muted-foreground">
          <span>{formatCompact(maxTick)}</span>
          <span>{formatCompact(maxTick / 2)}</span>
          <span>0</span>
        </div>
        <div className="min-w-0 flex-1">
          <div className="overflow-x-auto">
            <div style={{ minWidth: dates.length * 34 }}>
              <div className="relative h-[200px]">
                <div className="pointer-events-none absolute inset-0 flex flex-col justify-between">
                  <span className="block border-t border-white/10" />
                  <span className="block border-t border-white/10" />
                  <span className="block border-t border-white/10" />
                </div>
                <div className="absolute inset-0 flex items-end gap-1.5 px-1">
                  {dates.map((date) => {
                    const total = dailyTotals.get(date) ?? 0;
                    const segments = series
                      .map((item) => ({ item, tokens: item.tokens.get(date) ?? 0 }))
                      .filter((segment) => segment.tokens > 0);
                    return (
                      <div
                        key={date}
                        className="flex min-w-[28px] flex-1 items-end justify-center"
                        style={{ height: '100%' }}
                      >
                        <div
                          className="flex w-full flex-col-reverse items-center gap-[2px]"
                          style={{
                            height: `${(total / maxTick) * 100}%`,
                            maxWidth: 24,
                          }}
                        >
                          {segments.map((segment, index) => (
                            <div
                              key={segment.item.label}
                              onMouseMove={(event) =>
                                showTip(event, date, segment.item, segment.tokens)
                              }
                              className="min-h-[2px] w-[22px] cursor-default"
                              style={{
                                flexGrow: segment.tokens,
                                flexBasis: 0,
                                background: segment.item.color,
                                borderRadius:
                                  index === segments.length - 1
                                    ? '4px 4px 0 0'
                                    : 0,
                              }}
                            />
                          ))}
                        </div>
                      </div>
                    );
                  })}
                </div>
              </div>
              <div className="mt-1.5 flex gap-1.5 px-1">
                {dates.map((date) => (
                  <div
                    key={date}
                    className="min-w-[28px] flex-1 text-center font-mono text-[10px] text-muted-foreground"
                  >
                    {date.slice(5)}
                  </div>
                ))}
              </div>
            </div>
          </div>
        </div>
      </div>

      {tip && (
        <div
          className="pointer-events-none absolute z-20 w-[180px] rounded-lg border border-border bg-popover/95 p-2.5 text-xs shadow-xl backdrop-blur"
          style={{ left: tip.x, top: tip.y, transform: 'translateY(-100%)' }}
        >
          <p className="mb-1 font-medium text-foreground">{tip.title}</p>
          {tip.lines.map((line) => (
            <p key={line} className="font-mono text-[11px] text-muted-foreground">
              {line}
            </p>
          ))}
        </div>
      )}
    </div>
  );
}
