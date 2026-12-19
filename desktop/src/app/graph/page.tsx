'use client';

import {
  Network,
  Zap,
  Eye,
  Plus,
  RefreshCw,
  Clock,
  Layers,
  Crosshair,
  Cloud,
  SlidersHorizontal,
  ChevronDown,
  ChevronRight,
  Settings2,
  PanelRightClose,
  PanelRightOpen,
} from 'lucide-react';
import { useEffect, useMemo, useState } from 'react';
import { useApi } from '@/hooks/use-api';
import { DIMENSIONS, DOMAIN_ORDER, type ChainData } from '@/lib/chain-types';
import {
  buildPartitionLayout,
  buildTimelineLayout,
  CROSS_GRAVITY_COLOR,
  DOMAIN_COLORS,
  DIMENSION_COLORS,
  GRAVITY_COLOR,
  TAIL_COLOR,
  type GraphLayout,
  type LayoutOptions,
  type LayoutMode,
  type NodePos,
} from './graph-layout';
import { buildCloudLayout, SESSION_CLOUD, type CloudLayout } from './graph-cloud';
import { DEFAULT_PHYSICS, type PhysicsParams } from './graph-physics';
import { CloudGraphView } from './graph-view';
import { CloudCanvasView } from './graph-canvas-view';

/** 边分层：H→T 边与引力边各自独立开关 */
interface EdgeLayers {
  headTail: boolean;
  gravity: boolean;
  crossGravity: boolean;
  pulse: boolean;
}

/** 分区依据：维度 / 学科领域 / 云团 */
type PartitionBy = 'dimension' | 'domain' | 'cloud';

const ALL_DIMENSIONS = new Set(Object.keys(DIMENSIONS));

function Toggle({
  active,
  onClick,
  children,
}: {
  active: boolean;
  onClick: () => void;
  children: React.ReactNode;
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      className={`px-3 py-1.5 rounded-lg text-xs font-medium transition-all border ${
        active
          ? 'bg-primary/15 border-primary text-primary'
          : 'bg-transparent border-border text-muted-foreground hover:text-foreground'
      }`}
    >
      {children}
    </button>
  );
}

function ParamSlider({
  label,
  value,
  min,
  max,
  step,
  onChange,
}: {
  label: string;
  value: number;
  min: number;
  max: number;
  step: number;
  onChange: (value: number) => void;
}) {
  return (
    <label className="flex items-center gap-2 text-xs text-muted-foreground">
      <span className="w-20 shrink-0">{label}</span>
      <input
        type="range"
        min={min}
        max={max}
        step={step}
        value={value}
        onChange={(e) => onChange(Number(e.target.value))}
        className="flex-1 accent-[var(--primary)]"
      />
      <span className="w-10 text-right tabular-nums text-foreground">{value.toFixed(2)}</span>
    </label>
  );
}

export default function GraphPage() {
  const { data, error, loading, reload } = useApi<ChainData>('/api/chain?full=1');
  const [selected, setSelected] = useState<string | null>(null);
  const [hovered, setHovered] = useState<string | null>(null);
  const [form, setForm] = useState({ title: '', keywords: '', summary: '' });
  const [saving, setSaving] = useState(false);
  const [message, setMessage] = useState<string | null>(null);

  const [mode, setMode] = useState<LayoutMode>('partition');
  const [partitionBy, setPartitionBy] = useState<PartitionBy>('cloud');
  /** 渲染器：Canvas 能画全量节点，SVG 保留作回退 */
  const [renderer, setRenderer] = useState<'canvas' | 'svg'>('canvas');
  const [visibleDimensions, setVisibleDimensions] = useState<Set<string>>(new Set(ALL_DIMENSIONS));
  const [visibleDomains, setVisibleDomains] = useState<Set<string>>(new Set());
  const [visibleClouds, setVisibleClouds] = useState<Set<string>>(new Set());
  const [layers, setLayers] = useState<EdgeLayers>({
    headTail: true,
    gravity: false,
    crossGravity: true,
    pulse: true,
  });
  const [showLabels, setShowLabels] = useState(false);
  /** 簇重心标签：云团名 + 成员数，默认开 */
  const [showClusters, setShowClusters] = useState(true);
  const [showHeads, setShowHeads] = useState(true);
  const [showTails, setShowTails] = useState(true);
  const [physics, setPhysics] = useState<PhysicsParams>(DEFAULT_PHYSICS);
  const [physicsRunning, setPhysicsRunning] = useState(true);
  const [showPhysicsPanel, setShowPhysicsPanel] = useState(false);

  // 区域折叠：默认只留图谱，其它面板收起
  const [openSettings, setOpenSettings] = useState(false);
  const [openDetail, setOpenDetail] = useState(false);
  const [openStats, setOpenStats] = useState(false);
  const [openAdd, setOpenAdd] = useState(false);

  const layoutOptions: LayoutOptions = useMemo(
    () => ({
      partitionBy: partitionBy === 'cloud' ? 'domain' : partitionBy,
      visibleDimensions,
      visibleDomains,
      maxHeads: renderer === 'canvas' ? 4000 : 420,
      maxTails: renderer === 'canvas' ? 4000 : 420,
    }),
    [partitionBy, visibleDimensions, visibleDomains, renderer]
  );

  /** 云团视图的节点预算：Canvas 全量，SVG 截断 */
  const cloudBudget = useMemo(
    () =>
      renderer === 'canvas'
        ? { maxHeads: 4000, maxTails: 4000 }
        : { maxHeads: 420, maxTails: 420 },
    [renderer]
  );

  const layout: GraphLayout | CloudLayout = useMemo(() => {
    if (!data) {
      return { width: 1400, height: 760, nodes: [], nodeMap: new Map(), boxes: [] };
    }
    if (partitionBy === 'cloud') {
      return buildCloudLayout(data, {
        visibleDimensions,
        visibleClouds,
        maxHeads: cloudBudget.maxHeads,
        maxTails: cloudBudget.maxTails,
        coreBoost: physics.coreBoost,
      });
    }
    return mode === 'timeline'
      ? buildTimelineLayout(data, layoutOptions)
      : buildPartitionLayout(data, layoutOptions);
  }, [data, mode, layoutOptions, partitionBy, visibleDimensions, visibleClouds, physics.coreBoost, cloudBudget]);

  const isCloud = partitionBy === 'cloud';

  /** 云团列表：按领域分组，供筛选面板用 */
  const cloudGroups = useMemo(() => {
    if (!data) return [] as { domain: string; clouds: { key: string; notes: number; cores: number }[] }[];
    const groups = new Map<string, { key: string; notes: number; cores: number }[]>();
    for (const [key, info] of Object.entries(data.clouds)) {
      const list = groups.get(info.domain) ?? [];
      list.push({ key, notes: info.notes, cores: info.cores });
      groups.set(info.domain, list);
    }
    // 会话云团单独一组
    const sessionTails = data.tails.filter((t) => !t.folder).length;
    if (sessionTails > 0) {
      groups.set('会话', [{ key: SESSION_CLOUD, notes: sessionTails, cores: 0 }]);
    }
    const order = [...DOMAIN_ORDER, '会话'];
    return [...groups.entries()]
      .sort((a, b) => {
        const ia = order.indexOf(a[0]);
        const ib = order.indexOf(b[0]);
        return (ia === -1 ? 99 : ia) - (ib === -1 ? 99 : ib);
      })
      .map(([domain, clouds]) => ({
        domain,
        clouds: clouds.sort((a, b) => b.notes - a.notes),
      }));
  }, [data]);

  const selectedNode = selected ? layout.nodeMap.get(selected) : undefined;

  /** 选中/悬停节点的邻居集合，用来高亮边 */
  const focus = useMemo(() => {
    const id = hovered ?? selected;
    if (!id || !data) return null;
    const neighbors = new Set<string>([id]);
    for (const e of data.edges) {
      if (e.headId === id) neighbors.add(e.tailId);
      if (e.tailId === id) neighbors.add(e.headId);
    }
    for (const g of data.gravity) {
      if (g.aId === id) neighbors.add(g.bId);
      if (g.bId === id) neighbors.add(g.aId);
    }
    return neighbors;
  }, [hovered, selected, data]);

  const related = useMemo(() => {
    if (!data || !selectedNode) {
      return { titles: [] as string[], gravity: [] as string[], cross: [] as string[] };
    }
    if (selectedNode.type === 'tail') {
      const tail = data.tails.find((t) => t.id === selectedNode.id);
      const g = data.gravity.filter(
        (x) => x.aId === selectedNode.id || x.bId === selectedNode.id
      );
      const crossIds = new Set(
        data.crossGravity
          .filter((x) => x.aId === selectedNode.id || x.bId === selectedNode.id)
          .map((x) => (x.aId === selectedNode.id ? x.bId : x.aId))
      );
      return {
        titles: tail?.headKeywords ?? [],
        gravity: g.map((x) => {
          const other = x.aId === selectedNode.id ? x.bTitle : x.aTitle;
          return `${other} (引力 ${x.weight})`;
        }),
        cross: g
          .filter((x) => crossIds.has(x.aId === selectedNode.id ? x.bId : x.aId))
          .map((x) => (x.aId === selectedNode.id ? x.bTitle : x.aTitle)),
      };
    }
    const head = data.heads.find((h) => h.id === selectedNode.id);
    const titles = (head?.tailIds ?? [])
      .map((tid) => data.tails.find((t) => t.id === tid)?.title ?? tid)
      .filter(Boolean);
    const linked = new Set(head?.tailIds ?? []);
    const extra = data.heads
      .filter((h) => h.id !== selectedNode.id && h.tailIds.some((tid) => linked.has(tid)))
      .map((h) => h.keyword);
    return { titles, gravity: extra, cross: [] };
  }, [data, selectedNode]);

  const selectedTail = useMemo(
    () =>
      data && selectedNode?.type === 'tail'
        ? data.tails.find((t) => t.id === selectedNode.id)
        : undefined,
    [data, selectedNode]
  );

  function toggleDimension(key: string) {
    setVisibleDimensions((prev) => {
      const next = new Set(prev);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next.size === 0 ? new Set(ALL_DIMENSIONS) : next;
    });
  }

  function toggleDomain(key: string) {
    setVisibleDomains((prev) => {
      const next = new Set(prev);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  }

  function toggleCloud(key: string) {
    setVisibleClouds((prev) => {
      const next = new Set(prev);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  }

  function toggleCloudGroup(keys: string[]) {
    setVisibleClouds((prev) => {
      const allOn = keys.every((k) => prev.has(k));
      const next = new Set(prev);
      for (const k of keys) {
        if (allOn) next.delete(k);
        else next.add(k);
      }
      return next;
    });
  }

  async function submit(event: React.FormEvent) {
    event.preventDefault();
    const keywords = form.keywords
      .split(/[,，、\s]+/)
      .map((k) => k.trim())
      .filter(Boolean);
    if (!form.title.trim() || keywords.length === 0) {
      setMessage('标题和至少一个关键词是必填的');
      return;
    }

    setSaving(true);
    setMessage(null);
    try {
      const res = await fetch('/api/chain', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          title: form.title,
          keywords,
          summary: form.summary,
        }),
      });
      const json = (await res.json()) as { tailId?: string; error?: string };
      if (!res.ok) throw new Error(json.error ?? `写入失败 (${res.status})`);
      setMessage(`已写入链尾 ${json.tailId ?? ''}，链图已刷新`);
      setForm({ title: '', keywords: '', summary: '' });
      await reload();
    } catch (err) {
      setMessage(err instanceof Error ? err.message : String(err));
    } finally {
      setSaving(false);
    }
  }

  function nodeColor(node: NodePos): string {
    if (node.type === 'tail') return TAIL_COLOR;
    if (partitionBy === 'domain' && node.dimension === 'knowledge') {
      return DOMAIN_COLORS[node.partition] ?? DIMENSION_COLORS.knowledge;
    }
    return DIMENSION_COLORS[node.dimension] ?? '#00d4ff';
  }

  const visibleEdges = useMemo(() => {
    if (!data) return [];
    return data.edges.filter(
      (e) => layout.nodeMap.has(e.headId) && layout.nodeMap.has(e.tailId)
    );
  }, [data, layout.nodeMap]);

  const visibleGravity = useMemo(() => {
    if (!data) return [];
    return data.gravity.filter((g) => layout.nodeMap.has(g.aId) && layout.nodeMap.has(g.bId));
  }, [data, layout.nodeMap]);

  const crossIds = useMemo(() => {
    if (!data) return new Set<string>();
    return new Set(data.crossGravity.map((g) => `${g.aId}|${g.bId}`));
  }, [data]);

  const showBoxes = mode === 'partition' && !isCloud;

  // 选中节点时自动展开详情面板
  useEffect(() => {
    if (selected) setOpenDetail(true);
  }, [selected]);

  return (
    <div className="p-6 flex flex-col gap-4 h-screen min-h-[640px]">
      <div className="flex items-center justify-between shrink-0">
        <div className="flex items-center gap-4">
          <Network className="w-8 h-8 text-primary neural-node" />
          <div>
            <h1 className="text-2xl font-bold text-foreground">链图可视化</h1>
            <p className="text-sm text-muted-foreground">
              Chain Graph - 真实数据来自 .cortexia/chain_graph
            </p>
          </div>
        </div>

        <div className="flex items-center gap-2">
          <button
            onClick={() => setOpenSettings((v) => !v)}
            className={`flex items-center gap-2 px-3 py-2 rounded-lg transition-all border ${
              openSettings
                ? 'bg-primary/15 border-primary text-primary'
                : 'bg-muted border-transparent text-muted-foreground hover:text-foreground'
            }`}
          >
            <Settings2 className="w-4 h-4" />
            <span className="font-medium text-sm">设置</span>
          </button>
          <button
            onClick={() => setOpenDetail((v) => !v)}
            className={`flex items-center gap-2 px-3 py-2 rounded-lg transition-all border ${
              openDetail
                ? 'bg-primary/15 border-primary text-primary'
                : 'bg-muted border-transparent text-muted-foreground hover:text-foreground'
            }`}
          >
            {openDetail ? <PanelRightClose className="w-4 h-4" /> : <PanelRightOpen className="w-4 h-4" />}
            <span className="font-medium text-sm">详情</span>
          </button>
          <button
            onClick={() => void reload()}
            disabled={loading}
            className="flex items-center gap-2 px-4 py-2 rounded-lg bg-muted text-muted-foreground hover:bg-primary hover:text-primary-foreground transition-all disabled:opacity-50"
          >
            <RefreshCw className={`w-4 h-4 ${loading ? 'animate-spin' : ''}`} />
            <span className="font-medium">刷新数据</span>
          </button>
        </div>
      </div>

      {/* 设置面板：默认收起，展开后浮在图谱上方，不挤占图谱高度 */}
      {openSettings && (
        <div className="neural-card p-4 space-y-3 shrink-0 max-h-[42vh] overflow-auto">
          <div className="flex items-center justify-between">
            <span className="text-sm font-semibold text-foreground flex items-center gap-2">
              <Settings2 className="w-4 h-4 text-primary" /> 图谱设置
            </span>
            <button
              type="button"
              onClick={() => setOpenSettings(false)}
              className="text-xs text-muted-foreground hover:text-foreground"
            >
              收起
            </button>
          </div>
        <div className="flex flex-wrap items-center gap-3">
          <span className="text-xs text-muted-foreground w-16">视图</span>
          <Toggle active={mode === 'partition'} onClick={() => setMode('partition')}>
            <span className="inline-flex items-center gap-1">
              <Layers className="w-3 h-3" /> 分区布局
            </span>
          </Toggle>
          <Toggle active={mode === 'timeline'} onClick={() => setMode('timeline')}>
            <span className="inline-flex items-center gap-1">
              <Clock className="w-3 h-3" /> 时间轴
            </span>
          </Toggle>

          <span className="text-xs text-muted-foreground w-16 ml-4">分区依据</span>
          <Toggle active={partitionBy === 'cloud'} onClick={() => setPartitionBy('cloud')}>
            <span className="inline-flex items-center gap-1">
              <Cloud className="w-3 h-3" /> 云团
            </span>
          </Toggle>
          <Toggle
            active={partitionBy === 'domain'}
            onClick={() => setPartitionBy('domain')}
          >
            学科领域
          </Toggle>
          <Toggle
            active={partitionBy === 'dimension'}
            onClick={() => setPartitionBy('dimension')}
          >
            维度
          </Toggle>
          {isCloud && (
            <>
              <span className="text-xs text-muted-foreground w-16 ml-4">渲染器</span>
              <Toggle active={renderer === 'canvas'} onClick={() => setRenderer('canvas')}>
                Canvas 全量
              </Toggle>
              <Toggle active={renderer === 'svg'} onClick={() => setRenderer('svg')}>
                SVG 截断
              </Toggle>
            </>
          )}
        </div>

        <div className="flex flex-wrap items-center gap-3">
          <span className="text-xs text-muted-foreground w-16">边分层</span>
          <Toggle
            active={layers.headTail}
            onClick={() => setLayers((l) => ({ ...l, headTail: !l.headTail }))}
          >
            H→T 边
          </Toggle>
          <Toggle
            active={layers.gravity}
            onClick={() => setLayers((l) => ({ ...l, gravity: !l.gravity }))}
          >
            <span className="inline-flex items-center gap-1">
              <Zap className="w-3 h-3" /> 引力边
            </span>
          </Toggle>
          <Toggle
            active={layers.crossGravity}
            onClick={() => setLayers((l) => ({ ...l, crossGravity: !l.crossGravity }))}
          >
            <span className="inline-flex items-center gap-1">
              <Crosshair className="w-3 h-3" /> 跨维度引力
            </span>
          </Toggle>
          <Toggle
            active={layers.pulse}
            onClick={() => setLayers((l) => ({ ...l, pulse: !l.pulse }))}
          >
            脉线
          </Toggle>
          <Toggle active={showLabels} onClick={() => setShowLabels((v) => !v)}>
            显示标签
          </Toggle>
          {isCloud && (
            <Toggle active={showClusters} onClick={() => setShowClusters((v) => !v)}>
              簇名
            </Toggle>
          )}
          {isCloud && (
            <>
              <Toggle
                active={showHeads}
                onClick={() => {
                  if (showHeads && !showTails) return;
                  setShowHeads((v) => !v);
                }}
              >
                <span className="inline-flex items-center gap-1">
                  <span className="w-2 h-2 rounded-full inline-block bg-[#00d4ff]" />
                  链首层
                </span>
              </Toggle>
              <Toggle
                active={showTails}
                onClick={() => {
                  if (showTails && !showHeads) return;
                  setShowTails((v) => !v);
                }}
              >
                <span className="inline-flex items-center gap-1">
                  <span className="w-2 h-2 rounded-full inline-block bg-[#00ff88]" />
                  链尾层
                </span>
              </Toggle>
            </>
          )}
          {isCloud && (
            <Toggle active={showPhysicsPanel} onClick={() => setShowPhysicsPanel((v) => !v)}>
              <span className="inline-flex items-center gap-1">
                <SlidersHorizontal className="w-3 h-3" /> 物理参数
              </span>
            </Toggle>
          )}
        </div>

        {isCloud && showPhysicsPanel && (
          <div className="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-3 gap-x-6 gap-y-2 pt-1">
            <ParamSlider
              label="引力强度"
              value={physics.gravity}
              min={0}
              max={2}
              step={0.05}
              onChange={(v) => setPhysics((p) => ({ ...p, gravity: v }))}
            />
            <ParamSlider
              label="斥力强度"
              value={physics.repulsion}
              min={0}
              max={3}
              step={0.05}
              onChange={(v) => setPhysics((p) => ({ ...p, repulsion: v }))}
            />
            <ParamSlider
              label="核心斥力加成"
              value={physics.coreBoost}
              min={1}
              max={3}
              step={0.1}
              onChange={(v) => setPhysics((p) => ({ ...p, coreBoost: v }))}
            />
            <ParamSlider
              label="向心强度"
              value={physics.centripetal}
              min={0}
              max={0.3}
              step={0.005}
              onChange={(v) => setPhysics((p) => ({ ...p, centripetal: v }))}
            />
            <ParamSlider
              label="阻尼"
              value={physics.damping}
              min={0.5}
              max={0.98}
              step={0.01}
              onChange={(v) => setPhysics((p) => ({ ...p, damping: v }))}
            />
            <div className="flex items-center gap-2 md:col-span-2 xl:col-span-3">
              <button
                type="button"
                onClick={() => setPhysics(DEFAULT_PHYSICS)}
                className="px-3 py-1 rounded-lg text-xs border border-border text-muted-foreground hover:text-foreground"
              >
                恢复默认
              </button>
              <span className="text-[11px] text-muted-foreground">
                调参后物理会自动重新收敛
              </span>
            </div>
          </div>
        )}

        <div className="flex flex-wrap items-center gap-2">
          <span className="text-xs text-muted-foreground w-16">维度</span>
          {Object.entries(DIMENSIONS).map(([key, name]) => {
            const info = data?.stats.dimensions?.[key];
            if (info && info.heads === 0 && info.tails === 0) return null;
            return (
              <Toggle
                key={key}
                active={visibleDimensions.has(key)}
                onClick={() => toggleDimension(key)}
              >
                <span className="inline-flex items-center gap-1.5">
                  <span
                    className="w-2 h-2 rounded-full inline-block"
                    style={{ backgroundColor: DIMENSION_COLORS[key] }}
                  />
                  {name}
                </span>
              </Toggle>
            );
          })}
        </div>

        {partitionBy === 'domain' && (
          <div className="flex flex-wrap items-center gap-2">
            <span className="text-xs text-muted-foreground w-16">领域</span>
            {DOMAIN_ORDER.map((key) => (
              <Toggle
                key={key}
                active={visibleDomains.size === 0 || visibleDomains.has(key)}
                onClick={() => toggleDomain(key)}
              >
                <span className="inline-flex items-center gap-1.5">
                  <span
                    className="w-2 h-2 rounded-full inline-block"
                    style={{ backgroundColor: DOMAIN_COLORS[key] }}
                  />
                  {key}
                </span>
              </Toggle>
            ))}
            <span className="text-[11px] text-muted-foreground ml-2">
              {visibleDomains.size === 0 ? '全部显示' : `只显示 ${visibleDomains.size} 个领域`}
            </span>
          </div>
        )}

        {isCloud && (
          <div className="space-y-2">
            <div className="flex flex-wrap items-center gap-2">
              <span className="text-xs text-muted-foreground w-16">云团</span>
              <span className="text-[11px] text-muted-foreground">
                {visibleClouds.size === 0
                  ? `全部 ${Object.keys(data?.clouds ?? {}).length} 个云团`
                  : `只显示 ${visibleClouds.size} 个云团`}
              </span>
              {visibleClouds.size > 0 && (
                <button
                  type="button"
                  onClick={() => setVisibleClouds(new Set())}
                  className="text-[11px] text-primary hover:underline"
                >
                  清除筛选
                </button>
              )}
            </div>
            <div className="max-h-48 overflow-auto space-y-2 pr-1">
              {cloudGroups.map((group) => {
                const allOn = group.clouds.every((c) => visibleClouds.has(c.key));
                return (
                  <div key={group.domain}>
                    <button
                      type="button"
                      onClick={() => toggleCloudGroup(group.clouds.map((c) => c.key))}
                      className="flex items-center gap-1.5 text-[11px] text-muted-foreground hover:text-foreground mb-1"
                    >
                      <span
                        className="w-2 h-2 rounded-full inline-block"
                        style={{ backgroundColor: DOMAIN_COLORS[group.domain] ?? '#94a3b8' }}
                      />
                      {group.domain}
                      <span className="opacity-60">
                        ({group.clouds.length}){allOn ? ' · 全选' : ''}
                      </span>
                    </button>
                    <div className="flex flex-wrap gap-1.5 pl-3.5">
                      {group.clouds.map((c) => {
                        const active = visibleClouds.size === 0 || visibleClouds.has(c.key);
                        return (
                          <button
                            key={c.key}
                            type="button"
                            onClick={() => toggleCloud(c.key)}
                            className={`px-2 py-0.5 rounded text-[11px] border transition-colors ${
                              active
                                ? 'border-primary/60 text-foreground bg-primary/10'
                                : 'border-border text-muted-foreground opacity-60'
                            }`}
                          >
                            {c.key}
                            <span className="ml-1 opacity-60">{c.notes}</span>
                          </button>
                        );
                      })}
                    </div>
                  </div>
                );
              })}
            </div>
          </div>
        )}
        </div>
      )}

      {error && (
        <div className="neural-card p-4 border-[#ff4757] shrink-0">
          <p className="text-sm text-[#ff4757]">读取链图失败：{error}</p>
        </div>
      )}

      <div
        className={`flex-1 min-h-0 grid gap-4 ${
          openDetail ? 'grid-cols-1 xl:grid-cols-[minmax(0,1fr)_320px]' : 'grid-cols-1'
        }`}
      >
        <div className="neural-card p-2 min-h-[420px] h-full flex flex-col">
          {loading && !data ? (
            <div className="flex-1 flex items-center justify-center text-muted-foreground">
              读取链图数据…
            </div>
          ) : layout.nodes.length === 0 ? (
            <div className="flex-1 flex flex-col items-center justify-center text-center">
              <Network className="w-24 h-24 text-primary/20 mb-4" />
              <p className="text-muted-foreground">当前筛选下没有节点</p>
              <p className="text-sm text-muted-foreground mt-2">
                调整上方维度/领域/云团筛选，或在下方手动添加一条链尾
              </p>
            </div>
          ) : isCloud && renderer === 'canvas' ? (
            <CloudCanvasView
              data={data!}
              layout={layout as CloudLayout}
              layers={layers}
              params={physics}
              showLabels={showLabels}
              showClusters={showClusters}
              selected={selected}
              hovered={hovered}
              onSelect={setSelected}
              onHover={setHovered}
              running={physicsRunning}
              onRunningChange={setPhysicsRunning}
              showHeads={showHeads}
              showTails={showTails}
            />
          ) : isCloud ? (
            <CloudGraphView
              data={data!}
              layout={layout as CloudLayout}
              layers={layers}
              params={physics}
              showLabels={showLabels}
              selected={selected}
              hovered={hovered}
              onSelect={setSelected}
              onHover={setHovered}
              running={physicsRunning}
              onRunningChange={setPhysicsRunning}
              showHeads={showHeads}
              showTails={showTails}
            />
          ) : (
            <div className="flex-1 min-h-0 overflow-hidden rounded-lg bg-background/40">
              <svg
                viewBox={`0 0 ${layout.width} ${layout.height}`}
                style={{ width: '100%', height: '100%' }}
                preserveAspectRatio="xMidYMid meet"
              >
                {showBoxes &&
                  layout.boxes.map((box) => (
                    <g key={`box-${box.key}`}>
                      <rect
                        x={box.x}
                        y={box.y}
                        width={box.w}
                        height={box.h}
                        rx={14}
                        fill={`${box.color}0d`}
                        stroke={`${box.color}44`}
                        strokeWidth={1}
                      />
                      <text
                        x={box.x + 10}
                        y={box.y + 18}
                        fill={box.color}
                        fontSize={13}
                        fontWeight={600}
                      >
                        {box.label}
                      </text>
                      <text
                        x={box.x + 10}
                        y={box.y + 34}
                        fill="#8a8d9c"
                        fontSize={10}
                      >
                        {box.heads} 链首 · {box.tails} 链尾
                      </text>
                    </g>
                  ))}

                {mode === 'timeline' &&
                  layout.boxes.map((box) => (
                    <g key={`lane-${box.key}`}>
                      <rect
                        x={0}
                        y={box.y}
                        width={layout.width}
                        height={box.h}
                        fill={`${box.color}08`}
                      />
                      <line
                        x1={0}
                        y1={box.y}
                        x2={layout.width}
                        y2={box.y}
                        stroke="#2a2d3a"
                        strokeWidth={1}
                      />
                      <text x={12} y={box.y + box.h / 2 + 4} fill={box.color} fontSize={12}>
                        {box.label}
                      </text>
                      <text x={12} y={box.y + box.h / 2 + 20} fill="#8a8d9c" fontSize={10}>
                        {box.tails} 链尾
                      </text>
                    </g>
                  ))}

                {layers.headTail &&
                  visibleEdges.map((e) => {
                    const a = layout.nodeMap.get(e.headId);
                    const b = layout.nodeMap.get(e.tailId);
                    if (!a || !b) return null;
                    const active = focus?.has(e.headId) && focus?.has(e.tailId);
                    return (
                      <line
                        key={`${e.headId}-${e.tailId}`}
                        x1={a.x}
                        y1={a.y}
                        x2={b.x}
                        y2={b.y}
                        stroke={active ? '#00d4ff' : '#4a5568'}
                        strokeWidth={active ? 2 : 0.8}
                        opacity={focus ? (active ? 0.9 : 0.08) : 0.28}
                      />
                    );
                  })}

                {layers.gravity &&
                  visibleGravity
                    .filter((g) => !crossIds.has(`${g.aId}|${g.bId}`))
                    .map((g) => {
                      const a = layout.nodeMap.get(g.aId);
                      const b = layout.nodeMap.get(g.bId);
                      if (!a || !b) return null;
                      const active = focus?.has(g.aId) && focus?.has(g.bId);
                      return (
                        <line
                          key={`g-${g.aId}-${g.bId}`}
                          x1={a.x}
                          y1={a.y}
                          x2={b.x}
                          y2={b.y}
                          stroke={GRAVITY_COLOR}
                          strokeWidth={Math.min(0.8 + g.weight * 0.5, 3)}
                          strokeDasharray="5 5"
                          opacity={focus ? (active ? 0.9 : 0.05) : 0.3}
                        />
                      );
                    })}

                {layers.crossGravity &&
                  visibleGravity
                    .filter((g) => crossIds.has(`${g.aId}|${g.bId}`))
                    .map((g) => {
                      const a = layout.nodeMap.get(g.aId);
                      const b = layout.nodeMap.get(g.bId);
                      if (!a || !b) return null;
                      const active = focus?.has(g.aId) && focus?.has(g.bId);
                      return (
                        <line
                          key={`cg-${g.aId}-${g.bId}`}
                          x1={a.x}
                          y1={a.y}
                          x2={b.x}
                          y2={b.y}
                          stroke={CROSS_GRAVITY_COLOR}
                          strokeWidth={Math.min(1 + g.weight * 0.6, 3.5)}
                          strokeDasharray="2 4"
                          opacity={focus ? (active ? 1 : 0.06) : 0.45}
                        />
                      );
                    })}

                {(layout.nodes as NodePos[]).map((node) => {
                  const fill = nodeColor(node);
                  const active = selected === node.id || hovered === node.id;
                  const dimmed = focus !== null && !focus.has(node.id);
                  return (
                    <g
                      key={node.id}
                      onClick={() => setSelected(node.id === selected ? null : node.id)}
                      onMouseEnter={() => setHovered(node.id)}
                      onMouseLeave={() => setHovered(null)}
                      className="cursor-pointer"
                      opacity={dimmed ? 0.25 : 1}
                    >
                      <circle
                        cx={node.x}
                        cy={node.y}
                        r={node.r}
                        fill={`${fill}${active ? '77' : '33'}`}
                        stroke={fill}
                        strokeWidth={active ? 2.5 : 1.2}
                        strokeDasharray={
                          node.recallPolicy === 'explicit_only' ? '3 3' : undefined
                        }
                      />
                      {(showLabels || active) && (
                        <text
                          x={node.x}
                          y={node.y - node.r - 4}
                          textAnchor="middle"
                          fill={active ? '#f1f2f6' : '#a4a6b3'}
                          fontSize={10}
                        >
                          {node.label.length > 12 ? `${node.label.slice(0, 12)}…` : node.label}
                        </text>
                      )}
                    </g>
                  );
                })}
              </svg>
            </div>
          )}
        </div>

        <div className="space-y-4 overflow-auto min-h-0 pr-1">
          <div className="neural-card p-5">
            <div className="flex items-center justify-between mb-3">
              <div className="flex items-center gap-2">
                <Eye className="w-5 h-5 text-primary" />
                <h3 className="font-semibold text-foreground">节点详情</h3>
              </div>
              <button
                type="button"
                onClick={() => setOpenDetail(false)}
                className="text-xs text-muted-foreground hover:text-foreground"
              >
                收起
              </button>
            </div>
            {!selectedNode ? (
              <p className="text-sm text-muted-foreground">
                点击左侧任一节点，查看它与其它链首/链尾的关系。
              </p>
            ) : (
              <div className="space-y-3">
                <div>
                  <p className="text-xs text-muted-foreground">名称</p>
                  <p className="text-foreground font-medium">{selectedNode.label}</p>
                </div>
                <div>
                  <p className="text-xs text-muted-foreground">类型</p>
                  <p className="text-foreground">
                    {selectedNode.type === 'head'
                      ? '链首（关键词）'
                      : selectedTail?.isNote
                        ? '链尾（知识笔记）'
                        : '链尾（会话）'}
                  </p>
                </div>
                {selectedNode.type === 'head' && (
                  <>
                    <div>
                      <p className="text-xs text-muted-foreground">维度</p>
                      <p className="text-foreground">
                        {DIMENSIONS[selectedNode.dimension] ?? selectedNode.dimension}
                        {'partition' in selectedNode &&
                          selectedNode.dimension === 'knowledge' &&
                          selectedNode.partition !== '未归类' && (
                            <span className="text-muted-foreground ml-2">
                              · 领域 {selectedNode.partition}
                            </span>
                          )}
                        {'cloud' in selectedNode && (
                          <span className="text-muted-foreground ml-2">
                            · 云团 {selectedNode.cloud}
                            {'role' in selectedNode && selectedNode.role === 'core' && (
                              <span className="ml-1 px-1.5 py-0.5 rounded bg-primary/15 text-primary text-[10px]">
                                核心
                              </span>
                            )}
                          </span>
                        )}
                      </p>
                    </div>
                    <div>
                      <p className="text-xs text-muted-foreground">召回策略</p>
                      <p className="text-foreground">
                        {selectedNode.recallPolicy === 'explicit_only'
                          ? '仅在主动提问时召回'
                          : '自动召回'}
                      </p>
                    </div>
                  </>
                )}
                {selectedTail && (
                  <>
                    <div>
                      <p className="text-xs text-muted-foreground">维度</p>
                      <p className="text-foreground">
                        {selectedTail.dimensions
                          .map((d) => DIMENSIONS[d] ?? d)
                          .join(' · ')}
                        {selectedTail.crossDimension && (
                          <span className="ml-2 px-1.5 py-0.5 rounded bg-[#ffd166]/15 text-[#ffd166] text-[10px]">
                            跨维度
                          </span>
                        )}
                      </p>
                    </div>
                    <div>
                      <p className="text-xs text-muted-foreground">学科领域</p>
                      <p className="text-foreground">{selectedTail.domain}</p>
                    </div>
                    <div>
                      <p className="text-xs text-muted-foreground">创建时间</p>
                      <p className="text-foreground">
                        {selectedTail.createdAt
                          ? selectedTail.createdAt.replace('T', ' ').slice(0, 16)
                          : '未知'}
                      </p>
                    </div>
                    {selectedTail.sourcePath && (
                      <div>
                        <p className="text-xs text-muted-foreground">源文件</p>
                        <p className="text-foreground text-xs break-all">
                          {selectedTail.sourcePath}
                        </p>
                      </div>
                    )}
                  </>
                )}
                <div>
                  <p className="text-xs text-muted-foreground">直接连接</p>
                  <p className="text-foreground">{selectedNode.connections}</p>
                </div>
                {related.titles.length > 0 && (
                  <div>
                    <p className="text-xs text-muted-foreground mb-2">
                      {selectedNode.type === 'tail' ? '链首关键词' : '关联链尾'}
                    </p>
                    <div className="flex flex-wrap gap-2">
                      {related.titles.slice(0, 24).map((title) => (
                        <span
                          key={title}
                          className="px-2 py-1 rounded bg-primary/10 text-primary text-xs"
                        >
                          {title}
                        </span>
                      ))}
                    </div>
                  </div>
                )}
                {related.gravity.length > 0 && (
                  <div>
                    <p className="text-xs text-muted-foreground mb-2">
                      {selectedNode.type === 'tail' ? '引力邻居' : '相关链首'}
                    </p>
                    <div className="flex flex-wrap gap-2">
                      {related.gravity.slice(0, 16).map((title) => (
                        <span
                          key={title}
                          className="px-2 py-1 rounded bg-[#ff6b35]/10 text-[#ff6b35] text-xs"
                        >
                          {title}
                        </span>
                      ))}
                    </div>
                  </div>
                )}
                {related.cross.length > 0 && (
                  <div>
                    <p className="text-xs text-muted-foreground mb-2">跨维度引力邻居</p>
                    <div className="flex flex-wrap gap-2">
                      {related.cross.slice(0, 12).map((title) => (
                        <span
                          key={title}
                          className="px-2 py-1 rounded bg-[#ffd166]/10 text-[#ffd166] text-xs"
                        >
                          {title}
                        </span>
                      ))}
                    </div>
                  </div>
                )}
              </div>
            )}
          </div>

          <div className="neural-card">
            <button
              type="button"
              onClick={() => setOpenStats((v) => !v)}
              className="w-full flex items-center justify-between px-4 py-2.5 text-sm font-semibold text-foreground hover:text-primary transition-colors"
            >
              <span className="flex items-center gap-2">
                {openStats ? (
                  <ChevronDown className="w-4 h-4 text-muted-foreground" />
                ) : (
                  <ChevronRight className="w-4 h-4 text-muted-foreground" />
                )}
                统计
              </span>
              <span className="text-xs font-normal text-muted-foreground">
                {data?.stats.headsCount ?? '—'} 链首 · {data?.stats.tailsCount ?? '—'} 链尾
              </span>
            </button>
            {openStats && (
          <div className="grid grid-cols-2 gap-3 px-4 pb-4">
            <div className="neural-card p-4 text-center">
              <p className="text-2xl font-bold text-primary">{data?.stats.headsCount ?? '—'}</p>
              <p className="text-xs text-muted-foreground">链首</p>
            </div>
            <div className="neural-card p-4 text-center">
              <p className="text-2xl font-bold text-[#00ff88]">{data?.stats.tailsCount ?? '—'}</p>
              <p className="text-xs text-muted-foreground">链尾</p>
              {data && data.stats.tailsCount > 0 && (
                <p className="text-[10px] text-muted-foreground mt-1">
                  笔记 {data.stats.noteTailsCount} / 会话 {data.stats.sessionTailsCount}
                </p>
              )}
            </div>
            <div className="neural-card p-4 text-center">
              <p className="text-2xl font-bold text-[#ff6b35]">{data?.stats.edgesCount ?? '—'}</p>
              <p className="text-xs text-muted-foreground">H→T 边</p>
            </div>
            <div className="neural-card p-4 text-center">
              <p className="text-2xl font-bold text-[#ffd166]">
                {data?.stats.crossDimensionTails ?? '—'}
              </p>
              <p className="text-xs text-muted-foreground">跨维度链尾</p>
            </div>
          </div>
            )}

          {data && (
            <div className="neural-card p-4">
              <p className="text-xs text-muted-foreground mb-2">维度分布</p>
              <div className="space-y-1">
                {Object.entries(DIMENSIONS).map(([key, name]) => {
                  const info = data.stats.dimensions?.[key];
                  if (!info || (info.heads === 0 && info.tails === 0)) return null;
                  return (
                    <div key={key} className="flex items-center justify-between text-xs">
                      <span className="flex items-center gap-2 text-foreground">
                        <span
                          className="w-2 h-2 rounded-full inline-block"
                          style={{ backgroundColor: DIMENSION_COLORS[key] }}
                        />
                        {name}
                      </span>
                      <span className="text-muted-foreground">
                        {info.heads} 链首 · {info.tails} 链尾
                      </span>
                    </div>
                  );
                })}
              </div>
            </div>
          )}

          {data && (
            <div className="neural-card p-4">
              <p className="text-xs text-muted-foreground mb-2">学科领域分布（知识）</p>
              <div className="space-y-1">
                {Object.entries(data.stats.domains ?? {}).map(([key, info]) => {
                  if (info.heads === 0 && info.tails === 0) return null;
                  return (
                    <div key={key} className="flex items-center justify-between text-xs">
                      <span className="flex items-center gap-2 text-foreground">
                        <span
                          className="w-2 h-2 rounded-full inline-block"
                          style={{ backgroundColor: DOMAIN_COLORS[key] ?? '#64748b' }}
                        />
                        {key}
                      </span>
                      <span className="text-muted-foreground">
                        {info.heads} 链首 · {info.tails} 链尾
                      </span>
                    </div>
                  );
                })}
              </div>
            </div>
          )}
          </div>
        </div>
      </div>

      <form onSubmit={submit} className="neural-card shrink-0">
        <button
          type="button"
          onClick={() => setOpenAdd((v) => !v)}
          className="w-full flex items-center justify-between px-4 py-2.5 text-sm font-semibold text-foreground hover:text-primary transition-colors"
        >
          <span className="flex items-center gap-2">
            {openAdd ? (
              <ChevronDown className="w-4 h-4 text-muted-foreground" />
            ) : (
              <ChevronRight className="w-4 h-4 text-muted-foreground" />
            )}
            <Plus className="w-4 h-4 text-primary" />
            手动添加链尾
          </span>
          {message && <span className="text-xs font-normal text-muted-foreground">{message}</span>}
        </button>
        {openAdd && (
        <div className="px-4 pb-4">
        <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
          <input
            value={form.title}
            onChange={(e) => setForm({ ...form, title: e.target.value })}
            placeholder="标题，例如：AHE 论文阅读"
            className="bg-background border-2 border-border rounded-lg px-4 py-3 text-foreground focus:border-primary focus:outline-none"
          />
          <input
            value={form.keywords}
            onChange={(e) => setForm({ ...form, keywords: e.target.value })}
            placeholder="关键词，用逗号分隔，例如：AHE, attention, 论文"
            className="bg-background border-2 border-border rounded-lg px-4 py-3 text-foreground focus:border-primary focus:outline-none"
          />
          <textarea
            value={form.summary}
            onChange={(e) => setForm({ ...form, summary: e.target.value })}
            placeholder="摘要（可选）"
            rows={2}
            className="md:col-span-2 bg-background border-2 border-border rounded-lg px-4 py-3 text-foreground focus:border-primary focus:outline-none resize-none"
          />
        </div>
        <div className="mt-4 flex items-center gap-4">
          <button
            type="submit"
            disabled={saving}
            className="flex items-center gap-2 px-6 py-3 rounded-lg bg-primary text-primary-foreground hover:bg-primary/90 transition-all disabled:opacity-50"
          >
            <Zap className="w-4 h-4" />
            <span className="font-medium">{saving ? '写入中…' : '写入链图'}</span>
          </button>
          {message && <span className="text-sm text-muted-foreground">{message}</span>}
        </div>
        </div>
        )}
      </form>
    </div>
  );
}
