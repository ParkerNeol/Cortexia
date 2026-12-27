"""cortexia_eda_extra — 硬件设计 EDA 扩展工具实现。

这些工具补足 plugins/eda 里缺失的嘉立创EDA专业版操作：原理图 DRC/导出/图元编辑、
PCB 局部编辑/铺铜/禁布/规则/网络类/差分对/扇出/更多导出、库与工程管理、
视图渲染/标记/选择/缩放。

所有写操作都走显式 API、批量命令组（PCB）和保存回读；新增模式由 tools.py 的
_prefer_visible / _any_session / _ensure_pcb_active / _ensure_sch_active 决定会话。
"""

from __future__ import annotations

from typing import Any

COMMON = r"""
const a = __CLI__.args || {};
const S = (o, n) => {
  try { if (o && typeof o['getState_' + n] === 'function') return o['getState_' + n](); } catch (e) {}
  return o ? o[n] : undefined;
};
const P = (o, s, p) => {
  try { if (o && typeof o['getState_' + s] === 'function') return o['getState_' + s](); } catch (e) {}
  return o ? o[p] : undefined;
};
const ID = (o) => S(o, 'PrimitiveId') || (o && (o.primitiveId || o.id || o.uuid));
const L = (v, def) => {
  if (typeof v === 'number') return v;
  const s = String(v == null ? (def == null ? 'top' : def) : v).trim().toLowerCase();
  const map = {
    top: 1, '顶层': 1, bottom: 2, '底层': 2,
    top_silk: 3, silk_top: 3, '顶层丝印': 3, bottom_silk: 4, silk_bottom: 4, '底层丝印': 4,
    outline: 11, board_outline: 11, '板框': 11, '板框层': 11,
    document: 13, '文档层': 13, mech: 14, mechanical: 14, '机械层': 14,
    multi: 12, '多层': 12
  };
  if (map[s] != null) return map[s];
  const m = s.match(/^(?:inner|内层)[_\-\s]?(\d+)$/);
  if (m) return 15 + (Number(m[1]) - 1);
  const n = Number(s);
  if (Number.isFinite(n)) return n;
  throw new Error('未知层: ' + v);
};
const KEYS = ['PrimitiveId','PrimitiveType','Net','Layer','Designator','ComponentName','X','Y',
  'StartX','StartY','EndX','EndY','LineWidth','Width','Height','PadNumber','Rotation','Text',
  'Content','HoleDiameter','Diameter','ViaType','RuleType','RegionName','PourName','PourPriority',
  'NetName','Lock','PrimitiveLock','Value','BusName','FillMode','LineType'];
const dump = (o) => {
  const out = {};
  for (const k of KEYS) {
    try {
      const v = S(o, k);
      if (v !== undefined && v !== null && typeof v !== 'function' && typeof v !== 'object') out[k] = v;
    } catch (e) {}
  }
  // 有些查询接口直接返回普通对象（不是带 getState_* 的图元包装）
  if (o && typeof o === 'object') {
    for (const [k, v] of Object.entries(o)) {
      if (v !== undefined && v !== null && typeof v !== 'function' && typeof v !== 'object' && out[k] === undefined) out[k] = v;
    }
  }
  return out;
};
const savePcb = async () => { try { await eda.pcb_Document.save(); } catch (e) {} };
const saveSch = async () => { try { await eda.sch_Document.save(); } catch (e) {} };
const groupBegin = async (name) => {
  try { const g = await eda.pcb_Document.beginCommandGroup(name); return (g && (g.groupId || g.id)) || ''; }
  catch (e) { return ''; }
};
const groupEnd = async (gid, rollback) => {
  if (!gid) return false;
  try { return !!(rollback ? await eda.pcb_Document.rollbackCommandGroup(gid) : await eda.pcb_Document.commitCommandGroup(gid)); }
  catch (e) { return false; }
};
const mkPoly = (src) => {
  if (!src) return null;
  if (typeof src === 'object' && typeof src.getSource === 'function') return src;
  if (Array.isArray(src) && src.length && Array.isArray(src[0])) {
    const flat = [Number(src[0][0]), Number(src[0][1])];
    for (let i = 1; i < src.length; i++) flat.push('L', Number(src[i][0]), Number(src[i][1]));
    return eda.pcb_MathPolygon.createPolygon(flat);
  }
  return eda.pcb_MathPolygon.createPolygon(src);
};
const polyFrom = (it) => {
  if (!it) return null;
  if (it.polygon) return it.polygon;
  if (it.src) return mkPoly(it.src);
  if (it.outline) return mkPoly(it.outline);
  if (it.points) return mkPoly(it.points);
  if (it.rect) {
    const r = it.rect;
    return eda.pcb_MathPolygon.createPolygon(['R', Number(r.x), Number(r.y), Number(r.w), Number(r.h), Number(r.rotation) || 0, 0]);
  }
  return null;
};
const writeFile = async (path, file, overwrite) => {
  if (!path) throw new Error('缺少输出路径');
  if (overwrite !== false) { try { await eda.sys_FileSystem.deleteFileInFileSystem(path); } catch (e) {} }
  const ok = await eda.sys_FileSystem.saveFileToFileSystem(path, file);
  if (!ok) throw new Error('写入失败（文件已存在或无权限）: ' + path);
  return true;
};
const withTimeout = (promise, ms, label) => {
  const timerApi = eda.sys_Timer;
  if (!timerApi || typeof timerApi.setTimeoutTimer !== 'function' || !(ms > 0)) return Promise.resolve(promise);
  const timerId = 'cortexia-export-' + Math.random().toString(36).slice(2);
  let fired = false;
  const guard = new Promise((resolve) => {
    timerApi.setTimeoutTimer(timerId, ms, () => { fired = true; resolve({ __cortexia_timeout: true }); });
  });
  return Promise.race([Promise.resolve(promise), guard]).then((r) => {
    if (fired || (r && r.__cortexia_timeout)) throw new Error((label || '操作') + ' 超时（' + ms + 'ms 内未返回，EDA 可能仍在后台处理）');
    return r;
  }).finally(() => { try { timerApi.clearTimeoutTimer(timerId); } catch (e) {} });
};
const schIdentity = async () => {
  const info = await eda.dmt_Project.getCurrentProjectInfo();
  if (!info) throw new Error('当前没有打开的工程');
  const boards = info.data || [];
  const board = boards.find(b => b.schematic && b.schematic.page && b.schematic.page.length) || boards[0] || {};
  const sch = board.schematic || {};
  const pages = sch.page || [];
  const page = (a.page_uuid && pages.find(p => p.uuid === a.page_uuid)) ||
    (a.page_name && pages.find(p => p.name === a.page_name)) || pages[0] || {};
  return { projectId: a.projectId || info.uuid, schematicName: a.schematicName || sch.name, pageName: a.pageName || page.name };
};
"""

# ---------------------------------------------------------------- schematic

SCH_DRC = """
const strict = a.strict !== false;
let raw;
try { raw = await eda.sch_Drc.check(strict, false, true); }
catch (e) { raw = await eda.sch_Drc.check(strict, false, false); }
const items = [];
const walk = (x) => {
  if (!x) return;
  if (Array.isArray(x)) { x.forEach(walk); return; }
  if (typeof x !== 'object') return;
  if (x.message || x.rule || x.description || x.type) { items.push(x); return; }
  for (const v of Object.values(x)) walk(v);
};
if (raw && typeof raw === 'object') walk(raw);
return { passed: raw === true || !!(raw && raw.passed === true) || (items.length === 0 && raw !== false),
  raw_boolean: typeof raw === 'boolean' ? raw : undefined,
  count: items.length, items: items.slice(0, Number(a.limit) || 100), truncated: items.length > (Number(a.limit) || 100) };
"""

SCH_VERIFY_NETLIST = r"""
const type = a.netlist_type || undefined;
const info = await eda.dmt_Project.getCurrentProjectInfo();
const boards = (info && info.data) || [];
const board = boards.find(b => b.schematic && b.schematic.page && b.schematic.page.length && b.pcb) ||
              boards.find(b => b.schematic && b.pcb) || boards[0] || {};
const openDoc = async (uuid) => {
  if (!uuid) return false;
  try {
    const tab = await eda.dmt_EditorControl.openDocument(uuid);
    if (tab) {
      try { await eda.dmt_EditorControl.waitForDocumentReady(tab, 30000); } catch (e) {}
      try { await eda.dmt_EditorControl.activateDocument(tab); } catch (e) {}
    }
    return !!tab;
  } catch (e) { return false; }
};
const schUuid = (board.schematic && board.schematic.uuid) || null;
const pages = (board.schematic && board.schematic.page) || [];
const page = (a.page_uuid && pages.find(p => p.uuid === a.page_uuid)) ||
             (a.page_name && pages.find(p => p.name === a.page_name)) || pages[0] || {};
const pcbUuid = (board.pcb && board.pcb.uuid) || null;
let sraw, praw;
await openDoc(page.uuid || schUuid);
try { sraw = await eda.sch_Netlist.getNetlist(type); } catch (e) { sraw = { error: String(e && e.message || e) }; }
await openDoc(pcbUuid);
try { praw = await eda.pcb_Net.getNetlist(type); } catch (e) { praw = { error: String(e && e.message || e) }; }
const parseRaw = (raw) => {
  if (raw && typeof raw === 'object' && !Array.isArray(raw)) {
    if (raw.error) return raw;
  }
  let obj = raw;
  if (typeof raw === 'string') {
    try { obj = JSON.parse(raw); } catch (e) { return { text: raw }; }
  }
  return obj;
};
const netMap = (raw) => {
  const obj = parseRaw(raw);
  if (obj && obj.error) return Object.assign(Object.create(null), { __error: obj.error });
  if (obj && typeof obj.text === 'string') {
    const m = Object.create(null);
    for (const line of obj.text.split(/\r?\n/)) {
      const t = line.trim();
      if (!t || t.startsWith('#') || t.startsWith('*')) continue;
      const parts = t.split(/\s+/);
      if (parts.length >= 3) {
        const net = parts[0];
        if (!m[net]) m[net] = [];
        for (const p of parts.slice(1)) m[net].push(String(p));
      }
    }
    return m;
  }
  const m = Object.create(null);
  const addPin = (net, pin) => {
    if (!pin) return;
    let s = '';
    if (typeof pin === 'string') s = pin;
    else if (typeof pin === 'object') {
      const des = pin.designator || pin.Designator || pin.component || pin.ref || pin.componentDesignator || '';
      const num = pin.pin || pin.pinNumber || pin.number || pin.PinNumber || pin.name || '';
      s = des && num ? `${des}.${num}` : (des || num || '');
    }
    if (!s) return;
    if (!m[net]) m[net] = [];
    m[net].push(String(s));
  };
  const visitArray = (arr) => {
    for (const it of arr) {
      if (!it || typeof it !== 'object') continue;
      const net = it.net || it.name || it.netName || it.Net || it.NetName;
      const pins = it.pins || it.pinList || it.nodes || it.members || it.items || it.pinListArray;
      if (net && Array.isArray(pins)) pins.forEach(p => addPin(String(net), p));
      else if (net && pins && typeof pins === 'object') Object.keys(pins).forEach(k => addPin(String(net), pins[k]));
      else if (Array.isArray(it)) visitArray(it);
      else if (it.nets) visitObj(it);
    }
  };
  const visitObj = (x) => {
    if (!x) return;
    if (Array.isArray(x)) { visitArray(x); return; }
    if (typeof x !== 'object') return;
    if (x.nets && Array.isArray(x.nets)) visitArray(x.nets);
    if (x.netlist && Array.isArray(x.netlist)) visitArray(x.netlist);
    if (x.result && x.result !== x) visitObj(x.result);
    if (x.value && x.value !== x) visitObj(x.value);
    const vals = Object.values(x);
    const looksMap = vals.length && vals.every(v => Array.isArray(v) || (v && typeof v === 'object'));
    if (looksMap && !x.nets && !x.netlist) {
      for (const [k, v] of Object.entries(x)) {
        if (Array.isArray(v)) {
          if (v.length && typeof v[0] === 'object' && ('net' in v[0] || 'name' in v[0])) visitArray(v);
          else v.forEach(p => addPin(k, p));
        } else if (v && typeof v === 'object') visitObj(v);
      }
    }
  };
  const readComponents = (x) => {
    if (!x || typeof x !== 'object') return false;
    const comps = x.components || (x.value && typeof x.value === 'object' ? x.value.components : null);
    if (!comps || typeof comps !== 'object' || Array.isArray(comps)) return false;
    for (const [cid, c] of Object.entries(comps)) {
      if (!c || typeof c !== 'object') continue;
      const props = c.props || c.properties || {};
      const des = props.Designator || props.designator || c.designator || c.Designator || cid;
      const pinMap = c.pinInfoMap || c.pins || c.pinMap || {};
      for (const [pk, pv] of Object.entries(pinMap)) {
        if (!pv || typeof pv !== 'object') continue;
        const net = pv.net || pv.Net || pv.netName || pv.net_name;
        if (!net) continue;
        const num = pv.number || pv.pinNumber || pv.name || pk;
        addPin(String(net), `${des}.${num}`);
      }
    }
    return Object.keys(m).length > 0;
  };
  if (obj && typeof obj === 'object') {
    if (Array.isArray(obj)) visitArray(obj);
    else if (readComponents(obj)) { /* 标准 2.0.0 网表：components + pinInfoMap */ }
    else if (obj.nets || obj.netlist || obj.result || obj.value) visitObj(obj);
    else {
      const vals = Object.values(obj);
      if (vals.length && vals.every(v => Array.isArray(v) || (v && typeof v === 'object'))) {
        for (const [k, v] of Object.entries(obj)) {
          if (Array.isArray(v)) v.forEach(p => addPin(k, p));
          else if (v && typeof v === 'object') {
            const pins = v.pins || v.nodes || v.members;
            if (Array.isArray(pins)) pins.forEach(p => addPin(k, p));
          }
        }
      }
    }
  }
  for (const k of Object.keys(m)) { m[k] = Array.from(new Set(m[k])).sort(); }
  return m;
};
const sm = netMap(sraw);
const pm = netMap(praw);
let serr = sm.__error, perr = pm.__error;
const isEmptyRaw = (r) => (typeof r === 'string' && !r.trim()) || r == null;
if (!serr && Object.keys(sm).filter(k => k !== '__error').length === 0) {
  serr = isEmptyRaw(sraw) ? '原理图网表为空（确认原理图已激活且工程有器件）' : '原理图网表无法解析';
}
if (!perr && Object.keys(pm).filter(k => k !== '__error').length === 0) {
  perr = isEmptyRaw(praw) ? 'PCB 网表为空（确认 PCB 已同步）' : 'PCB 网表无法解析';
}
const sn = Object.keys(sm).filter(k => k !== '__error').sort();
const pn = Object.keys(pm).filter(k => k !== '__error').sort();
const onlyS = sn.filter(k => !(k in pm));
const onlyP = pn.filter(k => !(k in sm));
const diffs = [];
for (const n of sn.filter(k => k in pm)) {
  const s = sm[n] || [], p = pm[n] || [];
  const sp = new Set(s), pp = new Set(p);
  const mip = s.filter(x => !pp.has(x)), mep = p.filter(x => !sp.has(x));
  if (mip.length || mep.length) diffs.push({ net: n, missing_in_pcb: mip, extra_in_pcb: mep });
}
return { passed: !serr && !perr && onlyS.length === 0 && onlyP.length === 0 && diffs.length === 0,
  schematic_net_count: sn.length, pcb_net_count: pn.length,
  missing_in_pcb: onlyS, extra_in_pcb: onlyP, pin_differences: diffs,
  errors: [serr, perr].filter(Boolean),
  raw_excerpt: { schematic: typeof sraw === 'string' ? sraw.slice(0, 2000) : sraw,
                 pcb: typeof praw === 'string' ? praw.slice(0, 2000) : praw } };
"""

SCH_EXPORT = r"""
const dir = String(a.dir || '').replace(/\\/g, '/').replace(/\/+$/, '');
if (!dir) throw new Error('缺少 dir（输出目录绝对路径）');
const base = String(a.baseName || a.base || 'schematic');
const formats = (Array.isArray(a.formats) && a.formats.length ? a.formats : ['bom', 'netlist', 'png'])
  .map(x => String(x).toLowerCase());
try { await eda.sys_FileSystem.createDirectoryInFileSystem(dir + '/'); } catch (e) {}
const exported = [], failed = [];
const fmt = async (f) => {
  if (f === 'bom') {
    const file = await eda.sch_ManufactureData.getBomFile(base, a.bom_type || 'csv', a.template || undefined);
    if (!file) throw new Error('BOM 导出返回空');
    const ext = (String(a.bom_type || 'csv').toLowerCase() === 'xlsx') ? 'xlsx' : 'csv';
    return { ext: '-' + ext, suffix: '-bom', file };
  }
  if (f === 'netlist') {
    const file = await eda.sch_ManufactureData.getNetlistFile(base, a.netlist_type || 'JLCEDA');
    if (!file) throw new Error('网表导出返回空');
    return { ext: '.net', suffix: '', file };
  }
  if (f === 'sim_netlist' || f === 'simulation_netlist') {
    const file = await eda.sch_ManufactureData.getSimulationNetlistFile(base, a.sim_type || 'NGSPICE');
    if (!file) throw new Error('仿真网表导出返回空');
    return { ext: '.sp', suffix: '-sim', file };
  }
  if (f === 'png') {
    let file = null;
    try { file = await eda.sch_ManufactureData.getPngFile(base); } catch (e) {}
    if (!file) file = await eda.sch_ManufactureData.getExportDocumentFile(base, 'PNG', a.params || undefined, a.object || 'All Schematic');
    if (!file) throw new Error('PNG 导出返回空');
    return { ext: '.png', suffix: '', file };
  }
  if (f === 'svg') {
    const file = await eda.sch_ManufactureData.getSvgFile(base);
    if (!file) throw new Error('SVG 导出返回空');
    return { ext: '.svg', suffix: '', file };
  }
  if (f === 'pdf' || f === 'document') {
    const file = await eda.sch_ManufactureData.getExportDocumentFile(base, 'PDF', a.params || undefined, a.object || 'All Schematic');
    if (!file) throw new Error('PDF 导出返回空');
    return { ext: '.pdf', suffix: '', file };
  }
  if (f === 'altium' || f === 'schdoc') {
    const file = await eda.sch_ManufactureData.getAltiumDesignerFile(base);
    if (!file) throw new Error('Altium 导出返回空');
    return { ext: '.schdoc', suffix: '', file };
  }
  if (f === 'disa') {
    const file = await eda.sch_ManufactureData.getNetlistFile(base, 'DISA');
    if (!file) throw new Error('DISA 导出返回空');
    return { ext: '.net', suffix: '-disa', file };
  }
  if (f === 'variants') {
    const data = await eda.sch_ManufactureData.getAssemblyVariantsConfigs();
    const blob = new Blob([JSON.stringify(data || [], null, 2)], { type: 'application/json' });
    return { ext: '.json', suffix: '-variants', file: blob };
  }
  throw new Error('未知格式，可选 bom/netlist/sim_netlist/png/svg/pdf/altium/disa/variants');
};
const started = Date.now();
const budget = Math.max(1000, Math.min(Number(a.export_timeout_ms) || 90000, 110000));
for (const f of formats) {
  const remain = budget - (Date.now() - started);
  if (remain <= 0) { failed.push({ format: f, error: '导出总时间超过 ' + budget + 'ms，已跳过' }); continue; }
  try {
    const out = await withTimeout(fmt(f), remain, '导出 ' + f);
    const path = `${dir}/${base}${out.suffix}${out.ext}`;
    await writeFile(path, out.file, a.overwrite);
    exported.push({ format: f, path, bytes: out.file && out.file.size || 0 });
  } catch (e) { failed.push({ format: f, error: String(e && e.message || e) }); }
}
return { dir, baseName: base, exported, failed, ok: failed.length === 0 };
"""

SCH_TEXT_UPDATE = """
const items = Array.isArray(a.items) ? a.items : [];
const written = [], failed = [];
const apply = async (id, props) => {
  const before = await eda.sch_PrimitiveText.get(id);
  const obj = await eda.sch_PrimitiveText.modify(id, props);
  const after = await eda.sch_PrimitiveText.get(id);
  written.push({ id, before: dump(before), after: dump(after) });
};
for (const it of items) {
  try {
    const id = it.primitiveId || it.id;
    if (!id) throw new Error('缺少 primitiveId/id');
    const props = {};
    for (const k of ['x','y','content','rotation','textColor','fontName','fontSize','bold','italic','underLine','underline','alignMode']) {
      if (it[k] !== undefined) props[k === 'underline' ? 'underLine' : k] = it[k];
    }
    await apply(id, props);
  } catch (e) { failed.push({ item: it, error: String(e && e.message || e) }); }
}
if (a.match != null) {
  const all = (await eda.sch_PrimitiveText.getAll()) || [];
  for (const o of all) {
    try {
      if (String(S(o, 'Content') || '') !== String(a.match)) continue;
      const props = {};
      for (const k of ['x','y','content','rotation','textColor','fontName','fontSize','bold','italic','underLine','underline','alignMode']) {
        if (a.props && a.props[k] !== undefined) props[k === 'underline' ? 'underLine' : k] = a.props[k];
      }
      await apply(ID(o), props);
    } catch (e) { failed.push({ id: ID(o), error: String(e && e.message || e) }); }
  }
}
await saveSch();
return { updated: written.length, written, failed };
"""

SCH_WIRE_UPDATE = """
const items = Array.isArray(a.items) ? a.items : [];
const deleted = [], written = [], failed = [];
const delIds = Array.isArray(a.ids) ? a.ids.slice() : [];
if (a.action === 'delete' && !delIds.length) {
  const all = (await eda.sch_PrimitiveWire.getAll()) || [];
  for (const o of all) {
    if ((a.ids && a.ids.includes(ID(o))) || (a.net && S(o, 'Net') === a.net)) delIds.push(ID(o));
  }
}
if (a.action === 'delete' || delIds.length) {
  try { if (delIds.length) { await eda.sch_PrimitiveWire.delete(delIds); deleted.push(...delIds); } }
  catch (e) { failed.push({ ids: delIds, error: String(e && e.message || e) }); }
}
for (const it of items) {
  try {
    const id = it.primitiveId || it.id;
    if (!id) throw new Error('缺少 primitiveId/id');
    const props = {};
    for (const k of ['line','net','color','lineWidth','lineType']) {
      if (it[k] !== undefined) props[k] = it[k];
    }
    const before = await eda.sch_PrimitiveWire.get(id);
    await eda.sch_PrimitiveWire.modify(id, props);
    const after = await eda.sch_PrimitiveWire.get(id);
    written.push({ id, before: dump(before), after: dump(after) });
  } catch (e) { failed.push({ item: it, error: String(e && e.message || e) }); }
}
await saveSch();
return { deleted, updated: written.length, written, failed };
"""

SCH_BUSES = """
const written = [], failed = [];
if (a.action === 'delete') {
  const ids = Array.isArray(a.ids) ? a.ids : [];
  const del = ids.length ? ids : [];
  if (del.length) await eda.sch_PrimitiveBus.delete(del);
  await saveSch();
  return { deleted: del, failed };
}
const items = Array.isArray(a.items) ? a.items : [];
for (const it of items) {
  try {
    if (it.primitiveId || it.id) {
      const props = {};
      for (const k of ['busName','line','color','lineWidth','lineType']) if (it[k] !== undefined) props[k] = it[k];
      const o = await eda.sch_PrimitiveBus.modify(it.primitiveId || it.id, props);
      written.push({ id: ID(o), action: 'modify' });
    } else {
      const o = await eda.sch_PrimitiveBus.create(it.busName || it.name || it.net || '', it.line || it.points,
        it.color || null, it.lineWidth != null ? Number(it.lineWidth) : null, it.lineType || null);
      written.push({ id: ID(o), action: 'create', busName: it.busName || it.name || it.net || '' });
    }
  } catch (e) { failed.push({ item: it, error: String(e && e.message || e) }); }
}
await saveSch();
return { written, failed };
"""

SCH_GRAPHICS = """
const items = Array.isArray(a.items) ? a.items : [];
const deleted = [], written = [], failed = [];
const ident = await schIdentity();
if (a.action === 'delete' || a.action === 'remove') {
  const ids = Array.isArray(a.ids) ? a.ids : [];
  const type = String(a.type || a.shape || '').toLowerCase();
  const delCanvas = async (cls, list) => {
    if (!cls || typeof cls.delete !== 'function' || !list.length) return false;
    try { await cls.delete(list); return true; } catch (e) { return false; }
  };
  const delSource = async (cls, list) => {
    if (!list.length) return;
    if (!cls) throw new Error('当前 EDA 版本不支持该图元的 Source 删除');
    for (const id of list) {
      const r = await cls.remove(Object.assign({}, ident, { primitiveId: id }));
      if (r && r.ok === false) throw new Error((r.error && (r.error.message || r.error.code)) || '删除图元失败');
    }
  };
  const byType = {
    arc: async (l) => { if (!(await delCanvas(eda.sch_PrimitiveArc, l))) await delSource(eda.sch_SourcePrimitiveArc, l); },
    object: async (l) => { if (!(await delCanvas(eda.sch_PrimitiveObject, l))) throw new Error('sch_PrimitiveObject.delete 不可用'); },
    circle: async (l) => { await delSource(eda.sch_SourcePrimitiveCircle, l); },
    polygon: async (l) => { await delSource(eda.sch_SourcePrimitivePolygon, l); },
    rectangle: async (l) => { await delSource(eda.sch_SourcePrimitiveRectangle, l); }
  };
  let remaining = ids;
  try {
    if (type && byType[type]) {
      await byType[type](ids);
      remaining = [];
    } else {
      const tryOrder = ['arc','object','circle','polygon','rectangle'];
      for (const t of tryOrder) {
        if (!remaining.length) break;
        try { await byType[t](remaining); remaining = []; } catch (e) { failed.push({ type: t, error: String(e && e.message || e) }); }
      }
    }
  } catch (e) { failed.push({ type: type || 'shape', error: String(e && e.message || e) }); }
  try { await eda.sch_SourceDocument.waitForPersistReady({ projectId: ident.projectId, timeoutMs: 60000 }); } catch (e) {}
  await saveSch();
  return { deleted: ids, remaining, failed };
}
for (const it of items) {
  try {
    const type = String(it.type || 'arc').toLowerCase();
    if (type === 'arc') {
      const o = await eda.sch_PrimitiveArc.create(
        Number(it.startX), Number(it.startY), Number(it.referenceX), Number(it.referenceY),
        Number(it.endX), Number(it.endY), it.color || null, it.fillColor || null,
        it.lineWidth != null ? Number(it.lineWidth) : null, it.lineType || null);
      written.push({ type, id: ID(o) });
    } else if (type === 'circle') {
      const opts = Object.assign({}, ident, it);
      delete opts.type;
      const r = await eda.sch_SourcePrimitiveCircle.add(opts);
      if (r && r.ok === false) throw new Error((r.error && (r.error.message || r.error.code)) || '添加圆失败');
      written.push({ type, result: r && r.value });
    } else if (type === 'polygon') {
      const opts = Object.assign({}, ident, it);
      delete opts.type;
      const r = await eda.sch_SourcePrimitivePolygon.add(opts);
      if (r && r.ok === false) throw new Error((r.error && (r.error.message || r.error.code)) || '添加多边形失败');
      written.push({ type, result: r && r.value });
    } else if (type === 'rectangle') {
      const opts = { projectId: ident.projectId, schematicName: ident.schematicName, pageName: it.pageName || ident.pageName,
        x: Number(it.x), y: Number(it.y), width: Number(it.width), height: Number(it.height) };
      if (it.rotation != null) opts.rotation = Number(it.rotation);
      const r = await eda.sch_SourcePrimitiveRectangle.add(opts);
      if (r && r.ok === false) throw new Error((r.error && (r.error.message || r.error.code)) || '添加矩形失败');
      written.push({ type, result: r && r.value });
    } else if (type === 'object') {
      const o = await eda.sch_PrimitiveObject.create(it);
      written.push({ type, id: ID(o) });
    } else {
      throw new Error('未知图形类型: ' + type);
    }
  } catch (e) { failed.push({ item: it, error: String(e && e.message || e) }); }
}
await saveSch();
return { written, failed };
"""

SCH_PORTS = """
const items = Array.isArray(a.items) ? a.items : [];
const written = [], failed = [];
for (const it of items) {
  try {
    let o;
    const kind = String(it.kind || it.type || 'port').toLowerCase();
    if (kind === 'short' || kind === 'short_circuit' || kind === 'shortcircuit') {
      o = await eda.sch_PrimitiveComponent.createShortCircuitFlag(Number(it.x), Number(it.y), it.rotation != null ? Number(it.rotation) : 0, !!it.mirror);
    } else {
      o = await eda.sch_PrimitiveComponent.createNetPort(String(it.direction || 'IN').toUpperCase(), String(it.net || ''), Number(it.x), Number(it.y), it.rotation != null ? Number(it.rotation) : 0, !!it.mirror);
    }
    written.push({ id: ID(o), kind, net: it.net || null });
  } catch (e) { failed.push({ item: it, error: String(e && e.message || e) }); }
}
await saveSch();
return { written, failed };
"""

SCH_INSERT_CBB = """
const ident = await schIdentity();
const items = Array.isArray(a.items) ? a.items : [a];
const written = [], failed = [];
for (const it of items) {
  try {
    const opts = Object.assign({}, ident, it);
    delete opts.mode;
    const mode = String(it.mode || (it.symbolFile || it.symbol_file ? 'symbol' : 'circuit')).toLowerCase();
    let r;
    if (mode === 'symbol') {
      if (opts.symbolFile && !opts.source) opts.source = opts.symbolFile;
      r = await eda.sch_SourcePrimitiveComponent.addCbbSymbolFromFile(opts);
    } else {
      r = await eda.sch_SourcePrimitiveComponent.addCbbCircuitFromFile(opts);
    }
    if (r && r.ok === false) throw new Error((r.error && (r.error.message || r.error.code)) || '插入 CBB 失败');
    written.push({ mode, result: r && r.value });
  } catch (e) { failed.push({ item: it, error: String(e && e.message || e) }); }
}
await saveSch();
return { written, failed };
"""

SCH_FUNCTION_GROUPS = """
const ident = await schIdentity();
const action = String(a.action || 'list');
if (action === 'list' || action === 'get') {
  const r = await eda.sch_SourceDocument.getFunctionGroups(ident);
  if (r && r.ok === false) throw new Error((r.error && (r.error.message || r.error.code)) || '读取功能组失败');
  return { identity: ident, groups: r && r.value !== undefined ? r.value : r };
}
if (action === 'transform' || action === 'move' || action === 'rotate') {
  const r = await eda.sch_SourceDocument.transformFunctionGroup(Object.assign({}, ident, a.group || a.options || {}));
  if (r && r.ok === false) throw new Error((r.error && (r.error.message || r.error.code)) || '变换功能组失败');
  await saveSch();
  return { action, result: r && r.value };
}
if (action === 'remove' || action === 'delete') {
  const r = await eda.sch_SourceDocument.removeFunctionGroup(Object.assign({}, ident, a.group || a.options || {}));
  if (r && r.ok === false) throw new Error((r.error && (r.error.message || r.error.code)) || '删除功能组失败');
  await saveSch();
  return { action, result: r && r.value };
}
throw new Error('action 应为 list/transform/remove');
"""

SCH_RECT_EDIT = """
const action = String(a.action || 'add');
const ident = await schIdentity();
if (action === 'add' || action === 'create') {
  const items = Array.isArray(a.items) ? a.items : [a];
  const written = [], failed = [];
  for (const it of items) {
    try {
      const opts = { projectId: ident.projectId, schematicName: ident.schematicName, pageName: it.pageName || ident.pageName,
        x: Number(it.x), y: Number(it.y), width: Number(it.width), height: Number(it.height) };
      if (it.rotation != null) opts.rotation = Number(it.rotation);
      const r = await eda.sch_SourcePrimitiveRectangle.add(opts);
      if (r && r.ok === false) throw new Error((r.error && (r.error.message || r.error.code)) || '添加矩形失败');
      written.push({ result: r && r.value });
    } catch (e) { failed.push({ item: it, error: String(e && e.message || e) }); }
  }
  try { await eda.sch_SourceDocument.waitForPersistReady({ projectId: ident.projectId, timeoutMs: 60000 }); } catch (e) {}
  await saveSch();
  return { written, failed };
}
if (action === 'modify' || action === 'edit') {
  const items = Array.isArray(a.items) ? a.items : [];
  const written = [], failed = [];
  for (const it of items) {
    try {
      const id = it.primitiveId || it.id;
      if (!id) throw new Error('缺少 primitiveId/id');
      if (typeof eda.sch_PrimitiveRectangle.modify !== 'function') throw new Error('当前 EDA 版本没有 sch_PrimitiveRectangle.modify，请删除后重建矩形');
      const props = {};
      for (const k of ['x','y','width','height','color','fillColor','lineWidth','lineType','primitiveLock']) if (it[k] !== undefined) props[k] = it[k];
      const o = await eda.sch_PrimitiveRectangle.modify(id, props);
      written.push({ id, after: dump(o) });
    } catch (e) { failed.push({ item: it, error: String(e && e.message || e) }); }
  }
  await saveSch();
  return { written, failed };
}
if (action === 'delete' || action === 'remove') {
  const ids = Array.isArray(a.ids) ? a.ids : [];
  if (!ids.length) throw new Error('缺少 ids');
  const deleted = [], failed = [];
  for (const id of ids) {
    try {
      const r = await eda.sch_SourcePrimitiveRectangle.remove(Object.assign({}, ident, { primitiveId: id }));
      if (r && r.ok === false) throw new Error((r.error && (r.error.message || r.error.code)) || '删除矩形失败');
      deleted.push(id);
    } catch (e) { failed.push({ id, error: String(e && e.message || e) }); }
  }
  try { await eda.sch_SourceDocument.waitForPersistReady({ projectId: ident.projectId, timeoutMs: 60000 }); } catch (e) {}
  await saveSch();
  return { deleted, failed };
}
throw new Error('action 应为 add/modify/delete');
"""

# ---------------------------------------------------------------- PCB edit

PCB_MODIFY_TRACKS = """
const action = String(a.action || (a.items ? 'modify' : 'delete'));
const cls = { line: eda.pcb_PrimitiveLine, polyline: eda.pcb_PrimitivePolyline, arc: eda.pcb_PrimitiveArc };
const guessType = (it) => {
  const t = String(it.type || a.type || '').toLowerCase();
  if (t === 'line' || t === 'polyline' || t === 'arc') return t;
  if (it.arcAngle != null) return 'arc';
  if (it.polygon || it.points || it.outline) return 'polyline';
  return a.type ? String(a.type).toLowerCase() : 'line';
};
const deleted = [], written = [], failed = [];
if (action === 'delete' || action === 'remove') {
  const ids = (Array.isArray(a.ids) ? a.ids.slice() : (a.ids ? [a.ids] : [])).map(String);
  if (!ids.length) throw new Error('delete 需要 ids（走线 primitiveId 列表，通常来自 pcb_add_tracks 返回的 added[].ids）');
  // 关键：同一 id 只在它真正所属的图元类型上删一次。
  // 旧实现把整串 id 依次丢给 line/polyline/arc，删完 line 再用这串 id 去 polyline/arc 删必然报错，
  // 触发 groupEnd(rollback=true) 把已删的线又整批回滚——这才是“自己画的线删不掉”的根因。
  const order = a.type ? [String(a.type).toLowerCase()] : ['line', 'polyline', 'arc'];
  const gid = await groupBegin('cortexia-modify-tracks-delete');
  const skipped = [];
  for (const id of ids) {
    let done = false;
    const errs = [];
    for (const t of order) {
      const c = cls[t];
      if (!c || !c.delete) continue;
      let exists = null;
      if (c.get) { try { exists = !!(await c.get(id)); } catch (e) { exists = null; } }
      if (exists === false) continue;        // 明确不属于这个类型，换下一个
      try { await c.delete([id]); done = true; break; }
      catch (e) { errs.push({ type: t, error: String(e && e.message || e) }); }
    }
    if (done) deleted.push(id);
    else if (errs.length) failed.push({ id, errors: errs });
    else skipped.push(id);                 // 三类都查不到该 id，视为已不存在
  }
  // best-effort：只要删掉任何一条就提交，不因为个别 id 找不到/类型不符把整批回滚
  const rb = (deleted.length === 0 && failed.length > 0);
  await groupEnd(gid, rb);
  if (rb) failed.length = 0;
  await savePcb();
  return { deleted, skipped, failed, rolledBack: rb, total: ids.length };
}
const items = Array.isArray(a.items) ? a.items : [];
const gid = await groupBegin('cortexia-modify-tracks');
for (const it of items) {
  try {
    const id = it.primitiveId || it.id;
    if (!id) throw new Error('缺少 primitiveId/id');
    const type = guessType(it);
    const c = cls[type];
    if (!c) throw new Error('未知类型: ' + type);
    const props = {};
    if (type === 'line') {
      for (const k of ['net','layer','startX','startY','endX','endY','lineWidth','primitiveLock']) if (it[k] !== undefined) props[k] = (k === 'layer' ? L(it[k]) : it[k]);
      if (it.width != null && props.lineWidth == null) props.lineWidth = it.width;
      if (Array.isArray(it.points) && it.points.length >= 2) {
        props.startX = Number(it.points[0][0]); props.startY = Number(it.points[0][1]);
        props.endX = Number(it.points[1][0]); props.endY = Number(it.points[1][1]);
      }
    } else if (type === 'polyline') {
      for (const k of ['net','layer','lineWidth','primitiveLock']) if (it[k] !== undefined) props[k] = (k === 'layer' ? L(it[k]) : it[k]);
      if (it.width != null && props.lineWidth == null) props.lineWidth = it.width;
      const poly = polyFrom(it);
      if (poly) props.polygon = poly;
    } else if (type === 'arc') {
      for (const k of ['net','layer','startX','startY','endX','endY','arcAngle','lineWidth','interactiveMode','primitiveLock']) if (it[k] !== undefined) props[k] = (k === 'layer' ? L(it[k]) : it[k]);
    }
    const before = await c.get(id);
    await c.modify(id, props);
    const after = await c.get(id);
    written.push({ id, type, before: dump(before), after: dump(after) });
  } catch (e) { failed.push({ item: it, error: String(e && e.message || e) }); }
}
const rb = failed.length > 0;
await groupEnd(gid, rb);
if (!rb) await savePcb();
return { updated: rb ? 0 : written.length, written: rb ? [] : written, failed, rolledBack: rb };
"""

PCB_REMOVE_COMPONENTS = """
const designators = Array.isArray(a.designators) ? a.designators.map(String) : (a.designator ? [String(a.designator)] : []);
const ids = Array.isArray(a.ids) ? a.ids.map(String) : (a.id ? [String(a.id)] : []);
const comps = (await eda.pcb_PrimitiveComponent.getAll()) || [];
const targets = [];
for (const c of comps) {
  const cid = ID(c);
  const des = String(P(c, 'Designator', 'designator') || '');
  if (ids.includes(String(cid)) || designators.includes(des)) targets.push({ id: String(cid), designator: des });
}
if (!targets.length) return { removed: [], not_found: { designators, ids }, error: '没有匹配的器件' };
const gid = await groupBegin('cortexia-remove-components');
let ok = false;
try { ok = await eda.pcb_PrimitiveComponent.delete(targets.map(t => t.id)); }
catch (e) { await groupEnd(gid, true); throw e; }
if (!ok) { await groupEnd(gid, true); throw new Error('删除器件失败'); }
await groupEnd(gid, false);
await savePcb();
const removedDes = new Set(targets.map(t => t.designator));
return { removed: targets, not_found: designators.filter(d => !removedDes.has(d)) };
"""

PCB_KEEPOUT = r"""
const action = String(a.action || 'list');
const ruleNames = { component: 2, komponent: 2, track: 5, wire: 5, routing: 5, fill: 6, fills: 6, pour: 7, pours: 7, via: 8 };
const ruleTypes = (v) => {
  if (v == null) return undefined;
  const arr = Array.isArray(v) ? v : String(v).split(/[,;\s]+/);
  return arr.map(x => typeof x === 'number' ? x : (ruleNames[String(x).toLowerCase()] != null ? ruleNames[String(x).toLowerCase()] : Number(x)));
};
if (action === 'list' || action === 'get') {
  const arr = (await eda.pcb_PrimitiveRegion.getAll()) || [];
  const items = arr.map(o => Object.assign(dump(o), { id: ID(o), ruleType: P(o, 'RuleType', 'ruleType') }));
  return { count: items.length, items: items.slice(0, Number(a.limit) || 200) };
}
if (action === 'delete' || action === 'remove') {
  const ids = Array.isArray(a.ids) ? a.ids : (a.ids ? [a.ids] : []);
  if (!ids.length) throw new Error('缺少 ids');
  const gid = await groupBegin('cortexia-keepout-delete');
  const ok = await eda.pcb_PrimitiveRegion.delete(ids);
  await groupEnd(gid, !ok);
  if (!ok) throw new Error('删除区域失败');
  await savePcb();
  return { deleted: ids };
}
if (action === 'modify' || action === 'edit') {
  const items = Array.isArray(a.items) ? a.items : [];
  const written = [], failed = [];
  for (const it of items) {
    try {
      const id = it.primitiveId || it.id;
      if (!id) throw new Error('缺少 primitiveId/id');
      const props = {};
      if (it.layer !== undefined) props.layer = L(it.layer);
      if (it.ruleType !== undefined || it.rule_type !== undefined) props.ruleType = ruleTypes(it.ruleType !== undefined ? it.ruleType : it.rule_type);
      if (it.regionName !== undefined || it.name !== undefined) props.regionName = it.regionName !== undefined ? it.regionName : it.name;
      if (it.lineWidth !== undefined) props.lineWidth = Number(it.lineWidth);
      if (it.primitiveLock !== undefined) props.primitiveLock = !!it.primitiveLock;
      const poly = polyFrom(it);
      if (poly) props.complexPolygon = poly;
      const before = await eda.pcb_PrimitiveRegion.get(id);
      await eda.pcb_PrimitiveRegion.modify(id, props);
      const after = await eda.pcb_PrimitiveRegion.get(id);
      written.push({ id, before: dump(before), after: dump(after) });
    } catch (e) { failed.push({ item: it, error: String(e && e.message || e) }); }
  }
  await savePcb();
  return { updated: written.length, written, failed };
}
const items = Array.isArray(a.items) ? a.items : [];
const written = [], failed = [];
const gid = await groupBegin('cortexia-keepout-create');
for (const it of items) {
  try {
    const poly = polyFrom(it);
    if (!poly) throw new Error('需要 rect / polygon / outline / points');
    const rt = ruleTypes(it.ruleType !== undefined ? it.ruleType : it.rule_type) || [5, 6, 7];
    const o = await eda.pcb_PrimitiveRegion.create(L(it.layer !== undefined ? it.layer : 'top', 'top'), poly, rt,
      it.regionName || it.name || '', it.lineWidth != null ? Number(it.lineWidth) : undefined, !!it.primitiveLock);
    written.push({ id: ID(o), ruleType: rt, regionName: it.regionName || it.name || '' });
  } catch (e) { failed.push({ item: it, error: String(e && e.message || e) }); }
}
const rb = failed.length > 0;
await groupEnd(gid, rb);
if (!rb) await savePcb();
return { created: rb ? [] : written, failed, rolledBack: rb };
"""

PCB_POUR = r"""
const action = String(a.action || 'list');
// —— 铺铜实铜诊断公共工具：区分「有边框没铜」和「有铜没连通」，不再靠猜 ——
const parseCP = (cp) => {
  const pts = []; if (!cp) return pts; let i = 0;
  while (i < cp.length) {
    if (cp[i] === 'ARC') { i += 2; continue; }
    if (typeof cp[i] === 'string') { i += 1; continue; }
    pts.push([Number(cp[i]), Number(cp[i + 1])]); i += 2;
  }
  return pts;
};
const polyBBox = (pts) => {
  if (!pts.length) return null;
  let mnx = 1e18, mny = 1e18, mxx = -1e18, mxy = -1e18;
  for (const p of pts) { mnx = Math.min(mnx, p[0]); mny = Math.min(mny, p[1]); mxx = Math.max(mxx, p[0]); mxy = Math.max(mxy, p[1]); }
  return { minX: +mnx.toFixed(2), minY: +mny.toFixed(2), maxX: +mxx.toFixed(2), maxY: +mxy.toFixed(2) };
};
const polyArea = (pts) => { let s = 0; for (let k = 0; k < pts.length; k++) { const p = pts[k], q = pts[(k + 1) % pts.length]; s += p[0] * q[1] - q[0] * p[1]; } return Math.abs(s) / 2; };
const fillGeom = (f) => {
  let raw = null;
  try {
    if (f && f.path && f.path.complexPolygon) raw = f.path.complexPolygon;
    else if (f && typeof f.getState_Polygon === 'function') raw = f.getState_Polygon();
    else if (f && f.complexPolygon) raw = f.complexPolygon;
    else if (Array.isArray(f)) raw = f;
  } catch (e) {}
  let pts = [];
  try {
    if (Array.isArray(raw) && raw.length && Array.isArray(raw[0])) {
      // 填充的 complexPolygon 是「多边形数组」：[外轮廓, 洞1, 洞2, ...]，每个多边形是 token 数组
      for (const poly of raw) pts = pts.concat(parseCP(poly));
    } else if (raw) {
      pts = parseCP(raw);
    }
  } catch (e) {}
  // 填充几何坐标单位是 0.1mm，×10 换算到 mil 才能和板框/焊盘坐标比较
  pts = pts.map(p => [p[0] * 10, p[1] * 10]);
  return { bbox: polyBBox(pts), area: pts.length ? +polyArea(pts).toFixed(1) : 0 };
};
const pourFills = async (p) => {
  let fills = [];
  try {
    const cr = (p && typeof p.getCopperRegion === 'function') ? await p.getCopperRegion() : null;
    if (cr && typeof cr.getState_PourFills === 'function') fills = cr.getState_PourFills() || [];
  } catch (e) { return { count: null, error: String((e && e.message) || e).slice(0, 90), bbox: null, area: 0 }; }
  let bb = null, area = 0;
  for (const f of fills) {
    const g = fillGeom(f);
    if (g.bbox) {
      if (!bb) bb = { minX: 1e18, minY: 1e18, maxX: -1e18, maxY: -1e18 };
      bb.minX = Math.min(bb.minX, g.bbox.minX); bb.minY = Math.min(bb.minY, g.bbox.minY);
      bb.maxX = Math.max(bb.maxX, g.bbox.maxX); bb.maxY = Math.max(bb.maxY, g.bbox.maxY);
    }
    area += g.area;
  }
  if (bb) { bb.minX = +bb.minX.toFixed(2); bb.minY = +bb.minY.toFixed(2); bb.maxX = +bb.maxX.toFixed(2); bb.maxY = +bb.maxY.toFixed(2); }
  return { count: fills.length, bbox: bb, area: +area.toFixed(1) };
};
const boardBoxJS = async () => {
  try {
    const pls = (await eda.pcb_PrimitivePolyline.getAll() || []).filter(p => p.getState_Layer() === 11);
    let bb = null, bestA = -1, hw = 0;
    for (const p of pls) {
      let b = null; try { b = await eda.pcb_Primitive.getPrimitivesBBox([p.getState_PrimitiveId()]); } catch (e) {}
      if (!b) continue;
      const ar = (b.maxX - b.minX) * (b.maxY - b.minY);
      if (ar > bestA) { bestA = ar; bb = b; try { const lw = p.getState_LineWidth ? Number(p.getState_LineWidth()) : 0; if (lw > 0) hw = lw / 2; } catch (e) {} }
    }
    if (!bb) return null;
    return { minX: +(bb.minX + hw).toFixed(2), minY: +(bb.minY + hw).toFixed(2), maxX: +(bb.maxX - hw).toFixed(2), maxY: +(bb.maxY - hw).toFixed(2) };
  } catch (e) { return null; }
};
const insideBox = (bb, box, tol) => {
  if (!bb || !box) return null;
  tol = tol == null ? 2 : tol;
  return bb.minX >= box.minX - tol && bb.minY >= box.minY - tol && bb.maxX <= box.maxX + tol && bb.maxY <= box.maxY + tol;
};
const pourRow = async (p, box) => {
  const f = await pourFills(p);
  return { id: ID(p), name: P(p, 'PourName', 'name') || '', net: P(p, 'Net', 'net') || '', layer: P(p, 'Layer', 'layer'),
           fill_count: f.count, fill_bbox: f.bbox, fill_area: f.area, inside_board: insideBox(f.bbox, box, 2), fill_error: f.error };
};
const drcDisconnects = async () => {
  let res;
  try { res = await eda.pcb_Drc.check(true, false, true); } catch (e) { return { error: String((e && e.message) || e) }; }
  const items = [];
  const getNet = (n) => { try { const ed = n.explanation && n.explanation.errData; return (ed && ed.net) || n.net || ''; } catch (e) { return ''; } };
  const walk = (nodes) => {
    for (const n of (nodes || [])) {
      if (Array.isArray(n.list) && n.list.length) { walk(n.list); continue; }
      const rule = String(n.ruleName || n.errorType || n.name || '');
      const exp = n.explanation;
      const msg = typeof exp === 'string' ? exp : ((exp && (exp.str || exp.message)) || '');
      items.push({ rule, net: getNet(n), txt: (rule + ' ' + msg).toLowerCase() });
    }
  };
  walk(Array.isArray(res) ? res : []);
  const isConn = (t) => /unconnect|not connect|未连接|断连|routing|connect/.test(t);
  const conn = items.filter(x => isConn(x.txt));
  const byNet = {}; for (const x of conn) { const k = x.net || '(no net)'; byNet[k] = (byNet[k] || 0) + 1; }
  return { total: items.length, unconnected: conn.length, by_net: byNet, sample: conn.slice(0, 6).map(x => ({ rule: x.rule, net: x.net })) };
};
const rebuildLayers = async (layer) => {
  let result;
  if (layer != null && typeof eda.pcb_PrimitivePour.rebuildCopperRegionsByLayer === 'function') {
    result = await eda.pcb_PrimitivePour.rebuildCopperRegionsByLayer([layer]);
  } else {
    result = await eda.pcb_PrimitivePour.rebuildAllCopperRegions();
  }
  let n = Array.isArray(result) ? result.length : result;
  // 按层重建可能返回空数组（该版本接口对单层不生效），退回全量重建，避免误判成“没实铜”
  if (!n) {
    try {
      const r2 = await eda.pcb_PrimitivePour.rebuildAllCopperRegions();
      const n2 = Array.isArray(r2) ? r2.length : r2;
      if (n2) { n = n2; result = r2; }
    } catch (e) {}
  }
  await savePcb();
  return n;
};
const allPourRows = async () => {
  const box = await boardBoxJS();
  const all = (await eda.pcb_PrimitivePour.getAll()) || [];
  const rows = []; for (const p of all) rows.push(await pourRow(p, box));
  return { box, rows };
};

if (action === 'list' || action === 'get') {
  const arr = (await eda.pcb_PrimitivePour.getAll()) || [];
  const lim = Number(a.limit) || 200;
  const { box, rows } = await allPourRows();
  return { count: arr.length, board: box, items: rows.slice(0, lim),
           pours_without_fill: rows.filter(r => r.fill_count === 0).length,
           pours_unknown: rows.filter(r => r.fill_count == null).length,
           pours_out_of_board: rows.filter(r => r.inside_board === false).length };
}
if (action === 'status' || action === 'verify') {
  const { box, rows } = await allPourRows();
  const nofill = rows.filter(r => r.fill_count === 0);
  const unknown = rows.filter(r => r.fill_count == null);
  const outboard = rows.filter(r => r.inside_board === false);
  const out = { board: box, count: rows.length, items: rows,
    pours_without_fill: nofill.length, pours_unknown: unknown.length, pours_out_of_board: outboard.length,
    summary: (rows.length === 0 ? '没有铺铜' :
      (nofill.length ? '有铺铜但无实铜（rebuild 可能没生效或坐标/净空问题）'
                     : (outboard.length ? '有实铜但落在板框外（坐标方向可疑）'
                                        : (unknown.length ? '部分铺铜读不到实铜（getCopperRegion 不可用，需换方式确认）'
                                                          : '铺铜有实铜且在板框内')))) };
  if (a.check_drc || a.verify) out.drc = await drcDisconnects();
  return out;
}
if (action === 'rebuild') {
  const layer = a.layer !== undefined ? L(a.layer) : null;
  const region_count = await rebuildLayers(layer);
  const { box, rows } = await allPourRows();
  const out = { rebuilt: true, layer, region_count,
    fills_total: rows.reduce((s, r) => s + (r.fill_count || 0), 0),
    pours: rows, pours_without_fill: rows.filter(r => r.fill_count === 0).map(r => ({ id: r.id, net: r.net, layer: r.layer })) };
  if (a.check_drc || a.verify) out.drc = await drcDisconnects();
  return out;
}
if (action === 'connect_check' || action === 'verify_connect') {
  const before = await drcDisconnects();
  const layer = a.layer !== undefined ? L(a.layer) : null;
  await rebuildLayers(layer);
  const after = await drcDisconnects();
  const { box, rows } = await allPourRows();
  return { rebuilt: true, layer, before, after,
    unconnected_delta: (after.unconnected || 0) - (before.unconnected || 0),
    pours: rows, pours_without_fill: rows.filter(r => r.fill_count === 0).length,
    note: 'rebuilt 后仍断连 → 连接方式/热焊问题，用 pcb_drc_config set_pour_connect；无实铜 → 坐标或净空问题' };
}
if (action === 'delete' || action === 'remove') {
  let ids = Array.isArray(a.ids) ? a.ids.slice() : (a.ids ? [a.ids] : []);
  if (!ids.length && (a.net || a.layer !== undefined)) {
    const arr = (await eda.pcb_PrimitivePour.getAll()) || [];
    for (const o of arr) {
      if (a.net && P(o, 'Net', 'net') !== a.net) continue;
      if (a.layer !== undefined && P(o, 'Layer', 'layer') !== L(a.layer)) continue;
      ids.push(ID(o));
    }
  }
  if (!ids.length) throw new Error('缺少 ids 或 net/layer');
  const gid = await groupBegin('cortexia-pour-delete');
  const ok = await eda.pcb_PrimitivePour.delete(ids);
  await groupEnd(gid, !ok);
  if (!ok) throw new Error('删除铺铜边框失败');
  await savePcb();
  return { deleted: ids };
}
if (action === 'modify' || action === 'edit') {
  const items = Array.isArray(a.items) ? a.items : [];
  const written = [], failed = [];
  for (const it of items) {
    try {
      const id = it.primitiveId || it.id;
      if (!id) throw new Error('缺少 primitiveId/id');
      const props = {};
      for (const k of ['net','pourFillMethod','preserveSilos','pourName','pourPriority','lineWidth','primitiveLock']) if (it[k] !== undefined) props[k] = it[k];
      if (it.layer !== undefined) props.layer = L(it.layer);
      const poly = polyFrom(it);
      if (poly) props.complexPolygon = poly;
      const before = await eda.pcb_PrimitivePour.get(id);
      await eda.pcb_PrimitivePour.modify(id, props);
      const after = await eda.pcb_PrimitivePour.get(id);
      written.push({ id, before: dump(before), after: dump(after) });
    } catch (e) { failed.push({ item: it, error: String(e && e.message || e) }); }
  }
  await savePcb();
  return { updated: written.length, written, failed };
}
const items = Array.isArray(a.items) ? a.items : [];
if (!items.length) throw new Error('缺少 items');
const nz = (v, d) => (v == null || v === '' || isNaN(Number(v))) ? d : Number(v);
const wantsBoard = items.some(it => String(it.fit || it.fit_to || '').toLowerCase() === 'board');
const boardFit = wantsBoard ? await boardBoxJS() : null;
const written = [], failed = [];
for (const it of items) {
  try {
    const net = String(it.net || '');
    const layer = L(it.layer !== undefined ? it.layer : 'top');
    const fit = String(it.fit || it.fit_to || '').toLowerCase();
    let poly;
    if (fit === 'board') {
      if (!boardFit) throw new Error('没有板框，无法 fit=board');
      const inset = nz(it.inset, 0);
      // 'R' 的 (x, y) 是矩形左上角、板坐标 Y 向上为正，矩形范围是 y-height..y（y 写 minY 会整个落到板框外）
      poly = eda.pcb_MathPolygon.createPolygon(['R', boardFit.minX + inset, boardFit.maxY - inset,
        (boardFit.maxX - boardFit.minX) - 2 * inset, (boardFit.maxY - boardFit.minY) - 2 * inset, 0, 0]);
    } else { poly = polyFrom(it); }
    if (!poly) throw new Error('需要 rect / polygon / outline / points，或 fit=board');
    const method = it.pourFillMethod || it.fillMethod || it.fill_mode || 'solid';
    const o = await eda.pcb_PrimitivePour.create(net, layer, poly, method, it.preserveSilos !== false,
      it.pourName || it.name || '', it.pourPriority != null ? Number(it.pourPriority) : 5,
      it.lineWidth != null ? Number(it.lineWidth) : 10, !!it.primitiveLock);
    const id = ID(o);
    // 立刻重建并读实铜，避免「边框建出来了但没铜」当成成功
    try { await rebuildLayers(layer); } catch (e) {}
    const box = await boardBoxJS();
    const fresh = ((await eda.pcb_PrimitivePour.getAll()) || []).find(p => String(ID(p)) === String(id));
    const f = fresh ? await pourFills(fresh) : { count: null, bbox: null, area: 0 };
    const unknown = (f.count == null);
    const bad = (f.count === 0) || (insideBox(f.bbox, box, 2) === false);
    if (bad) {
      try { await eda.pcb_PrimitivePour.delete([id]); } catch (e) {}
      failed.push({ item: it, id, error: '创建后没有实铜或落在板框外，已删除避免污染', fill_count: f.count,
        fill_bbox: f.bbox, board: box,
        hint: 'rect 的 y 轴方向极易写反；优先用 fit=board 让工具按板框生成，或确认 rect 坐标落在板框内（0..板高）' });
    } else if (unknown) {
      written.push({ id, net, layer, fillMethod: method, fill_count: null, fill_error: f.error, verified: false });
    } else {
      written.push({ id, net, layer, fillMethod: method, fill_count: f.count, fill_bbox: f.bbox, inside_board: insideBox(f.bbox, box, 2), verified: true });
    }
  } catch (e) { failed.push({ item: it, error: String((e && e.message) || e) }); }
}
if (written.length) await savePcb();
return { created: written, failed, rolledBack: false, partial: failed.length > 0 && written.length > 0 };
"""

PCB_MODIFY_VIAS = """
const action = String(a.action || (a.items ? 'modify' : 'delete'));
const deleted = [], written = [], failed = [];
if (action === 'delete' || action === 'remove') {
  let ids = Array.isArray(a.ids) ? a.ids.slice() : (a.ids ? [a.ids] : []);
  if (!ids.length && a.net) {
    const arr = (await eda.pcb_PrimitiveVia.getAll()) || [];
    for (const o of arr) if (P(o, 'Net', 'net') === a.net) ids.push(ID(o));
  }
  if (!ids.length) throw new Error('缺少 ids 或 net');
  const gid = await groupBegin('cortexia-via-delete');
  const ok = await eda.pcb_PrimitiveVia.delete(ids);
  await groupEnd(gid, !ok);
  if (!ok) throw new Error('删除过孔失败');
  await savePcb();
  return { deleted: ids };
}
const items = Array.isArray(a.items) ? a.items : [];
const gid = await groupBegin('cortexia-via-modify');
for (const it of items) {
  try {
    const id = it.primitiveId || it.id;
    if (!id) throw new Error('缺少 primitiveId/id');
    const props = {};
    for (const k of ['net','x','y','holeDiameter','diameter','viaType','designRuleBlindViaName','solderMaskExpansion','primitiveLock']) {
      if (it[k] !== undefined) props[k] = it[k];
    }
    if (it.hole != null && props.holeDiameter == null) props.holeDiameter = Number(it.hole);
    const before = await eda.pcb_PrimitiveVia.get(id);
    await eda.pcb_PrimitiveVia.modify(id, props);
    const after = await eda.pcb_PrimitiveVia.get(id);
    written.push({ id, before: dump(before), after: dump(after) });
  } catch (e) { failed.push({ item: it, error: String(e && e.message || e) }); }
}
const rb = failed.length > 0;
await groupEnd(gid, rb);
if (!rb) await savePcb();
return { updated: rb ? 0 : written.length, written: rb ? [] : written, failed, rolledBack: rb };
"""

PCB_UPDATE_PADS = """
const items = Array.isArray(a.items) ? a.items : [];
const written = [], failed = [];
const fillProps = (it) => {
  const props = {};
  for (const k of ['layer','padNumber','x','y','rotation','pad','net','hole','holeOffsetX','holeOffsetY','holeRotation','metallization','specialPad','solderMaskAndPasteMaskExpansion','heatWelding','primitiveLock']) {
    if (it[k] !== undefined) props[k] = (k === 'layer' ? L(it[k]) : it[k]);
  }
  if (props.pad && Array.isArray(props.pad) && props.pad[0] === 'ELLIPSE') {
    const p = props.pad.slice();
    if (it.width != null) p[1] = Number(it.width);
    if (it.height != null) p[2] = Number(it.height);
    props.pad = p;
  }
  return props;
};
const resolveId = async (it) => {
  if (it.primitiveId || it.id) return it.primitiveId || it.id;
  const des = String(it.designator || '');
  if (!des) return null;
  const comps = (await eda.pcb_PrimitiveComponent.getAll()) || [];
  const comp = comps.find(c => String(P(c, 'Designator', 'designator') || '') === des);
  if (!comp) return null;
  const pins = (await eda.pcb_PrimitiveComponent.getAllPinsByPrimitiveId(ID(comp))) || [];
  for (const p of pins) {
    const pn = String(P(p, 'PadNumber', 'padNumber') || P(p, 'Number', 'number') || '');
    if (String(it.padNumber || it.number || '') === pn) return ID(p) || P(p, 'PrimitiveId', 'primitiveId');
  }
  return null;
};
const gid = await groupBegin('cortexia-update-pads');
for (const it of items) {
  try {
    const id = await resolveId(it);
    if (!id) throw new Error('缺少 primitiveId/id，或无法按 designator+padNumber 定位焊盘');
    const props = fillProps(it);
    const before = await eda.pcb_PrimitivePad.get(id);
    await eda.pcb_PrimitivePad.modify(id, props);
    const after = await eda.pcb_PrimitivePad.get(id);
    written.push({ id, before: dump(before), after: dump(after) });
  } catch (e) { failed.push({ item: it, error: String(e && e.message || e) }); }
}
const rb = failed.length > 0;
await groupEnd(gid, rb);
if (!rb) await savePcb();
return { updated: rb ? 0 : written.length, written: rb ? [] : written, failed, rolledBack: rb };
"""

PCB_UPDATE_COMPONENTS = """
const items = Array.isArray(a.items) ? a.items : [];
const written = [], failed = [];
const comps = (await eda.pcb_PrimitiveComponent.getAll()) || [];
const byDes = new Map();
for (const c of comps) byDes.set(String(P(c, 'Designator', 'designator') || ''), c);
const gid = await groupBegin('cortexia-update-components');
for (const it of items) {
  try {
    const id = it.primitiveId || it.id || (byDes.get(String(it.designator || '')) ? ID(byDes.get(String(it.designator || ''))) : null);
    if (!id) throw new Error('缺少 primitiveId/id/designator');
    const props = {};
    const src = it.props || it;
    for (const k of ['x','y','rotation','layer','designator','componentName','footprintName','value','primitiveLock']) {
      if (src[k] !== undefined) props[k] = (k === 'layer' ? L(src[k]) : src[k]);
    }
    if (props.layer !== undefined && !(props.layer === 1 || props.layer === 2)) throw new Error('器件层只能是 top(1) 或 bottom(2)');
    const before = await eda.pcb_PrimitiveComponent.get(id);
    await eda.pcb_PrimitiveComponent.modify(id, props);
    const after = await eda.pcb_PrimitiveComponent.get(id);
    written.push({ id, before: dump(before), after: dump(after) });
  } catch (e) { failed.push({ item: it, error: String(e && e.message || e) }); }
}
const rb = failed.length > 0;
await groupEnd(gid, rb);
if (!rb) await savePcb();
return { updated: rb ? 0 : written.length, written: rb ? [] : written, failed, rolledBack: rb };
"""

PCB_QUERY = """
const type = String(a.type || '').toLowerCase();
const out = { items: [], count: 0 };
const norm = (x) => typeof x === 'string' ? x : ID(x);
const classes = {
  component: eda.pcb_PrimitiveComponent, pad: eda.pcb_PrimitivePad, line: eda.pcb_PrimitiveLine,
  track: eda.pcb_PrimitiveLine, polyline: eda.pcb_PrimitivePolyline, arc: eda.pcb_PrimitiveArc,
  via: eda.pcb_PrimitiveVia, text: eda.pcb_PrimitiveString, string: eda.pcb_PrimitiveString,
  pour: eda.pcb_PrimitivePour, region: eda.pcb_PrimitiveRegion, fill: eda.pcb_PrimitiveFill,
  dimension: eda.pcb_PrimitiveDimension, image: eda.pcb_PrimitiveImage, object: eda.pcb_PrimitiveObject,
  attribute: eda.pcb_PrimitiveAttribute, poured: eda.pcb_PrimitivePoured
};
if (a.net) {
  const arr = (await eda.pcb_Net.getAllPrimitivesByNet(String(a.net))) || [];
  out.items = arr.map(o => Object.assign(dump(o), { id: ID(o) || o.id || o.primitiveId || o.globalIndex }));
  out.count = out.items.length;
  return out;
}
if (a.query && typeof a.query === 'object') {
  const r = await eda.pcb_Primitive.findPrimitives(a.query);
  if (Array.isArray(r)) out.items = r;
  else if (r) { out.items = r.items || []; out.hasMore = r.hasMore; out.nextCursor = r.nextCursor; out.total = r.total; }
  out.count = out.items.length;
  return out;
}
if (a.point) {
  const o = await eda.pcb_Document.getPrimitiveAtPoint(Number(a.point.x), Number(a.point.y));
  if (o) { out.items = [Object.assign(dump(o), { id: ID(o) })]; out.count = 1; }
  return out;
}
if (a.region || a.rect) {
  const r = a.region || a.rect;
  const pick = (...keys) => { for (const k of keys) { if (r[k] != null && r[k] !== '') return Number(r[k]); } return NaN; };
  const left = pick('left', 'x', 'minX', 'x1');
  const top = pick('top', 'y', 'minY', 'y1');
  let right = pick('right', 'maxX', 'x2');
  let bottom = pick('bottom', 'maxY', 'y2');
  if (!isFinite(right)) right = left + Number(r.w || r.width || 0);
  if (!isFinite(bottom)) bottom = top + Number(r.h || r.height || 0);
  if (![left, top, right, bottom].every(v => isFinite(v))) {
    throw new Error('区域查询需要 left/top/right/bottom、x/y/w/h 或 minX/minY/maxX/maxY 数值');
  }
  let arr = null;
  try { arr = await eda.pcb_Document.getPrimitivesInRegion(left, right, top, bottom, !!r.leftToRight); } catch (e) { arr = null; }
  if (!Array.isArray(arr)) {
    // getPrimitivesInRegion 参数版本不兼容时退回按包围盒过滤，保证区域诊断可用
    const picked = [];
    const order = type ? [type] : ['component','pad','line','polyline','arc','via','string','pour','region','fill'];
    for (const name of order) {
      const c = classes[name];
      if (!c || !c.getAll) continue;
      let all = []; try { all = (await c.getAll()) || []; } catch (e) { continue; }
      for (const o of all) {
        let pid = null; try { pid = o.getState_PrimitiveId(); } catch (e) {}
        if (!pid) continue;
        let bb = null;
        try { bb = await eda.pcb_Primitive.getPrimitivesBBox([pid]); } catch (e) {}
        if (!bb) continue;
        if (bb.maxX < left || bb.minX > right || bb.maxY < top || bb.minY > bottom) continue;
        picked.push(Object.assign(dump(o), { id: ID(o), type: name }));
      }
    }
    arr = picked;
  }
  out.items = arr.map(o => (o && o.id ? Object.assign({}, o) : Object.assign(dump(o), { id: ID(o) })));
  out.count = out.items.length;
  const limR = Number(a.limit) || 500;
  out.truncated = out.count > limR;
  out.items = out.items.slice(0, limR);
  return out;
}
const names = type ? [type] : ['component','line','polyline','arc','via','string','pour','region','fill','dimension','image','object'];
const wantIds = a.id ? [a.id] : (Array.isArray(a.ids) ? a.ids.slice() : (a.ids ? [a.ids] : null));
if (wantIds) {
  for (const name of names) {
    const c = classes[name];
    if (!c || !c.get) continue;
    for (const id of wantIds) {
      try { const o = await c.get(String(id)); if (o) out.items.push(Object.assign(dump(o), { id: ID(o) || id, type: name })); } catch (e) {}
    }
  }
  out.count = out.items.length;
  out.items = out.items.slice(0, Number(a.limit) || 500);
  return out;
}
for (const name of names) {
  const c = classes[name];
  if (!c || !c.getAll) continue;
  let arr = [];
  try { arr = (await c.getAll()) || []; } catch (e) { continue; }
  if (type && type === 'track') {
    arr = arr.filter(o => {
      const layer = P(o, 'Layer', 'layer');
      return layer === 1 || layer === 2 || (layer >= 15 && layer <= 44);
    });
  }
  for (const o of arr) {
    const item = Object.assign(dump(o), { id: ID(o), type: name });
    out.items.push(a.limit ? item : item);
  }
}
const lim = Number(a.limit) || 500;
out.count = out.items.length;
out.items = out.items.slice(0, lim);
out.truncated = out.count > lim;
return out;
"""

PCB_DRC_CONFIG = """
const action = String(a.action || 'get');
const drc = eda.pcb_Drc;
if (action === 'get') {
  const [current, name, netRules, netByNetRules, regionRules] = await Promise.all([
    drc.getCurrentRuleConfiguration(), drc.getCurrentRuleConfigurationName(),
    drc.getNetRules(), drc.getNetByNetRules ? drc.getNetByNetRules() : Promise.resolve(undefined),
    drc.getRegionRules()
  ]);
  return { configuration_name: name, configuration: current, net_rules: netRules, net_by_net_rules: netByNetRules, region_rules: regionRules,
           default_configuration_name: await drc.getDefaultRuleConfigurationName() };
}
if (action === 'list_configs') return { configurations: await drc.getAllRuleConfigurations() };
if (action === 'get_config') return { name: a.name, configuration: await drc.getRuleConfiguration(String(a.name || '')) };
if (action === 'save_config') {
  if (!a.name || a.configuration == null) throw new Error('缺少 name 或 configuration');
  return { saved: await drc.saveRuleConfiguration(a.configuration, String(a.name), a.allow_overwrite !== false) };
}
if (action === 'overwrite_current') {
  if (a.configuration == null) throw new Error('缺少 configuration');
  return { overwritten: await drc.overwriteCurrentRuleConfiguration(a.configuration) };
}
if (action === 'set_net_rules') {
  if (!Array.isArray(a.net_rules)) throw new Error('缺少 net_rules 数组');
  return { overwritten: await drc.overwriteNetRules(a.net_rules) };
}
if (action === 'set_net_by_net_rules') {
  if (!Array.isArray(a.net_by_net_rules)) throw new Error('缺少 net_by_net_rules 数组');
  return { overwritten: await drc.overwriteNetByNetRules(a.net_by_net_rules) };
}
if (action === 'set_region_rules') {
  if (!Array.isArray(a.region_rules)) throw new Error('缺少 region_rules 数组');
  return { overwritten: await drc.overwriteRegionRules(a.region_rules) };
}
if (action === 'pour_connect_get') {
  // 只回连接相关的字段，方便核对 Plane 段的实际结构和当前值（整份配置太吵）
  const conf = await drc.getCurrentRuleConfiguration();
  const plane = conf && conf.config && conf.config.Plane;
  if (!plane) throw new Error('规则配置里没有 Plane 段');
  const fields = [];
  const walk = (o, path) => {
    if (!o || typeof o !== 'object' || Array.isArray(o)) return;
    for (const k of ['connectMode', 'trackConnectMode', 'lineWidth', 'lineClearance']) {
      if (Object.prototype.hasOwnProperty.call(o, k) && typeof o[k] !== 'object') fields.push({ path: path + '.' + k, key: k, value: o[k] });
    }
    for (const k in o) { if (o[k] && typeof o[k] === 'object') walk(o[k], path + '.' + k); }
  };
  walk(plane, 'Plane');
  return { plane_keys: Object.keys(plane), connect_fields: fields };
}
if (action === 'set_pour_connect') {
  // 铺铜/平面与焊盘、走线的连接方式是规则配置 Plane 段里的 connectMode，
  // 不是逐块铺铜的属性面板——所以不用让用户去界面点，直接读规则、改、写回。
  // 枚举值官方没公开：direct/thermal/none 只是默认猜测，可用 connect_mode 直接给数字。
  const nameMap = { direct: 'direct', direct_connected: 'direct', '直连': 'direct',
                    thermal: 'thermal', divergent: 'thermal', '发散': 'thermal', '热焊': 'thermal',
                    none: 'none', non_connected: 'none', '无连接': 'none' };
  let modeKey = a.mode != null ? String(a.mode).trim().toLowerCase() : 'direct';
  modeKey = nameMap[modeKey] || modeKey;
  const explicit = (a.connect_mode != null) ? Number(a.connect_mode) : null;
  const m = explicit != null ? explicit : (modeKey === 'direct' ? 1 : modeKey === 'thermal' ? 0 : modeKey === 'none' ? 2 : null);
  if (m == null) throw new Error('未知 mode: ' + a.mode + '（direct/thermal/none，或传 connect_mode 数字）');
  const lw = a.line_width != null ? Number(a.line_width) : null;
  const lc = a.line_clearance != null ? Number(a.line_clearance) : null;
  const conf = await drc.getCurrentRuleConfiguration();
  const plane = conf && conf.config && conf.config.Plane;
  if (!plane) throw new Error('规则配置里没有 Plane 段，无法设置铺铜连接方式');
  const before = [], changes = [];
  const setConn = (o, path) => {
    if (!o || typeof o !== 'object' || Array.isArray(o)) return;
    const hasConn = Object.prototype.hasOwnProperty.call(o, 'connectMode') || Object.prototype.hasOwnProperty.call(o, 'trackConnectMode');
    if (hasConn) {
      for (const k of ['connectMode', 'trackConnectMode']) {
        if (Object.prototype.hasOwnProperty.call(o, k)) {
          const old = o[k];
          before.push({ path: path + '.' + k, value: old });
          o[k] = m;
          if (old !== m) changes.push({ path: path + '.' + k, from: old, to: m });
        }
      }
      if (lw != null && Number.isFinite(lw)) { const old = o.lineWidth; o.lineWidth = lw; if (old !== lw) changes.push({ path: path + '.lineWidth', from: old, to: lw }); }
      if (lc != null && Number.isFinite(lc)) { const old = o.lineClearance; o.lineClearance = lc; if (old !== lc) changes.push({ path: path + '.lineClearance', from: old, to: lc }); }
    }
    for (const k in o) { if (o[k] && typeof o[k] === 'object') setConn(o[k], path + '.' + k); }
  };
  setConn(plane, 'Plane');
  if (!before.length) throw new Error('Plane 段里没找到 connectMode / trackConnectMode；先用 pour_connect_get 看结构');
  const ok = await drc.overwriteCurrentRuleConfiguration(conf);
  // 写回后再读一次，确认真的持久化（之前出现过 overwrite 返回成功但值没变）
  let after = [];
  try {
    const conf2 = await drc.getCurrentRuleConfiguration();
    const p2 = conf2 && conf2.config && conf2.config.Plane;
    const walk2 = (o, path) => {
      if (!o || typeof o !== 'object' || Array.isArray(o)) return;
      for (const k of ['connectMode', 'trackConnectMode']) if (Object.prototype.hasOwnProperty.call(o, k)) after.push({ path: path + '.' + k, value: o[k] });
      for (const k in o) { if (o[k] && typeof o[k] === 'object') walk2(o[k], path + '.' + k); }
    };
    walk2(p2, 'Plane');
  } catch (e) {}
  const persisted = JSON.stringify(before.map(b => b.value)) === JSON.stringify(after.map(x => x.value));
  return { overwritten: ok, mode: modeKey, connect_mode: m, line_width: lw, line_clearance: lc,
           changes, before: before.slice(0, 30), after: after.slice(0, 30), persisted,
           hint: persisted ? '改完用 pcb_pour action=rebuild 重建填充、action=connect_check 看断连是否下降'
                           : '写入未持久化（overwrite 返回成功但值没变），可能规则结构不同或需要重新 open；先用 pour_connect_get 核对' };
}
if (action === 'rename_config') return { renamed: await drc.renameRuleConfiguration(String(a.old_name || ''), String(a.new_name || '')) };
if (action === 'delete_config') return { deleted: await drc.deleteRuleConfiguration(String(a.name || '')) };
if (action === 'set_default') return { set: await drc.setAsDefaultRuleConfiguration(String(a.name || '')) };
throw new Error('未知 action: ' + action);
"""

PCB_NETCLASS = """
const action = String(a.action || 'list');
const drc = eda.pcb_Drc;
if (action === 'list') return { net_classes: await drc.getAllNetClasses() };
if (action === 'create') {
  if (!a.name) throw new Error('缺少 name');
  return { created: await drc.createNetClass(String(a.name), Array.isArray(a.nets) ? a.nets : [], a.color || null) };
}
if (action === 'delete') return { deleted: await drc.deleteNetClass(String(a.name || '')) };
if (action === 'rename') return { renamed: await drc.modifyNetClassName(String(a.old_name || ''), String(a.new_name || '')) };
if (action === 'add_nets') return { added: await drc.addNetToNetClass(String(a.name || ''), a.nets != null ? a.nets : a.net) };
if (action === 'remove_nets') return { removed: await drc.removeNetFromNetClass(String(a.name || ''), a.nets != null ? a.nets : a.net) };
throw new Error('未知 action: ' + action);
"""

PCB_DIFF_PAIR = """
const action = String(a.action || 'list');
const drc = eda.pcb_Drc;
if (action === 'list') return { differential_pairs: await drc.getAllDifferentialPairs() };
if (action === 'create') {
  if (!a.name || !a.positive_net || !a.negative_net) throw new Error('缺少 name/positive_net/negative_net');
  return { created: await drc.createDifferentialPair(String(a.name), String(a.positive_net), String(a.negative_net)) };
}
if (action === 'delete') return { deleted: await drc.deleteDifferentialPair(String(a.name || '')) };
if (action === 'rename') return { renamed: await drc.modifyDifferentialPairName(String(a.old_name || ''), String(a.new_name || '')) };
if (action === 'set_positive') return { updated: await drc.modifyDifferentialPairPositiveNet(String(a.name || ''), String(a.net || '')) };
if (action === 'set_negative') return { updated: await drc.modifyDifferentialPairNegativeNet(String(a.name || ''), String(a.net || '')) };
throw new Error('未知 action: ' + action);
"""

PCB_FANOUT = """
let options = Object.assign({}, a.options || {});
if (!options.componentIds && (a.designators || a.designator)) {
  const want = new Set((Array.isArray(a.designators) ? a.designators : [a.designator]).map(String));
  const comps = (await eda.pcb_PrimitiveComponent.getAll()) || [];
  options.componentIds = comps.filter(c => want.has(String(P(c, 'Designator', 'designator') || ''))).map(ID);
}
for (const k of ['fanoutType','operationType','bgaFanoutDirect','viaPadSpacingType','viaPadSpacing','minChannelSpace','includeNoNet','fanoutOuter2Rows','ignoreDRC','track','via']) {
  if (a[k] !== undefined && options[k] === undefined) options[k] = a[k];
}
if (!Object.keys(options).length) throw new Error('缺少选项：options 或 designators');
const gid = await groupBegin('cortexia-fanout');
let res;
try { res = await eda.pcb_Document.fanout(options); }
catch (e) { await groupEnd(gid, true); throw e; }
const rb = !!(res && (res.failed && res.failed.length || res.error));
await groupEnd(gid, rb);
if (!rb) await savePcb();
return { options, result: res, rolledBack: rb };
"""

PCB_ADD_SHAPES = """
const items = Array.isArray(a.items) ? a.items : [];
const written = [], failed = [];
const pointsPoly = (pts, close) => {
  const ps = pts.map(p => [Number(p[0]), Number(p[1])]);
  if (close && ps.length > 2 && (ps[0][0] !== ps[ps.length - 1][0] || ps[0][1] !== ps[ps.length - 1][1])) ps.push(ps[0]);
  return mkPoly(ps);
};
const gid = await groupBegin('cortexia-add-shapes');
for (const it of items) {
  try {
    const type = String(it.type || 'line').toLowerCase();
    const net = String(it.net || '');
    const layer = L(it.layer !== undefined ? it.layer : 'top');
    const width = it.lineWidth != null ? Number(it.lineWidth) : (it.width != null ? Number(it.width) : 6);
    const lock = !!it.primitiveLock;
    let o, ids = [];
    if (type === 'line') {
      let sx, sy, ex, ey;
      if (Array.isArray(it.points) && it.points.length >= 2) {
        sx = Number(it.points[0][0]); sy = Number(it.points[0][1]);
        ex = Number(it.points[1][0]); ey = Number(it.points[1][1]);
      } else {
        sx = Number(it.startX); sy = Number(it.startY); ex = Number(it.endX); ey = Number(it.endY);
      }
      o = await eda.pcb_PrimitiveLine.create(net, layer, sx, sy, ex, ey, width, lock);
      ids = [ID(o)];
    } else if (type === 'arc') {
      o = await eda.pcb_PrimitiveArc.create(net, layer, Number(it.startX), Number(it.startY), Number(it.endX), Number(it.endY),
        Number(it.arcAngle), width, it.interactiveMode, lock);
      ids = [ID(o)];
    } else {
      let poly;
      if (type === 'rect') {
        const r = it.rect || it;
        poly = eda.pcb_MathPolygon.createPolygon(['R', Number(r.x), Number(r.y), Number(r.w), Number(r.h), Number(r.rotation) || 0, 0]);
      } else if (type === 'circle') {
        const cx = Number(it.cx != null ? it.cx : it.x), cy = Number(it.cy != null ? it.cy : it.y), r = Number(it.r != null ? it.r : it.radius);
        const seg = Math.max(12, Number(it.segments) || 48);
        const pts = [];
        for (let i = 0; i < seg; i++) { const t = i * 2 * Math.PI / seg; pts.push([cx + r * Math.cos(t), cy + r * Math.sin(t)]); }
        poly = pointsPoly(pts, true);
      } else {
        const pts = it.points || it.outline;
        if (!pts && it.polygon) poly = it.polygon;
        else if (!pts && it.src) poly = mkPoly(it.src);
        else poly = pointsPoly(pts || [], type === 'polygon' || it.closed === true);
      }
      if (!poly) throw new Error('折线/多边形需要 points/outline/polygon');
      o = await eda.pcb_PrimitivePolyline.create(net, layer, poly, width, lock);
      ids = [ID(o)];
    }
    written.push({ type, id: ids[0], layer, net });
  } catch (e) { failed.push({ item: it, error: String(e && e.message || e) }); }
}
const rb = failed.length > 0;
await groupEnd(gid, rb);
if (!rb) await savePcb();
return { created: rb ? [] : written, failed, rolledBack: rb };
"""

PCB_ADD_FILL = """
const items = Array.isArray(a.items) ? a.items : [];
const modeMap = { solid: 0, mesh: 1, inner: 2, inner_electrical_layer: 2, '0': 0, '1': 1, '2': 2 };
const written = [], failed = [];
const gid = await groupBegin('cortexia-add-fill');
for (const it of items) {
  try {
    const poly = polyFrom(it);
    if (!poly) throw new Error('需要 rect / polygon / outline / points');
    const mv = it.fillMode !== undefined ? it.fillMode : (it.fill_mode !== undefined ? it.fill_mode : 0);
    const mode = typeof mv === 'string' ? (modeMap[mv.toLowerCase()] != null ? modeMap[mv.toLowerCase()] : Number(mv)) : mv;
    const o = await eda.pcb_PrimitiveFill.create(L(it.layer !== undefined ? it.layer : 'top'), poly, String(it.net || ''), mode,
      it.lineWidth != null ? Number(it.lineWidth) : 10, !!it.primitiveLock);
    written.push({ id: ID(o), layer: it.layer, net: it.net || '', fillMode: mode });
  } catch (e) { failed.push({ item: it, error: String(e && e.message || e) }); }
}
const rb = failed.length > 0;
await groupEnd(gid, rb);
if (!rb) await savePcb();
return { created: rb ? [] : written, failed, rolledBack: rb };
"""

PCB_ADD_IMAGE = """
const items = Array.isArray(a.items) ? a.items : [];
const written = [], failed = [];
const gid = await groupBegin('cortexia-add-image');
for (const it of items) {
  try {
    let o;
    if (String(it.type || '').toLowerCase() === 'object' || it.binaryData) {
      o = await eda.pcb_PrimitiveObject.create(L(it.layer !== undefined ? it.layer : 'top_silk'), Number(it.x || it.topLeftX), Number(it.y || it.topLeftY),
        String(it.binaryData || ''), Number(it.width), Number(it.height), Number(it.rotation) || 0, !!it.mirror, it.fileName || '', !!it.primitiveLock);
    } else {
      const poly = polyFrom(it);
      if (!poly) throw new Error('图像需要 polygon/rect/outline/points，或二进制对象模式传 binaryData');
      o = await eda.pcb_PrimitiveImage.create(Number(it.x), Number(it.y), poly, L(it.layer !== undefined ? it.layer : 'top_silk'),
        it.width != null ? Number(it.width) : undefined, it.height != null ? Number(it.height) : undefined,
        Number(it.rotation) || 0, !!it.horizonMirror, !!it.primitiveLock);
    }
    written.push({ id: ID(o) });
  } catch (e) { failed.push({ item: it, error: String(e && e.message || e) }); }
}
const rb = failed.length > 0;
await groupEnd(gid, rb);
if (!rb) await savePcb();
return { created: rb ? [] : written, failed, rolledBack: rb };
"""

PCB_ADD_DIMENSIONS = """
const items = Array.isArray(a.items) ? a.items : [];
const written = [], failed = [];
const gid = await groupBegin('cortexia-add-dimensions');
for (const it of items) {
  try {
    const dt = it.dimensionType || it.dimension_type || 'LENGTH';
    const cs = it.coordinateSet || it.coordinate_set;
    if (!cs) throw new Error('缺少 coordinateSet');
    const o = await eda.pcb_PrimitiveDimension.create(dt, cs, it.layer !== undefined ? L(it.layer) : undefined,
      it.unit || undefined, it.lineWidth != null ? Number(it.lineWidth) : undefined, it.precision != null ? Number(it.precision) : undefined, !!it.primitiveLock);
    written.push({ id: ID(o), dimensionType: dt });
  } catch (e) { failed.push({ item: it, error: String(e && e.message || e) }); }
}
const rb = failed.length > 0;
await groupEnd(gid, rb);
if (!rb) await savePcb();
return { created: rb ? [] : written, failed, rolledBack: rb };
"""

PCB_EQUAL_LENGTH = """
const action = String(a.action || 'list');
const drc = eda.pcb_Drc;
if (action === 'list') return { groups: await drc.getAllEqualLengthNetGroups() };
if (action === 'create') {
  if (!a.name) throw new Error('缺少 name');
  return { created: await drc.createEqualLengthNetGroup(String(a.name), Array.isArray(a.nets) ? a.nets : [], a.color || null) };
}
if (action === 'delete') return { deleted: await drc.deleteEqualLengthNetGroup(String(a.name || '')) };
if (action === 'rename') return { renamed: await drc.modifyEqualLengthNetGroupName(String(a.old_name || ''), String(a.new_name || '')) };
if (action === 'add_nets') return { added: await drc.addNetToEqualLengthNetGroup(String(a.name || ''), a.nets != null ? a.nets : a.net) };
if (action === 'remove_nets') return { removed: await drc.removeNetFromEqualLengthNetGroup(String(a.name || ''), a.nets != null ? a.nets : a.net) };
throw new Error('未知 action: ' + action);
"""

PCB_PAD_PAIR_GROUP = """
const action = String(a.action || 'list');
const drc = eda.pcb_Drc;
if (action === 'list') return { groups: await drc.getAllPadPairGroups() };
if (action === 'create') {
  if (!a.name) throw new Error('缺少 name');
  return { created: await drc.createPadPairGroup(String(a.name), Array.isArray(a.pad_pairs) ? a.pad_pairs : (Array.isArray(a.padPairs) ? a.padPairs : [])) };
}
if (action === 'delete') return { deleted: await drc.deletePadPairGroup(String(a.name || '')) };
if (action === 'rename') return { renamed: await drc.modifyPadPairGroupName(String(a.old_name || ''), String(a.new_name || '')) };
if (action === 'add_pairs') return { added: await drc.addPadPairToPadPairGroup(String(a.name || ''), a.pad_pairs || a.padPairs || []) };
if (action === 'remove_pairs') return { removed: await drc.removePadPairFromPadPairGroup(String(a.name || ''), a.pad_pairs || a.padPairs || []) };
if (action === 'min_wire_length') return { name: a.name, min_wire_length: await drc.getPadPairGroupMinWireLength(String(a.name || '')) };
throw new Error('未知 action: ' + action);
"""

PCB_LAYERS = """
const action = String(a.action || 'list');
const layer = () => L(a.layer !== undefined ? a.layer : 'top');
if (action === 'stackup') return { stackup: await eda.pcb_Layer.getStackup() };
if (action === 'list') return { layers: await eda.pcb_Layer.getAllLayers(), stackup: a.stackup ? await eda.pcb_Layer.getStackup() : undefined };
if (action === 'show' || action === 'visible') { const ok = await eda.pcb_Layer.setLayerVisible(layer()); await savePcb(); return { layer: layer(), changed: ok }; }
if (action === 'hide' || action === 'invisible') { const ok = await eda.pcb_Layer.setLayerInvisible(layer()); await savePcb(); return { layer: layer(), changed: ok }; }
if (action === 'lock') { const ok = await eda.pcb_Layer.lockLayer(layer()); await savePcb(); return { layer: layer(), locked: ok }; }
if (action === 'unlock') { const ok = await eda.pcb_Layer.unlockLayer(layer()); await savePcb(); return { layer: layer(), unlocked: ok }; }
if (action === 'select') { const ok = await eda.pcb_Layer.selectLayer(layer()); return { layer: layer(), selected: ok }; }
if (action === 'color') { const ok = await eda.pcb_Layer.setLayerColorConfiguration(layer(), a.color); await savePcb(); return { layer: layer(), changed: ok }; }
if (action === 'transparency') { const ok = await eda.pcb_Layer.setInactiveLayerTransparency(Number(a.value)); await savePcb(); return { changed: ok }; }
if (action === 'add_custom') { const ok = await eda.pcb_Layer.addCustomLayer(a.name || a.layerName || 'Custom', a.color || undefined); await savePcb(); return { added: ok }; }
if (action === 'remove') { const ok = await eda.pcb_Layer.removeLayer(layer()); await savePcb(); return { removed: ok }; }
if (action === 'modify') { const ok = await eda.pcb_Layer.modifyLayer(layer(), a.props || a); await savePcb(); return { modified: ok }; }
if (action === 'set_type') { const ok = await eda.pcb_Layer.setPcbType(a.pcb_type || a.type); await savePcb(); return { pcbType: a.pcb_type || a.type, changed: ok }; }
throw new Error('未知 action: ' + action);
"""

PCB_RENDER_3D = r"""
const action = String(a.action || 'image');
if (action === 'camera_get' || action === 'get_camera') {
  let tab = a.tab_id;
  if (!tab && a.open !== false) {
    try { tab = await eda.dmt_EditorControl.openPcb3DPreview(a.tab_id); } catch (e) {}
  }
  return { camera: await eda.pcb_3DPreview.getCamera(), tabId: tab || null };
}
if (action === 'camera_set' || action === 'set_camera') {
  if (!a.camera) throw new Error('缺少 camera');
  let tab = a.tab_id;
  if (!tab && a.open !== false) { try { tab = await eda.dmt_EditorControl.openPcb3DPreview(a.tab_id); } catch (e) {} }
  await eda.pcb_3DPreview.setCamera(a.camera);
  return { updated: true, camera: await eda.pcb_3DPreview.getCamera(), tabId: tab || null };
}
const path = String(a.path || '').replace(/\\/g, '/');
if (!path) throw new Error('缺少 path（PNG 输出路径）');
try { await eda.pcb_RayTracerEngine.init(); } catch (e) {}
const wait = Math.max(0, Number(a.wait_ms != null ? a.wait_ms : 1200));
if (wait) await new Promise(r => setTimeout(r, wait));
const blob = await eda.pcb_RayTracerEngine.exportImage();
if (!blob) throw new Error('光追引擎没有可导出的帧（可能未初始化或版本不支持）');
await writeFile(path, blob, a.overwrite);
return { path, bytes: blob.size || 0 };
"""

PCB_DFM = """
const availability = await eda.pcb_Dfm.getDfmAvailability();
const action = String(a.action || 'availability');
if (action === 'availability') return { availability };
const available = availability === true || (availability && (availability.available === true || availability.enabled === true || availability.supported === true));
if (availability != null && !available && (typeof availability === 'object')) {
  return { availability, available: false, hint: '当前 EDA 构建不可用 DFM（官方仅在私有化构建提供）' };
}
if (action === 'rules') return { availability, rules: await eda.pcb_Dfm.getDfmRules() };
if (action === 'check') {
  const result = await eda.pcb_Dfm.checkDfm(a.options || {});
  return { availability, result };
}
throw new Error('未知 action: ' + action);
"""

PCB_NET_INFO = """
const action = String(a.action || 'length');
if (action === 'all') return { nets: await eda.pcb_Net.getAllNets(), names: await eda.pcb_Net.getAllNetsName() };
if (action === 'info') {
  if (!a.net) throw new Error('缺少 net');
  let info = null, length = null;
  try { info = await eda.pcb_Net.getNet(String(a.net)); } catch (e) {}
  try { length = await eda.pcb_Net.getNetLength(String(a.net)); } catch (e) {}
  return { net: String(a.net), info, length };
}
if (action === 'primitives') {
  if (!a.net) throw new Error('缺少 net');
  const arr = (await eda.pcb_Net.getAllPrimitivesByNet(String(a.net), a.primitive_types)) || [];
  return { net: a.net, count: arr.length, items: arr.slice(0, Number(a.limit) || 300).map(o => Object.assign(dump(o), { id: ID(o) || o.id || o.primitiveId || o.globalIndex })) };
}
if (action === 'length') {
  if (a.nets && Array.isArray(a.nets)) {
    const out = [];
    for (const n of a.nets) out.push({ net: n, length: await eda.pcb_Net.getNetLength(String(n)) });
    return { nets: out };
  }
  if (!a.net) throw new Error('缺少 net');
  return { net: String(a.net), length: await eda.pcb_Net.getNetLength(String(a.net)) };
}
if (action === 'highlight') { if (!a.net) throw new Error('缺少 net'); return { net: a.net, highlighted: await eda.pcb_Net.highlightNet(String(a.net)) }; }
if (action === 'unhighlight') { if (!a.net) throw new Error('缺少 net'); return { net: a.net, highlighted: await eda.pcb_Net.unhighlightNet(String(a.net)) }; }
if (action === 'unhighlight_all') return { cleared: await eda.pcb_Net.unhighlightAllNets() };
throw new Error('未知 action: ' + action);
"""

# ---------------------------------------------------------------- library / project / view

LIB_SEARCH = """
const kind = String(a.kind || 'device').toLowerCase();
const key = String(a.key != null ? a.key : (a.query != null ? a.query : (a.name || '')));
const lib = a.library_uuid || undefined;
if (a.list_libraries) {
  let libs = [], uuids = {};
  try { libs = (await eda.lib_LibrariesList.getAllLibrariesList()) || []; } catch (e) {}
  for (const k of ['getSystemLibraryUuid','getPersonalLibraryUuid','getProjectLibraryUuid','getFavoriteLibraryUuid']) {
    try { uuids[k] = await eda.lib_LibrariesList[k](); } catch (e) {}
  }
  return { libraries: libs, uuids };
}
const limit = Number(a.limit) || 30;
if (kind === 'device' && a.lcsc_ids) {
  const ids = Array.isArray(a.lcsc_ids) ? a.lcsc_ids.join(',') : String(a.lcsc_ids);
  return { devices: await eda.lib_Device.getByLcscIds(ids, lib, a.allow_multi_match) };
}
if (kind === 'device' && a.properties) {
  return { devices: await eda.lib_Device.searchByProperties(a.properties, lib, a.classification, a.symbol_type, limit, Number(a.page) || 1) };
}
if (kind === 'device' && a.batch) {
  return { devices: await eda.lib_Device.batchSearchDevices(a.batch) };
}
const page = Number(a.page) || 1;
const cls = a.classification || undefined;
let items = [];
if (kind === 'symbol') items = await eda.lib_Symbol.search(key, lib, cls, a.symbol_type, limit, page);
else if (kind === 'footprint') items = await eda.lib_Footprint.search(key, lib, cls, limit, page);
else if (kind === 'cbb') items = await eda.lib_Cbb.search(key, lib, cls, limit, page);
else if (kind === 'model3d' || kind === '3d' || kind === 'model') items = await eda.lib_3DModel.search(key, lib, cls, limit, page);
else if (kind === 'panel') items = await eda.lib_PanelLibrary.search(key, lib, cls, limit, page);
else items = await eda.lib_Device.search(key, lib, cls, a.symbol_type, limit, page);
return { kind, items: Array.isArray(items) ? items : [], count: Array.isArray(items) ? items.length : 0 };
"""

LIB_GET = r"""
const kind = String(a.kind || 'device').toLowerCase();
const uuid = String(a.uuid || a.device_uuid || a.symbol_uuid || a.footprint_uuid || a.model_uuid || a.cbb_uuid || '');
if (!uuid) throw new Error('缺少 uuid');
const lib = a.library_uuid || undefined;
const out = { kind, uuid, library_uuid: lib || null };
const renderLib = async (cls, source, path) => {
  if (!path) return null;
  const blob = await cls.getRenderImage(source);
  if (!blob) return null;
  await writeFile(String(path).replace(/\\/g, '/'), blob, a.overwrite);
  return { path, bytes: blob.size || 0 };
};
if (kind === 'device') out.item = await eda.lib_Device.get(uuid, lib);
else if (kind === 'symbol') {
  out.item = await eda.lib_Symbol.get(uuid, lib);
  if (a.geometry !== false && lib) out.geometry = await eda.lib_Symbol.getGeometry(uuid, lib, a.sub_part_name);
  if (a.image_path) out.image = await renderLib(eda.lib_Symbol, { symbolUuid: uuid, libraryUuid: lib, subPartName: a.sub_part_name }, a.image_path);
}
else if (kind === 'footprint') {
  out.item = await eda.lib_Footprint.get(uuid, lib);
  if (a.geometry !== false && lib) out.geometry = await eda.lib_Footprint.getGeometry(uuid, lib);
  if (a.image_path) out.image = await renderLib(eda.lib_Footprint, { footprintUuid: uuid, libraryUuid: lib }, a.image_path);
}
else if (kind === 'model3d' || kind === '3d' || kind === 'model') out.item = await eda.lib_3DModel.get(uuid, lib);
else if (kind === 'cbb') out.item = await eda.lib_Cbb.get(uuid, lib);
else if (kind === 'panel') out.item = await eda.lib_PanelLibrary.get(uuid, lib);
else throw new Error('未知 kind: ' + kind);
return out;
"""

SCHEMATIC_PAGES = r"""
const action = String(a.action || 'list');
const wait = async () => { try { await eda.dmt_Project.waitForReady(); } catch (e) {} };
const info = await eda.dmt_Project.getCurrentProjectInfo();
const boards = (info && info.data) || [];
const schs = boards.map(b => b.schematic).filter(Boolean);
const pickSch = () => {
  if (a.schematic_uuid) return a.schematic_uuid;
  if (a.schematic_name) { const hit = schs.find(s => s.name === a.schematic_name); if (hit) return hit.uuid; }
  const hit = schs[0];
  if (!hit) throw new Error('当前工程没有原理图');
  return hit.uuid;
};
const pickPage = () => {
  if (a.page_uuid) return a.page_uuid;
  const all = [];
  for (const s of schs) for (const p of (s.page || [])) all.push(p);
  if (a.page_name) { const hit = all.find(p => p.name === a.page_name); if (hit) return hit.uuid; }
  if (all[0]) return all[0].uuid;
  throw new Error('当前工程没有原理图图页');
};
if (action === 'list') {
  const [all, pages, current] = await Promise.all([
    eda.dmt_Schematic.getAllSchematicsInfo(),
    eda.dmt_Schematic.getAllSchematicPagesInfo(),
    eda.dmt_Schematic.getCurrentSchematicPageInfo ? eda.dmt_Schematic.getCurrentSchematicPageInfo() : Promise.resolve(null)
  ]);
  return { schematics: all, pages, current_page: current };
}
if (action === 'create_schematic') { const uuid = await eda.dmt_Schematic.createSchematic(a.board_name); await wait(); return { uuid }; }
if (action === 'create_page') { const uuid = await eda.dmt_Schematic.createSchematicPage(pickSch()); await wait(); return { uuid, schematic_uuid: pickSch() }; }
if (action === 'rename_page') {
  if (!a.name) throw new Error('缺少 name');
  const ok = await eda.dmt_Schematic.modifySchematicPageName(pickPage(), String(a.name)); await wait(); return { renamed: ok };
}
if (action === 'copy_page') { const uuid = await eda.dmt_Schematic.copySchematicPage(pickPage(), pickSch()); await wait(); return { uuid }; }
if (action === 'delete_page') { const ok = await eda.dmt_Schematic.deleteSchematicPage(pickPage()); await wait(); return { deleted: ok }; }
if (action === 'reorder_pages') {
  if (!Array.isArray(a.items)) throw new Error('缺少 items（IDMT_SchematicPageItem 数组）');
  const ok = await eda.dmt_Schematic.reorderSchematicPages(pickSch(), a.items); await wait(); return { reordered: ok };
}
if (action === 'delete_schematic') { const ok = await eda.dmt_Schematic.deleteSchematic(pickSch()); await wait(); return { deleted: ok }; }
if (action === 'rename_schematic') {
  if (!a.name) throw new Error('缺少 name');
  const ok = await eda.dmt_Schematic.modifySchematicName(pickSch(), String(a.name)); await wait(); return { renamed: ok };
}
if (action === 'title_block') {
  const ok = await eda.dmt_Schematic.modifySchematicPageTitleBlock(a.show !== false, a.title_block_data || a.titleBlockData); await wait(); return { modified: ok };
}
throw new Error('未知 action: ' + action);
"""

DOCUMENT_CONTROL = r"""
const action = String(a.action || 'save');
const dt = String(a.doc_type || a.scope || '').toLowerCase();
if (action === 'save') {
  const saved = [];
  const errors = [];
  const tryOne = async (name, fn) => { try { await fn(); saved.push(name); } catch (e) { errors.push({ name, error: String(e && e.message || e) }); } };
  if (!dt || dt === 'pcb') await tryOne('pcb', () => eda.pcb_Document.save());
  if (!dt || dt === 'sch' || dt === 'schematic') await tryOne('schematic', () => eda.sch_Document.save());
  if (!dt || dt === 'panel' || dt === 'pnl') await tryOne('panel', () => eda.pnl_Document.save());
  return { saved, errors };
}
if (action === 'activate' || action === 'open') {
  if (!a.uuid) throw new Error('缺少 uuid');
  const tab = await eda.dmt_EditorControl.openDocument(String(a.uuid));
  let ready = false;
  if (tab) ready = !!(await eda.dmt_EditorControl.waitForDocumentReady(tab, Number(a.timeout_ms) || 60000));
  try { if (tab) await eda.dmt_EditorControl.activateDocument(tab); } catch (e) {}
  return { uuid: a.uuid, tabId: tab || null, ready };
}
if (action === 'close') {
  if (!a.uuid && !a.tab_id) throw new Error('缺少 uuid 或 tab_id');
  const ok = await eda.dmt_EditorControl.closeDocument(a.tab_id || a.uuid);
  return { closed: !!ok };
}
if (action === 'ready_state') return { state: await eda.dmt_EditorControl.getDocumentReadyState(a.tab_id) };
if (action === 'wait_ready') return { ready: !!(await eda.dmt_EditorControl.waitForDocumentReady(a.tab_id, Number(a.timeout_ms) || 60000)) };
if (action === 'current' || action === 'info') {
  const info = await eda.dmt_Project.getCurrentProjectInfo();
  return { project: info, document: await eda.dmt_SelectControl.getCurrentDocumentInfo() };
}
throw new Error('未知 action: ' + action);
"""

PROJECT_MANAGE = r"""
const action = String(a.action || 'list');
const wait = async () => { try { await eda.dmt_Project.waitForReady(); } catch (e) {} };
if (action === 'list') {
  const uuids = (await eda.dmt_Project.getAllProjectsUuid(a.team_uuid, a.folder_uuid, a.workspace_uuid)) || [];
  const projects = [];
  for (const u of uuids) {
    if (a.info === false) { projects.push({ uuid: u }); continue; }
    try { projects.push(await eda.dmt_Project.getProjectInfo(u)); } catch (e) { projects.push({ uuid: u }); }
  }
  return { projects, count: projects.length };
}
if (action === 'current') return { project: await eda.dmt_Project.getCurrentProjectInfo() };
if (action === 'info') {
  if (!a.project_uuid) throw new Error('缺少 project_uuid');
  return { project: await eda.dmt_Project.getProjectInfo(a.project_uuid) };
}
if (action === 'tree') return { tree: await eda.dmt_Workspace.getWorkspaceTree(), workspaces: await eda.dmt_Workspace.getAllWorkspacesInfo() };
if (action === 'open') {
  if (!a.project_uuid) throw new Error('缺少 project_uuid');
  const ok = await eda.dmt_Project.openProject(a.project_uuid);
  if (ok) await wait();
  return { opened: ok };
}
if (action === 'create') {
  if (!a.friendly_name && !a.name) throw new Error('缺少 friendly_name/name');
  const uuid = await eda.dmt_Project.createProject(a.friendly_name || a.name, a.name, a.team_uuid, a.folder_uuid, a.description, a.collaboration_mode, a.file_format);
  if (uuid) await wait();
  return { created: uuid };
}
if (action === 'copy') {
  if (!a.project_uuid) throw new Error('缺少 project_uuid');
  return { created: await eda.dmt_Project.copyProject(a.project_uuid, a.team_uuid, a.folder_uuid, a.friendly_name, a.new_name) };
}
if (action === 'delete') {
  if (!a.project_uuid) throw new Error('缺少 project_uuid');
  const ok = await eda.dmt_Project.deleteProject(a.project_uuid); await wait(); return { deleted: ok };
}
if (action === 'rename') {
  if (!a.project_uuid || !a.friendly_name) throw new Error('缺少 project_uuid/friendly_name');
  const ok = await eda.dmt_Project.modifyProjectFriendlyName(a.project_uuid, a.friendly_name); return { renamed: ok };
}
if (action === 'describe') {
  if (!a.project_uuid) throw new Error('缺少 project_uuid');
  const ok = await eda.dmt_Project.modifyProjectDescription(a.project_uuid, a.description); return { modified: ok };
}
if (action === 'move') {
  if (!a.project_uuid || !a.team_uuid) throw new Error('缺少 project_uuid/team_uuid');
  const ok = await eda.dmt_Project.moveProject(a.project_uuid, a.team_uuid, a.folder_uuid); await wait(); return { moved: ok };
}
if (action === 'folders') return { folders: await eda.dmt_Folder.getAllFoldersUuid() };
if (action === 'folder_info') return { folder: await eda.dmt_Folder.getFolderInfo(a.folder_uuid) };
if (action === 'create_folder') {
  if (!a.name) throw new Error('缺少 name');
  return { created: await eda.dmt_Folder.createFolder(String(a.name), a.parent_uuid) };
}
if (action === 'rename_folder') {
  if (!a.folder_uuid || !a.name) throw new Error('缺少 folder_uuid/name');
  return { renamed: await eda.dmt_Folder.modifyFolderName(a.folder_uuid, a.name) };
}
if (action === 'delete_folder') {
  if (!a.folder_uuid) throw new Error('缺少 folder_uuid');
  return { deleted: await eda.dmt_Folder.deleteFolder(a.folder_uuid) };
}
throw new Error('未知 action: ' + action);
"""

BOARDS = r"""
const action = String(a.action || 'list');
const wait = async () => { try { await eda.dmt_Project.waitForReady(); } catch (e) {} };
if (action === 'list') {
  const [boards, pcbs] = await Promise.all([eda.dmt_Board.getAllBoardsInfo(), eda.dmt_Pcb.getAllPcbsInfo()]);
  return { boards, pcbs };
}
if (action === 'info') {
  if (a.board_uuid) return { board: await eda.dmt_Board.getBoardInfo(a.board_uuid) };
  if (a.pcb_uuid) return { pcb: await eda.dmt_Pcb.getPcbInfo(a.pcb_uuid) };
  throw new Error('缺少 board_uuid 或 pcb_uuid');
}
if (action === 'current') return { board: await eda.dmt_Board.getCurrentBoardInfo(), pcb: await eda.dmt_Pcb.getCurrentPcbInfo() };
if (action === 'create') { const uuid = await eda.dmt_Pcb.createPcb(a.board_name); await wait(); return { created: uuid }; }
if (action === 'copy') {
  if (!a.pcb_uuid) throw new Error('缺少 pcb_uuid');
  const uuid = await eda.dmt_Pcb.copyPcb(a.pcb_uuid, a.board_name); await wait(); return { created: uuid };
}
if (action === 'rename') {
  if (!a.pcb_uuid || !a.name) throw new Error('缺少 pcb_uuid/name');
  const ok = await eda.dmt_Pcb.modifyPcbName(a.pcb_uuid, a.name); await wait(); return { renamed: ok };
}
if (action === 'delete') {
  if (!a.pcb_uuid) throw new Error('缺少 pcb_uuid');
  const ok = await eda.dmt_Pcb.deletePcb(a.pcb_uuid); await wait(); return { deleted: ok };
}
if (action === 'rename_board') {
  if (!a.board_uuid || !a.name) throw new Error('缺少 board_uuid/name');
  const ok = await eda.dmt_Board.modifyBoardName(a.board_uuid, a.name); await wait(); return { renamed: ok };
}
if (action === 'delete_board') {
  if (!a.board_uuid) throw new Error('缺少 board_uuid');
  const ok = await eda.dmt_Board.deleteBoard(a.board_uuid); await wait(); return { deleted: ok };
}
throw new Error('未知 action: ' + action);
"""

LIB_MANAGE = r"""
const kind = String(a.kind || 'device').toLowerCase();
const action = String(a.action || 'create').toLowerCase();
const lib = a.library_uuid;
if (!lib) throw new Error('缺少 library_uuid（个人库/项目库 UUID，用 eda_lib_search list_libraries 查）');
const fileBlob = async (path) => {
  if (!path) return null;
  return await eda.sys_FileSystem.readFileFromFileSystem(String(path).replace(/\\/g, '/'));
};
let res;
if (kind === 'device') {
  if (action === 'create') res = await eda.lib_Device.create(lib, String(a.name || ''), a.classification, a.association, a.description, a.property);
  else if (action === 'modify') res = await eda.lib_Device.modify(String(a.uuid || ''), lib, a.name, a.classification, a.association, a.description, a.property);
  else if (action === 'copy') res = await eda.lib_Device.copy(String(a.uuid || ''), lib, String(a.target_library_uuid || ''), a.classification, a.name);
  else if (action === 'delete') res = await eda.lib_Device.delete(String(a.uuid || ''), lib);
  else throw new Error('device 的 action 只能是 create/modify/copy/delete');
} else if (kind === 'symbol') {
  if (action === 'create') res = await eda.lib_Symbol.create(lib, String(a.name || ''), a.classification, a.symbol_type, a.description, a.property);
  else if (action === 'modify') res = await eda.lib_Symbol.modify(String(a.uuid || ''), lib, a.name, a.classification, a.symbol_type, a.description, a.property);
  else if (action === 'copy') res = await eda.lib_Symbol.copy(String(a.uuid || ''), lib, String(a.target_library_uuid || ''), a.classification, a.name);
  else if (action === 'delete') res = await eda.lib_Symbol.delete(String(a.uuid || ''), lib);
  else throw new Error('symbol 的 action 只能是 create/modify/copy/delete');
} else if (kind === 'footprint') {
  if (action === 'create') res = await eda.lib_Footprint.create(lib, String(a.name || ''), a.classification, a.description, a.property, a.model3d);
  else if (action === 'modify') res = await eda.lib_Footprint.modify(String(a.uuid || ''), lib, a.name, a.classification, a.description, a.property, a.model3d);
  else if (action === 'copy') res = await eda.lib_Footprint.copy(String(a.uuid || ''), lib, String(a.target_library_uuid || ''), a.classification, a.name);
  else if (action === 'delete') res = await eda.lib_Footprint.delete(String(a.uuid || ''), lib);
  else throw new Error('footprint 的 action 只能是 create/modify/copy/delete');
} else if (kind === 'cbb') {
  if (action === 'create') res = await eda.lib_Cbb.create(lib, String(a.name || ''), a.classification, a.description);
  else if (action === 'modify') res = await eda.lib_Cbb.modify(String(a.uuid || ''), lib, a.name, a.classification, a.description);
  else if (action === 'copy') res = await eda.lib_Cbb.copy(String(a.uuid || ''), lib, String(a.target_library_uuid || ''), a.classification, a.name);
  else if (action === 'delete') res = await eda.lib_Cbb.delete(String(a.uuid || ''), lib);
  else throw new Error('cbb 的 action 只能是 create/modify/copy/delete');
} else if (kind === 'model3d' || kind === '3d' || kind === 'model') {
  if (action === 'create') {
    const blob = await fileBlob(a.path || a.file);
    if (!blob) throw new Error('缺少 path（3D 模型文件路径）');
    res = await eda.lib_3DModel.create(lib, blob, a.classification, a.unit || 'mm');
  } else if (action === 'modify') res = await eda.lib_3DModel.modify(String(a.uuid || ''), lib, a.classification || a.name);
  else if (action === 'copy') res = await eda.lib_3DModel.copy(String(a.uuid || ''), lib, String(a.target_library_uuid || ''));
  else if (action === 'delete') res = await eda.lib_3DModel.delete(String(a.uuid || ''), lib);
  else throw new Error('model3d 的 action 只能是 create/modify/copy/delete');
} else if (kind === 'panel') {
  if (action === 'create') res = await eda.lib_PanelLibrary.create(lib, String(a.name || ''), a.classification, a.description);
  else if (action === 'modify') res = await eda.lib_PanelLibrary.modify(String(a.uuid || ''), lib, a.name, a.classification, a.description);
  else if (action === 'copy') res = await eda.lib_PanelLibrary.copy(String(a.uuid || ''), lib, String(a.target_library_uuid || ''), a.classification, a.name);
  else if (action === 'delete') res = await eda.lib_PanelLibrary.delete(String(a.uuid || ''), lib);
  else throw new Error('panel 的 action 只能是 create/modify/copy/delete');
} else throw new Error('未知 kind: ' + kind);
return { kind, action, result: res };
"""

LIB_WIZARD = """
const kind = String(a.kind || 'footprint').toLowerCase();
if (a.params == null) throw new Error('缺少 params');
if (kind === 'symbol') return { kind, result: await eda.lib_Symbol.generateSymbolByWizard(a.params) };
if (kind === 'footprint') return { kind, result: await eda.lib_Footprint.generateFootprintByWizard(a.params) };
throw new Error('kind 只能是 footprint/symbol');
"""

LIB_IMPORT = r"""
const fmt = String(a.format || 'altium').toLowerCase();
const multi = a.multi !== false;
const dir = String(a.dir || '').replace(/\\/g, '/').replace(/\/+$/, '');
const path = a.path ? String(a.path).replace(/\\/g, '/') : '';
if (!path && !a.files) throw new Error('缺少 path 或 files');
if (!dir) throw new Error('缺少 dir（输出目录）');
const readOne = async (p) => await eda.sys_FileSystem.readFileFromFileSystem(String(p).replace(/\\/g, '/'));
let files = [];
if (Array.isArray(a.files)) { for (const f of a.files) files.push(typeof f === 'string' ? await readOne(f) : f); }
else files.push(await readOne(path));
try { await eda.sys_FileSystem.createDirectoryInFileSystem(dir + '/'); } catch (e) {}
let out;
if (fmt === 'altium' || fmt === 'ad') {
  out = multi ? await eda.sys_FormatConversion.convertAltiumDesignerLibrariesToEasyEDAMultiFiles(files)
              : await eda.sys_FormatConversion.convertAltiumDesignerLibrariesToEasyEDASingleFile(files[0]);
} else if (fmt === 'disa') {
  out = multi ? await eda.sys_FormatConversion.convertDisaLibrariesToEasyEDAMultiFiles(files)
              : await eda.sys_FormatConversion.convertDisaLibrariesToEasyEDASingleFile(files[0]);
} else throw new Error('format 只能是 altium/disa');
const arr = Array.isArray(out) ? out : (out ? [out] : []);
const saved = [], failed = [];
for (let i = 0; i < arr.length; i++) {
  try {
    const f = arr[i];
    const name = f && f.name ? f.name : `converted_${i + 1}.zip`;
    const outPath = `${dir}/${name}`;
    await writeFile(outPath, f, a.overwrite);
    saved.push({ path: outPath, bytes: f && f.size || 0 });
  } catch (e) { failed.push({ index: i, error: String(e && e.message || e) }); }
}
return { format: fmt, saved, failed };
"""

PANEL = r"""
const action = String(a.action || 'list');
const wait = async () => { try { await eda.dmt_Project.waitForReady(); } catch (e) {} };
if (action === 'list') return { panels: await eda.dmt_Panel.getAllPanelsInfo() };
if (action === 'info') {
  if (a.panel_uuid) return { panel: await eda.dmt_Panel.getPanelInfo(a.panel_uuid) };
  return { panel: await eda.dmt_Panel.getCurrentPanelInfo() };
}
if (action === 'create') { const uuid = await eda.dmt_Panel.createPanel(); await wait(); return { created: uuid }; }
if (action === 'copy') { if (!a.panel_uuid) throw new Error('缺少 panel_uuid'); const uuid = await eda.dmt_Panel.copyPanel(a.panel_uuid); await wait(); return { created: uuid }; }
if (action === 'rename') { if (!a.panel_uuid || !a.name) throw new Error('缺少 panel_uuid/name'); return { renamed: await eda.dmt_Panel.modifyPanelName(a.panel_uuid, a.name) }; }
if (action === 'delete') { if (!a.panel_uuid) throw new Error('缺少 panel_uuid'); const ok = await eda.dmt_Panel.deletePanel(a.panel_uuid); await wait(); return { deleted: ok }; }
if (action === 'save') { await eda.pnl_Document.save(); return { saved: true }; }
throw new Error('未知 action: ' + action);
"""

DESIGN_COMPARE = r"""
const action = String(a.action || 'netlist');
const readMaybe = async (v, path) => {
  if (path) return await eda.sys_FileSystem.readFileFromFileSystem(String(path).replace(/\\/g, '/'));
  return v;
};
if (action === 'netlist') {
  const n1 = await readMaybe(a.netlist1, a.file1);
  const n2 = await readMaybe(a.netlist2, a.file2);
  if (n1 == null || n2 == null) throw new Error('缺少 netlist1/netlist2 或 file1/file2');
  return { action, result: await eda.sys_Tool.netlistComparison(n1, n2) };
}
if (action === 'schematic') {
  if (!a.schematic_uuid1 || !a.schematic_uuid2) throw new Error('缺少 schematic_uuid1/schematic_uuid2');
  return { action, result: await eda.sys_Tool.schematicComparison(a.schematic_uuid1, a.schematic_uuid2) };
}
if (action === 'pcb') {
  const p1 = await readMaybe(a.pcb1, a.pcb_file1 || a.file1);
  const p2 = await readMaybe(a.pcb2, a.pcb_file2 || a.file2);
  if (!p1 || !p2) throw new Error('缺少 pcb1/pcb2 或 pcb_file1/pcb_file2');
  return { action, result: await eda.sys_Tool.pcbComparison(p1, p2, a.options || {}) };
}
throw new Error('未知 action: ' + action);
"""

EDA_RENDER_VIEW = r"""
const path = String(a.path || '').replace(/\\/g, '/');
if (!path) throw new Error('缺少 path（图片输出路径）');
let blob;
if (a.region && a.tab_id) {
  const r = a.region;
  const left = r.left != null ? Number(r.left) : Number(r.x);
  const top = r.top != null ? Number(r.top) : Number(r.y);
  const right = r.right != null ? Number(r.right) : left + Number(r.w || 0);
  const bottom = r.bottom != null ? Number(r.bottom) : top + Number(r.h || 0);
  try { await eda.dmt_EditorControl.zoomToRegion(left, right, top, bottom, a.tab_id); } catch (e) {}
  await new Promise(res => setTimeout(res, Number(a.wait_ms) || 300));
}
blob = await eda.dmt_EditorControl.getCurrentRenderedAreaImage(a.tab_id);
if (!blob) throw new Error('当前画布没有可导出的截图（确认文档已打开且处于可见会话）');
await writeFile(path, blob, a.overwrite);
return { path, bytes: blob.size || 0, tab_id: a.tab_id || null };
"""

EDA_MARKERS = r"""
const action = String(a.action || 'add');
const tabId = a.tab_id;
if (action === 'remove' || action === 'clear') {
  const ok = await eda.dmt_EditorControl.removeIndicatorMarkers(tabId);
  return { removed: !!ok };
}
let markers = Array.isArray(a.markers) ? a.markers.slice() : [];
if (!markers.length && Array.isArray(a.issues)) {
  for (const it of a.issues) {
    const p = it.pos || it.pos_mil || it.position || it;
    const x = Number(p.x != null ? p.x : (p.left != null ? p.left : p.cx));
    const y = Number(p.y != null ? p.y : (p.top != null ? p.top : p.cy));
    if (!Number.isFinite(x) || !Number.isFinite(y)) continue;
    const w = Number(it.w != null ? it.w : (it.width || (it.right != null && it.left != null ? it.right - it.left : 0)));
    const h = Number(it.h != null ? it.h : (it.height || (it.bottom != null && it.top != null ? it.bottom - it.top : 0)));
    if (w > 0 && h > 0) markers.push({ type: 'rectangle', left: x, right: x + w, top: y, bottom: y + h });
    else if (it.r != null || it.radius != null) markers.push({ type: 'circle', x, y, r: Number(it.r != null ? it.r : it.radius) });
    else markers.push({ type: 'point', x, y });
  }
}
if (!markers.length) throw new Error('缺少 markers 或 issues');
const color = a.color || { r: 255, g: 60, b: 60, alpha: 0.95 };
const ok = await eda.dmt_EditorControl.generateIndicatorMarkers(markers, color, Number(a.line_width) || 2, !!a.zoom, tabId);
return { generated: !!ok, count: markers.length };
"""

EDA_SELECT = """
const action = String(a.action || 'select');
const ctrl = String(a.scope || 'pcb').toLowerCase() === 'sch' ? eda.sch_SelectControl : eda.pcb_SelectControl;
if (action === 'clear') return { cleared: !!(await ctrl.clearSelected()) };
if (action === 'cross_probe') {
  if (typeof ctrl.doCrossProbeSelect !== 'function') throw new Error('当前画布不支持跨探针选择');
  return { selected: !!(await ctrl.doCrossProbeSelect(a.components, a.pins, a.nets, a.highlight !== false, a.select !== false)) };
}
let ids = a.ids || a.primitive_ids || [];
if (!Array.isArray(ids)) ids = [ids];
if (!ids.length) throw new Error('缺少 ids（primitiveIds）');
return { selected: !!(await ctrl.doSelectPrimitives(ids)), count: ids.length };
"""

EDA_ZOOM = """
const action = String(a.action || 'region');
const ec = eda.dmt_EditorControl;
const tab = a.tab_id;
if (action === 'board') {
  const ok = await eda.pcb_Document.zoomToBoardOutline();
  return { action, ok: !!ok };
}
if (action === 'all') return { action, ok: !!(await ec.zoomToAllPrimitives(tab)) };
if (action === 'selected') return { action, ok: !!(await ec.zoomToSelectedPrimitives(tab)) };
if (action === 'point') {
  if (a.x == null || a.y == null) throw new Error('缺少 x/y');
  const r = await ec.zoomTo(Number(a.x), Number(a.y), Number(a.scale) || 1, tab);
  return { action, result: r };
}
let r = a.region || a.rect || {};
const left = r.left != null ? Number(r.left) : Number(r.x);
const top = r.top != null ? Number(r.top) : Number(r.y);
const right = r.right != null ? Number(r.right) : left + Number(r.w || 0);
const bottom = r.bottom != null ? Number(r.bottom) : top + Number(r.h || 0);
if (![left, top, right, bottom].every(Number.isFinite) || right <= left || bottom <= top) throw new Error('缺少有效 region: {left,right,top,bottom} 或 {x,y,w,h}');
return { action, ok: !!(await ec.zoomToRegion(left, right, top, bottom, tab)) };
"""

EDA_DIALOG = r"""
const dlgDoc = globalThis.document;
if (!dlgDoc) throw new Error('当前会话没有可访问的编辑器 DOM（弹窗操作需要可见会话）');
const dlgNorm = (s) => String(s == null ? '' : s).replace(/\s+/g, ' ').trim();
const dlgVis = (el) => {
  try {
    const st = globalThis.getComputedStyle(el);
    if (!st || st.display === 'none' || st.visibility === 'hidden' || Number(st.opacity) === 0) return false;
    const r = el.getBoundingClientRect();
    return r.width > 10 && r.height > 10;
  } catch (e) { return false; }
};
const dlgPart = (el) => {
  const cls = String(el.className || '');
  if (/lc_modal_dialog_box_/i.test(cls)) return false;
  return /(header|body|footer|title|content|mask)/i.test(cls);
};
let dlgCand = Array.from(dlgDoc.querySelectorAll(
  '[class*="lc_modal_dialog_"], [class*="lc-tips-modal_"], [role="dialog"], [role="alertdialog"]'
)).filter(el => dlgVis(el) && !dlgPart(el) && String(el.innerText || '').trim().length > 0);
// 只保留最外层容器，去掉 dialog_box / 内层 wrapper / footer 重复项
dlgCand = dlgCand.filter(el => !dlgCand.some(o => o !== el && o.contains(el)));

const dlgList = dlgCand.map((el, idx) => {
  const btnPool = Array.from(el.querySelectorAll('button, [role="button"], [class*="lc_btn_"]')).filter(dlgVis);
  const btnEls = btnPool.filter(b => !btnPool.some(o => o !== b && b.contains(o)));
  const buttons = [];
  for (const b of btnEls) {
    const txt = dlgNorm(b.innerText || b.textContent || '');
    if (!txt) continue;
    const br = b.getBoundingClientRect();
    const cls = String(b.className || '');
    buttons.push({
      el: b, text: txt,
      primary: /primary/i.test(cls),
      disabled: !!(b.disabled || b.getAttribute('aria-disabled') === 'true' || /btn__disabled|_disabled_/i.test(cls)),
      x: Math.round(br.x + br.width / 2), y: Math.round(br.y + br.height / 2)
    });
  }
  const rawText = String(el.innerText || el.textContent || '').trim();
  let title = '';
  const titleEl = el.querySelector('.dialog-title, [class*="dialog-title"], [class*="dialog_title"], [class*="header_left_title"]');
  if (titleEl) title = dlgNorm(titleEl.innerText || titleEl.textContent || '');
  if (!title) {
    const first = rawText.split(/\r?\n/).map(dlgNorm).filter(Boolean)[0] || '';
    if (first && first.length <= 30 && !buttons.some(b => b.text === first)) title = first;
  }
  const id = el.id || ((el.querySelector('[id$="_dialog_box"]') || {}).id) || '';
  const rr = el.getBoundingClientRect();
  const rect = { x: Math.round(rr.x), y: Math.round(rr.y), w: Math.round(rr.width), h: Math.round(rr.height) };
  const pts = [[rr.x + rr.width / 2, rr.y + rr.height / 2]];
  for (const b of buttons) pts.push([b.x, b.y]);
  let topmost = false;
  for (const pt of pts) {
    if (pt[0] < 0 || pt[1] < 0) continue;
    try {
      const hit = dlgDoc.elementFromPoint(pt[0], pt[1]);
      if (hit && (el.contains(hit) || hit.contains(el))) { topmost = true; break; }
    } catch (e) {}
  }
  return { el, idx, id, title, rawText, rect, buttons, topmost,
    mention: (title + ' ' + rawText).toLowerCase() };
});
if (dlgList.length && !dlgList.some(d => d.topmost)) dlgList[dlgList.length - 1].topmost = true;

const dlgPub = (d) => ({
  index: d.idx, id: d.id, title: d.title, topmost: d.topmost, rect: d.rect,
  text: d.rawText.length > 4000 ? d.rawText.slice(0, 4000) + '…' : d.rawText,
  truncated: d.rawText.length > 4000,
  buttons: d.buttons.map((b, i) => ({ index: i, text: b.text, primary: b.primary, disabled: b.disabled }))
});
const dlgAction = dlgNorm(a.action || 'list').toLowerCase();
let dlgTopIndex = null;
for (const d of dlgList) if (d.topmost) dlgTopIndex = d.idx;
if (dlgAction === 'list' || dlgAction === 'inspect') {
  return { count: dlgList.length, topmost: dlgTopIndex, dialogs: dlgList.map(dlgPub) };
}
if (!['confirm', 'cancel', 'click'].includes(dlgAction)) {
  throw new Error('未知 action: ' + dlgAction + '（可选 list/confirm/cancel/click）');
}

let dlgPool = dlgList.slice();
const wantId = String(a.dialog_id || a.id || '').trim();
const wantTitle = dlgNorm(a.title || a.dialog_title || '').toLowerCase();
const wantMatch = dlgNorm(a.match || '').toLowerCase();
if (wantId) dlgPool = dlgPool.filter(d => d.id === wantId || d.el.id === wantId);
if (wantTitle) dlgPool = dlgPool.filter(d => d.title.toLowerCase().includes(wantTitle));
if (wantMatch) dlgPool = dlgPool.filter(d => d.mention.includes(wantMatch));
if (a.index !== undefined && a.index !== null && a.index !== '') {
  const wantIndex = Number(a.index);
  dlgPool = dlgPool.filter(d => d.idx === wantIndex);
}
if (!dlgPool.length) {
  const desc = [wantId ? 'id=' + wantId : '', wantTitle ? 'title~' + wantTitle : '',
    wantMatch ? 'match~' + wantMatch : '', a.index != null ? 'index=' + a.index : '']
    .filter(Boolean).join(' ');
  throw new Error('没有匹配的弹窗' + (desc ? '（' + desc + '）' : '') +
    '；当前打开 ' + dlgList.length + ' 个' +
    (dlgList.length ? '：' + dlgList.map(d => (d.title || d.id || '未命名')).join(' / ') : ''));
}
const dlgTarget = dlgPool.filter(d => d.topmost).pop() || dlgPool[dlgPool.length - 1];
const dlgLabel = dlgTarget.title || dlgTarget.id || '未命名弹窗';
const explicit = dlgNorm(a.button || '').toLowerCase();
const confirmLabels = ['应用修改', '确定', '确认', '是', '好的', '好', '继续', '导入', '更新', '保存', '同意', '应用',
  'OK', 'Yes', 'Apply', 'Confirm', 'Save', 'Continue'];
const cancelLabels = ['取消', '关闭', '否', '不保存', '放弃', '暂不', '不', 'Cancel', 'No', 'Close', 'Dismiss', 'Discard'];
let dlgBtn = null;
if (dlgAction === 'click' && !explicit) throw new Error('click 需要 button 参数（要点击的按钮文字）');
if (explicit) {
  dlgBtn = dlgTarget.buttons.find(b => !b.disabled && b.text.toLowerCase() === explicit) ||
    dlgTarget.buttons.find(b => !b.disabled && b.text.toLowerCase().includes(explicit));
  if (!dlgBtn) {
    const dis = dlgTarget.buttons.find(b => b.text.toLowerCase() === explicit || b.text.toLowerCase().includes(explicit));
    if (dis) throw new Error('弹窗「' + dlgLabel + '」的按钮「' + dis.text + '」当前禁用');
  }
} else {
  const labels = dlgAction === 'confirm' ? confirmLabels : cancelLabels;
  for (const w of labels) {
    const lo = w.toLowerCase();
    if (!dlgBtn) dlgBtn = dlgTarget.buttons.find(b => !b.disabled && b.text.toLowerCase() === lo);
  }
  for (const w of labels) {
    if (dlgBtn) break;
    const lo = w.toLowerCase();
    if (lo.length < 2 && /[\u4e00-\u9fff]/.test(lo)) continue;
    dlgBtn = dlgTarget.buttons.find(b => !b.disabled && b.text.toLowerCase().includes(lo));
  }
}
if (!dlgBtn) {
  throw new Error('弹窗「' + dlgLabel + '」里没有找到' +
    (explicit ? '按钮「' + dlgNorm(a.button) + '」' : (dlgAction === 'confirm' ? '确认类按钮' : '取消类按钮')) +
    '；可用按钮: ' + (dlgTarget.buttons.length ? dlgTarget.buttons.map(b => b.text + (b.disabled ? '(禁用)' : '')).join(' / ') : '无'));
}
dlgBtn.el.click();
return { clicked: true, action: dlgAction, button: dlgBtn.text,
  dialog: dlgPub(dlgTarget), open_dialogs_before: dlgList.length };
"""

PCB_EXPORT_EXT = r"""
const dir = String(a.dir || '').replace(/\\/g, '/').replace(/\/+$/, '');
if (!dir) throw new Error('缺少 dir（绝对目录路径）');
const base = String(a.baseName || a.base || 'pcb');
const formats = (Array.isArray(a.formats) && a.formats.length ? a.formats : ['gerber', 'bom', 'pickplace'])
  .map(x => String(x).toLowerCase());
try { await eda.sys_FileSystem.createDirectoryInFileSystem(dir + '/'); } catch (e) {}
const exported = [], failed = [];
const fmt = async (f) => {
  const d = eda.pcb_ManufactureData;
  if (f === 'gerber') { const file = await d.getGerberFile(base); if (!file) throw new Error('Gerber 导出返回空'); return { ext: '.zip', suffix: '-gerber', file }; }
  if (f === 'bom') {
    const t = String(a.bom_type || a.bomType || 'csv').toLowerCase() === 'xlsx' ? 'xlsx' : 'csv';
    const file = await d.getBomFile(base, t, a.template || undefined);
    if (!file) throw new Error('BOM 导出返回空');
    return { ext: '.' + t, suffix: '-bom', file };
  }
  if (f === 'pickplace' || f === 'pnp' || f === 'cpl') {
    const t = a.pickplace_type || a.pickplaceType || 'csv';
    const file = await d.getPickAndPlaceFile(base, t);
    if (!file) throw new Error('坐标文件导出返回空');
    return { ext: '.csv', suffix: '-pnp', file };
  }
  if (f === 'pdf') { const file = await d.getPdfFile(base); if (!file) throw new Error('PDF 导出返回空'); return { ext: '.pdf', suffix: '', file }; }
  if (f === 'netlist') { const file = await d.getNetlistFile(base, a.netlist_type || undefined); if (!file) throw new Error('网表导出返回空'); return { ext: '.net', suffix: '', file }; }
  if (f === 'step' || f === '3d') { const file = await d.get3DFile(base, a.step_type || 'step'); if (!file) throw new Error('STEP 导出返回空'); return { ext: '.step', suffix: '', file }; }
  if (f === '3d_shell' || f === 'shell') { const file = await d.get3DShellFile(base); if (!file) throw new Error('3D shell 导出返回空'); return { ext: '.step', suffix: '-shell', file }; }
  if (f === 'dxf') { const file = await d.getDxfFile(base); if (!file) throw new Error('DXF 导出返回空'); return { ext: '.dxf', suffix: '', file }; }
  if (f === 'ipc_d356a' || f === 'ipc-d-356a' || f === 'd356a') { const file = await d.getIpcD356AFile(base); if (!file) throw new Error('IPC-D-356A 导出返回空'); return { ext: '.txt', suffix: '-ipc-d356a', file }; }
  if (f === 'ipc_2581c' || f === 'ipc-2581c' || f === 'ipc2581') { const file = await d.getIpc2581CFile(base); if (!file) throw new Error('IPC-2581C 导出返回空'); return { ext: '.xml', suffix: '-ipc2581c', file }; }
  if (f === 'odbpp' || f === 'odb' || f === 'odb++') { const file = await d.getOpenDatabaseDoublePlusFile(base); if (!file) throw new Error('ODB++ 导出返回空'); return { ext: '.zip', suffix: '-odbpp', file }; }
  if (f === 'ibom' || f === 'interactive_bom') { const file = await d.getInteractiveBomFile(base); if (!file) throw new Error('交互式 BOM 导出返回空'); return { ext: '.html', suffix: '-ibom', file }; }
  if (f === 'testpoint' || f === 'test_point') { const file = await d.getTestPointFile(base); if (!file) throw new Error('测试点报告导出返回空'); return { ext: '.txt', suffix: '-testpoint', file }; }
  if (f === 'flying_probe' || f === 'flyingprobe') { const file = await d.getFlyingProbeTestFile(base); if (!file) throw new Error('飞针报告导出返回空'); return { ext: '.txt', suffix: '-flyingprobe', file }; }
  if (f === 'altium' || f === 'pcbdoc') { const file = await d.getAltiumDesignerFile(base); if (!file) throw new Error('Altium 导出返回空'); return { ext: '.pcbdoc', suffix: '', file }; }
  if (f === 'pads') { const file = await d.getPadsFile(base); if (!file) throw new Error('PADS 导出返回空'); return { ext: '.txt', suffix: '-pads', file }; }
  if (f === 'idx') { const file = await d.getIdxFile(base); if (!file) throw new Error('IDX 导出返回空'); return { ext: '.idx', suffix: '', file }; }
  if (f === 'disa_footprint' || f === 'disa') { const file = await d.getDisaFootprintFile(base); if (!file) throw new Error('DISA 封装导出返回空'); return { ext: '.zip', suffix: '-disa', file }; }
  if (f === 'pcb_info') { const file = await d.getPcbInfoFile(base); if (!file) throw new Error('PCB 信息导出返回空'); return { ext: '.txt', suffix: '-info', file }; }
  throw new Error('未知格式: ' + f);
};
const started = Date.now();
const budget = Math.max(1000, Math.min(Number(a.export_timeout_ms) || 90000, 110000));
for (const f of formats) {
  const remain = budget - (Date.now() - started);
  if (remain <= 0) { failed.push({ format: f, error: '导出总时间超过 ' + budget + 'ms，已跳过' }); continue; }
  try {
    const out = await withTimeout(fmt(f), remain, '导出 ' + f);
    const path = `${dir}/${base}${out.suffix}${out.ext}`;
    await writeFile(path, out.file, a.overwrite);
    exported.push({ format: f, path, bytes: out.file && out.file.size || 0 });
  } catch (e) { failed.push({ format: f, error: String(e && e.message || e) }); }
}
return { dir, baseName: base, exported, failed, ok: failed.length === 0 };
"""

# ---------------------------------------------------------------- registry

def _need(args: dict, keys: list[str], label: str | None = None) -> str | None:
    for key in keys:
        value = args.get(key)
        if isinstance(value, list):
            if value:
                return None
        elif value not in (None, "", False):
            return None
    return f"缺少 {label or ' 或 '.join(keys)}"


# name: (mode, js, required_any, pcb_writes)
# mode: sch / pcb / any / visible
SPECS: dict[str, tuple[str, str, list[str] | None, bool]] = {
    # schematic
    "sch_drc": ("sch", SCH_DRC, None, False),
    "sch_verify_netlist": ("sch", SCH_VERIFY_NETLIST, None, False),
    "sch_export": ("sch", SCH_EXPORT, ["dir"], False),
    "sch_update_texts": ("sch", SCH_TEXT_UPDATE, ["items", "match"], True),
    "sch_update_wires": ("sch", SCH_WIRE_UPDATE, ["items", "ids", "net"], True),
    "sch_add_buses": ("sch", SCH_BUSES, ["items", "ids"], True),
    "sch_add_graphics": ("sch", SCH_GRAPHICS, ["items", "ids"], True),
    "sch_add_ports": ("sch", SCH_PORTS, ["items"], True),
    "sch_insert_cbb": ("sch", SCH_INSERT_CBB, ["items", "mode", "source", "symbolFile", "symbol_file", "file"], True),
    "sch_function_groups": ("sch", SCH_FUNCTION_GROUPS, None, True),
    "sch_rect_edit": ("sch", SCH_RECT_EDIT, ["action", "ids", "items"], True),
    # pcb
    "pcb_export": ("pcb", PCB_EXPORT_EXT, ["dir"], True),
    "pcb_modify_tracks": ("pcb", PCB_MODIFY_TRACKS, ["items", "ids"], True),
    "pcb_remove_components": ("pcb", PCB_REMOVE_COMPONENTS, ["designators", "designator", "ids", "id"], True),
    "pcb_add_keepout": ("pcb", PCB_KEEPOUT, ["action", "items", "ids"], True),
    "pcb_pour": ("pcb", PCB_POUR, ["action", "items", "ids", "net", "layer"], True),
    "pcb_modify_vias": ("pcb", PCB_MODIFY_VIAS, ["items", "ids", "net"], True),
    "pcb_update_pads": ("pcb", PCB_UPDATE_PADS, ["items"], True),
    "pcb_update_components": ("pcb", PCB_UPDATE_COMPONENTS, ["items"], True),
    "pcb_query": ("pcb", PCB_QUERY, None, False),
    "pcb_drc_config": ("pcb", PCB_DRC_CONFIG, ["action", "configuration", "net_rules", "region_rules"], True),
    "pcb_netclass": ("pcb", PCB_NETCLASS, ["action", "name"], True),
    "pcb_diff_pair": ("pcb", PCB_DIFF_PAIR, ["action", "name"], True),
    "pcb_fanout": ("pcb", PCB_FANOUT, ["options", "designators", "designator"], True),
    "pcb_add_shapes": ("pcb", PCB_ADD_SHAPES, ["items"], True),
    "pcb_add_fill": ("pcb", PCB_ADD_FILL, ["items"], True),
    "pcb_add_image": ("pcb", PCB_ADD_IMAGE, ["items"], True),
    "pcb_add_dimensions": ("pcb", PCB_ADD_DIMENSIONS, ["items"], True),
    "pcb_equal_length": ("pcb", PCB_EQUAL_LENGTH, ["action", "name"], True),
    "pcb_pad_pair_group": ("pcb", PCB_PAD_PAIR_GROUP, ["action", "name"], True),
    "pcb_layers": ("pcb", PCB_LAYERS, ["action", "layer"], True),
    "pcb_render_3d": ("pcb", PCB_RENDER_3D, ["action", "path", "camera"], False),
    "pcb_dfm": ("pcb", PCB_DFM, ["action"], False),
    "pcb_net_info": ("pcb", PCB_NET_INFO, ["action", "net", "nets"], False),
    # 自研几何连通预检：js 留空，在 execute() 里抓 snapshot 后交 cortexia_pcb_connect 用 Python 算
    "pcb_connectivity": ("pcb", "", None, False),
    # library / project / docs
    "eda_lib_search": ("any", LIB_SEARCH, None, False),
    "eda_lib_get": ("any", LIB_GET, ["uuid"], False),
    "eda_schematic_pages": ("visible", SCHEMATIC_PAGES, ["action"], True),
    "eda_document_control": ("visible", DOCUMENT_CONTROL, ["action"], True),
    "eda_project_manage": ("any", PROJECT_MANAGE, ["action"], True),
    "eda_boards": ("visible", BOARDS, ["action"], True),
    "eda_lib_manage": ("any", LIB_MANAGE, ["kind", "action", "library_uuid"], True),
    "eda_lib_wizard": ("any", LIB_WIZARD, ["params"], True),
    "eda_lib_import": ("any", LIB_IMPORT, ["format", "path", "files"], True),
    "eda_panel": ("visible", PANEL, ["action"], True),
    "eda_design_compare": ("any", DESIGN_COMPARE, ["action"], False),
    # view
    "eda_render_view": ("visible", EDA_RENDER_VIEW, ["path"], False),
    "eda_markers": ("visible", EDA_MARKERS, ["action", "markers", "issues"], False),
    "eda_select": ("visible", EDA_SELECT, ["action", "ids"], False),
    "eda_zoom": ("visible", EDA_ZOOM, ["action", "region", "rect", "x"], False),
    "eda_dialog": ("visible", EDA_DIALOG, None, False),
}

# Actions that are read-only even though tool tagged write; skip PCB activation when pure read action
READ_ACTIONS = {
    "pcb_add_keepout": {"list", "get"},
    "pcb_pour": {"list", "get", "status", "verify"},
    "pcb_drc_config": {"get", "list_configs", "get_config", "pour_connect_get"},
    "pcb_netclass": {"list"},
    "pcb_diff_pair": {"list"},
    "pcb_equal_length": {"list"},
    "pcb_pad_pair_group": {"list"},
    "pcb_layers": {"list", "stackup"},
    "pcb_net_info": {"all", "info", "primitives", "length"},
    "pcb_modify_tracks": {"list"},
    "pcb_modify_vias": {"list"},
    "pcb_remove_components": {"list"},
}

DELETE_ACTIONS = {
    "eda_project_manage": {"delete", "delete_folder"},
    "eda_boards": {"delete", "delete_board"},
    "eda_panel": {"delete"},
    "eda_lib_manage": {"delete"},
}


def execute(tool_name: str, args: dict, root, h) -> dict | None:
    """执行扩展工具；不是扩展工具时返回 None，交回 tools.py 原分发。"""
    spec = SPECS.get(tool_name)
    if spec is None:
        return None
    mode, js, required, _writes = spec
    if required:
        err = _need(args, required)
        if err:
            return h.fail(err)
    action = str(args.get("action") or "").lower()
    if tool_name in DELETE_ACTIONS and action in DELETE_ACTIONS[tool_name] and not args.get("confirm"):
        return h.fail("删除类操作必须显式传 confirm=true")
    if tool_name == "pcb_add_keepout" and not action:
        args = dict(args, action="create" if args.get("items") else "list")
    try:
        if mode == "pcb":
            sid, err = h.prefer_visible(args)
            if err:
                return h.fail(err)
            if action not in READ_ACTIONS.get(tool_name, set()):
                act = h.ensure_pcb_active(sid)
                if isinstance(act, dict) and act.get("ok") is False:
                    return act
        elif mode == "sch":
            sid, err = h.prefer_visible(args)
            if err:
                return h.fail(err)
            act = h.ensure_sch_active(sid)
            if isinstance(act, dict) and act.get("ok") is False:
                return act
        elif mode == "any":
            sid, err = h.any_session(args)
            if err:
                return h.fail(err)
        else:
            sid, err = h.prefer_visible(args)
            if err:
                return h.fail(err)
        if tool_name == "pcb_connectivity":
            # 自研：抓几何 -> Python 侧按网建连通图算断开/间距，不跑 EDA DRC
            try:
                import cortexia_pcb_connect as _pc
                data = _pc.snapshot(sid)
                report = _pc.analyze(data, args)
                return h.ok(value=report)
            except Exception as exc:  # noqa: BLE001
                return h.fail(f"连通预检失败: {type(exc).__name__}: {exc}")
        payload = {k: v for k, v in args.items() if k not in ("session_id", "timeout_ms")}
        timeout_ms = max(1000, min(int(args.get("timeout_ms") or 180000), 600000))
        return h.invoke(sid, COMMON + js, payload, timeout_ms)
    except Exception as exc:  # noqa: BLE001
        return h.fail(f"{type(exc).__name__}: {exc}")
