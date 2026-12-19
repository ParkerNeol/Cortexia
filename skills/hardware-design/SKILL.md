---
name: hardware-design
description: 当用户要做硬件方案设计、画原理图、画 PCB、选型、出 BOM/Gerber/坐标文件或准备嘉立创下单时使用，用 eda 插件驱动嘉立创EDA专业版，配合 component-hub 查库存
enables:
  - eda_status
  - eda_open
  - eda_invoke
  - eda_search
  - eda_paths
  - eda_documents
  - eda_open_document
  - eda_doc_api
  - eda_close
  - sch_read
  - sch_place_components
  - sch_add_net_labels
  - sch_add_wires
  - sch_connect_pins
  - sch_update_components
  - sch_replace_components
  - sch_remove_primitives
  - sch_add_texts
  - sch_remove_pin_wires
  - eda_ext_call
  - sch_layout
  - sch_audit
  - pcb_route
  - pcb_audit
  - pcb_state
  - pcb_sync_schematic
  - pcb_set_outline
  - pcb_set_copper_layers
  - pcb_add_components
  - pcb_add_tracks
  - pcb_add_vias
  - pcb_check_drc
  - pcb_export
  - pcb_review
  - pcb_move
  - pcb_layout
  - pcb_place
  - pcb_ca_place
  - ch_search
  - ch_low_stock
---

# 硬件方案设计（eda 插件 + 嘉立创EDA）

工具：`eda_*` 驱动本机嘉立创EDA专业版（lceda-pro CLI），`ch_*` 查元器件库库存。
产出全部落在 `workspace/项目/<项目名>/`：方案文档、工程目录（.eprj3）、导出文件。

## 流程

**一次做完**：方向确定后（用户说"按默认""继续""直接做"），在同一回合里把 选型 → 建工程 → 放器件 → 原理图排版/审计 → PCB 布局布线 → 导出 全部做完；不要每走一步就停下汇报或问「要不要继续」，只在最后统一汇报工程路径、导出文件、DRC 结果和未解决项。中途缺料/缺编号不是停下的理由，按第 4 条用平替。

1. 需求：确认输入/输出、供电、尺寸、接口、成本、数量。缺关键参数就问，其余按常规值先做再标假设。
2. 选型 + 读数据手册：先用 `eda_search` 按型号找器件和 C 编号；已有编号用 `getByLcscIds` 拿 `otherProperty.Datasheet` URL，用 `fetch_page` 找 PDF（`atta.szlcsc.com/...pdf`），存 `datasheets/<型号>.pdf`，用 `cortexia_files.extract` 读文本。引脚连接以 datasheet 为准；读不到就在方案里标「未核实」。
3. 方案文档 `方案.md`：模块划分、选型表（立创 C 编号 + 封装 + 关键参数 + datasheet）、电源预算、引脚分配、接口定义、风险与替代料。
4. 查库存 + 选型：`ch_search` / `ch_low_stock`。缺料优先 Basic Part、有库存、0603/0805/SOT-23 等常规封装。
   **缺 C 编号/参数就用平替**：按已确认的关键参数（耐压、电流、精度、封装、饱和电流）用 `eda_search` 找相近料号，在选型表里标「平替」和替换依据，不要停下来等用户给编号；`eda_search` 搜不到再 `https://so.szlcsc.com/global.html?k=<型号>` 或本地 component-hub 兜底。
   **仍然取不到编号的料**：把型号 + 关键参数写进方案/BOM，标「待补编号」，先完成其余部分，
   不要为单个料卡住整条流程。
5. 建工程：`eda_status` 确认 connected=true → `eda_open`（headless 默认 true）→ `dmt_Project.createProject(friendly, name, ..., 'EPRJ3')` + `openProject` + `waitForReady`；工程落盘在 `eda_paths` 的 projects 目录，`.eprj3` 与编辑器双向同步。
6. 原理图：优先用 `sch_place_components` 放器件、`sch_add_net_labels` / `sch_add_wires` / `sch_connect_pins` 连线（走 Cortexia EDA Bridge 扩展，需可见会话且已导入）；扩展没加载时再退回 `eda_invoke` 成批做。
   改错不要删了重放：改参数/位号/位置用 `sch_update_components`（properties 里写 Value/Footprint），换料用 `sch_replace_components`（保留 Unique ID 和 PCB 关联），删标签/符号/文本/导线用 `sch_remove_primitives`（id 从 `sch_read` 取），只拆某个引脚用 `sch_remove_pin_wires`，注释用 `sch_add_texts`。
   注意 `updateComponents` 的 `Value` 只改原理图显示值，BOM 仍按器件号；真要换料必须用 `sch_replace_components`，否则原理图写 2.2k、BOM 还是 10k。
7. 原理图排版：先 `sch_read` 看器件和网络标签，再 `sch_layout`（显式传 `groups` 最稳；不给就自动分区）。它会按功能画分区框、区内排开器件、把标签拉到引线末端并错开，装不下时自动升图幅（A4→A3→A2→A1）。落盘后自动跑一次 `sch_audit`，`counts` 全 0 才算过。
8. PCB：`pcb_state` 看现状 → `pcb_sync_schematic` 同步网表 → **布局前** `pcb_review(stage=before)` 拿板框/器件/连接器度量 + 链图里的布局专家知识，先定分区、电源流向和板框 → `pcb_set_outline` → `pcb_ca_place` 摆放 → **布局中** `pcb_review(stage=during)` 对照知识条目看数字（利用率、最大空白区、连接器间距与贴边、去耦到电源脚距离、重叠），不合理就调 `pcb_ca_place`/`pcb_place`/`pcb_set_outline` 再查 → `pcb_route`（自研，4 层+平面+45 度；**不要用编辑器自带自动布线**）→ 需要补线/补孔用 `pcb_add_tracks`/`pcb_add_vias` → **布局后** `pcb_review(stage=after)` + `pcb_check_drc` 到 0。规则以 `pcb_review` 召回的专家知识为准（布局原则/连接器与板框/DC-DC 等），audit 数字只作参考，不适用的条目（如本板无晶振）在汇报里说明。同步后器件落在**原理图坐标**上（常在板框外），后续用 `pcb_ca_place` 排（核心 IC 居中、连接器贴边相邻成簇（按插拔空间，不撑满板宽）、去耦电容锚到电源引脚、两脚无源件贴所服侍的引脚），或按器件范围反推板框尺寸。走线只能落铜层（top/bottom/inner1..）；板框必须用 Polyline（`pcb_set_outline` 已封装），线对象画不了板框层和丝印层。
9. 导出：优先 `pcb_export({dir, formats})` 一次导出 Gerber/BOM/坐标（目录必须绝对路径、用 / 分隔；同名文件不会被覆盖，要重导先删旧文件）。要单独调时用 `sch_ManufactureData.getNetlistFile('x','Protel2')`、`getBomFile('x','csv')`、`pcb_ManufactureData.getGerberFile` 等，配 `sys_FileSystem.saveFileToFileSystem(完整文件路径, file)`；返回 false 说明同名文件已存在或没权限。
10. 收尾：汇报工程路径、导出文件、DRC 结果、未解决项。`eda_close` 只关自己开的会话。

## 原理图分区排版（sch_layout）

- `sch_read` 看器件/引脚/标签 → `sch_layout` 分区、排布、画框、标签归位 → `sch_audit` 验收。
- 分区名固定：电源 / 主控 / 时钟 / 复位 / 调试接口 / USB接口 / 接口 / LED指示 / 其他。显式 `groups` 每项 `{name, members:[位号]}`，没列出的自动归类。
- 每区一个矩形框，标题在框左上；框与框留间距；区内器件按网络关联成行排开，间距按「器件外框 + 引脚 + 标签文字」算，不重叠。
- **网络标签是「引线 + 文字」**：EDA 的 `updateNetLabel` 只挪文字、不动引线，会把网断掉。正确做法是删标签+删旧引线，再拉新引线 + `addNetLabel`。`sch_layout` 已封装，不要手写。
- 标签文字在引线末端**总是向右**延伸，`rotation` 不改左右；左侧引脚要把锚点再左移一个文字宽度。接引脚时 `mirror` 也常被忽略，按实测几何算。
- 图幅：A4=1170×825、A3=1655×1170、A2=2338×1652、A1=3304×2338（10mil）。装不下时 `sch_layout` 自动升图幅。
- `sch_audit` 返回 component_overlap / label_overlap / label_on_component / text_overlap / text_on_component，验收要求全 0。
- **不要把画布拖到超大坐标再批量操作**：器件一旦飞到几万单位外，`waitForAllDocsConsistent` 会卡到超时。批量移动优先用 Source API（`sch_SourcePrimitiveComponent.update` + `waitForPersistReady`），几秒完成；画布 API 只做少量收尾。
- 画布 `sch_PrimitiveText.create` 可能写出缺 `strikeout` 的 TEXT 记录，工程会因此打不开。分区标题优先用 Source 文本，或写完后 `format validate` 检查并补字段。重排后务必跑一次 `eda_validate`。编辑器被脚本搞坏（菜单损坏/扩展卸不掉）时，客户端按三次 F12 在控制台执行 `window.location.href='https://client/editor?safetyMode=true'` 可临时禁用扩展/脚本。

## 接口事实（v4.1.128 半离线实测）

- 类都挂 `eda.` 下，实例名 = 类名前缀小写 + 其余原样（`SCH_PrimitiveComponent`→`eda.sch_PrimitiveComponent`、`DMT_Board`→`eda.dmt_Board`）；裸写类名报 `is not defined`；`I` 开头的 `ISCH_*/IPCB_*` 是图元对象（`getState_*`），由操作类返回、不挂 `eda`。操作类失败**抛 `SYS_ApiError`**（看 `error.code`）；`*_Source*` 源数据接口**不抛异常**、返回 `{ok,error}`，写完异步落盘、立刻读可能是旧数据，部分接口返回 `NOT_IMPLEMENTED`。
- **找器件**：优先 `eda_search`（走 `lib_Device.search(型号)`，官方支持，半离线系统库完整可用，返回 name/uuid/libraryUuid/lcsc），拿到 uuid+libraryUuid 即可放置；已有 C 编号用 `lib_Device.getByLcscIds('C25804')`。`batchSearchDevices` 等批量接口可能报错，别用。
- `getByLcscIds` 返回 `{name, libraryUuid, symbol:{uuid}, footprint, otherProperty}`；`add` 要的是**器件 name + libraryUuid**，不是符号 uuid。
- 引脚名和相对坐标用 `lib_Symbol.getGeometry(symbolUuid, libraryUuid)`；`sch_SourcePin.getGeometry` 只给绝对坐标、没有引脚名。
- Source 类**没有批量读**，但画布类有：`sch_PrimitiveComponent.getAllPrimitiveId()` + `get(ids[])`（带 `getAllPins`）。读之前先 `openDocument(pageUuid)` + `waitForDocumentReady(tabId)` + `sch_Document.waitForAllDocsConsistent()`。
- 网络标签 `addNetLabel({...ctx, net, x, y, rotation})` 贴在引脚端点上就能建网，**不需要导线**。但它会自动生成 30 单位引线，文字在引线末端向右延伸，`rotation` 只影响上下，左引脚标签容易压回器件；要整齐用 `sch_layout`。
- 相邻标签的文字框重叠会被并成同一网络并报 `PARAM_INVALID 网络名冲突`；同名网络的两处标签至少隔 60 单位，或用 `sch_SourcePrimitiveWire.add({line:[[x,y],[x2,y2]], net})` 拉一段短线。
- 导线端点必须和引脚坐标完全一致，只能横平竖直，不吸附；`line` 每个顶点都保留，一次调用建一个独立导线组；连通只在同一 WIRE 组内成立，十字交叉中段不算连通，斜线直接拒。电源/地符号用 `addNetFlag`（电源朝上、地朝下）。
- 工程信息用 `dmt_Project.getCurrentProjectInfo()`（`getCurrentProject` 不存在）；`createProject` 后显式补 Board/Schematic 页再 `waitForReady`。
- `sch_SourcePrimitiveComponent.get` 必须传 projectId+schematicName+pageName+designator、返回 `{ok,value}`；`update` 必须传 primitiveId；`replace` 必须 primitiveId+工程三件套+libraryUuid+name。放器件用 `.add` 不用 `sch_PrimitiveComponent.create`；properties 里 Symbol/Footprint/Unique ID 等保留键不要传。半离线 `get` 常回旧快照，用 `sch_audit`/网表判定。

## 关键陷阱

- 一个工程可能同时有两个 alive 会话（一个 `path:null` 的空壳）。只对 path 指向工程目录的那个动手；`eda_sessions` 只列 alive，别把空壳当环境异常。
- 别每轮重新确认环境。工具定义用一次 `tool_search` 的 `select:` 批量取（列出要用的 eda_/sch_/pcb_ 名），不要一个工具搜一次；API 签名本文和模板已给，别反复 `eda_doc_api`。建工程、放置、打标、DRC 各一个 invoke，脚本内部循环。
- 旧会话放的器件可能缺 device/footprint 绑定，DRC 报 `MISSDEVICE` / `MISSFOOTPRINT`；用 `sch_SourcePrimitiveComponent.replace` 传 `primitiveId + 工程三件套 + libraryUuid + name` 重绑，位号和 Unique ID 保留。
- `createBoard(schUuid, pcbUuid)` 返回的名字可能与工程树不一致；用 `schematic.uuid === schUuid` 去 `info.data` 找 board。
- 写 Source 后 `waitForPersistReady({projectId, timeoutMs:60000})` 再 `save()`；DRC/网表前 `waitForAllDocsConsistent()`。
- PCB 坐标单位是 **mil**。板框必须用 `pcb_MathPolygon.createPolygon` + `pcb_PrimitivePolyline.create('', 11, polygon, 10, false)`（层 11 = BOARD_OUTLINE）；`pcb_PrimitiveLine` 不支持板框层。
- PCB 规范：动手前读 `workspace/notes/PCB-Layout设计规范-提炼.md` 第六节。`pcb_audit` 是它的可执行版，失败项直接说原因，重点看 `routing_complete`（还没布通的网）、`pad_short`（异网焊盘重叠，真短路）、`component_overlap`（器件外框重叠）。后两条是摆放问题，直接 `pcb_place` 自动消解；要手工微调才用 `pcb_layout` 拿坐标配 `pcb_move`。`pcb_ca_place` 是元胞自动机整体重排：固定器件当锚点，其余器件/器件组先全局选址再邻域松弛，去耦/晶振/CC/复位/BOOT 的锚点半径是硬约束。返回 `checks` 里的几何审计前后对比，先 `apply=false` 看 `checks.planned` 不低于 `checks.baseline` 再 `apply=true`；落盘后必须重跑 `pcb_route`（旧走线不会跟着动）。不要用走线去迁就，也别自己读 pad 属性（`c.pads` 是空属性，坐标全是 0）。手写 JS 时签名是 `await eda.pcb_PrimitiveComponent.modify(primitiveId, {x, y, rotation})`，改完必须 `get(primitiveId)` 回读才看得到新值；`doc api` 查文档用大写类名 `PCB_PrimitiveComponent`，运行时的类名是小写。
- `pcb_route` 直接在会话里下线段和过孔，没有作业模型；整体重布先 `clear_existing=true`，否则旧走线会被当成障碍。编辑器自带的自动布线效果差，不用。
- 空工程直接调 `pcb_ManufactureData.getBomFile` 会挂住；先导入器件再导出。
- `saveFileToFileSystem` 不覆盖已有文件；子目录先 `createDirectoryInFileSystem`。
- 下单 API 只返回 URL，不要自动打开，先问用户。

## 原理图模板

```js
const info = await eda.dmt_Project.getCurrentProjectInfo();
const board = info.data.find(b => b.schematic && b.schematic.page && b.schematic.page.length);
const ctx = { projectId: info.uuid, schematicName: board.schematic.name, pageName: board.schematic.page[0].name };
for (const [des, lcsc, x, y] of parts) {
  const dev = await eda.lib_Device.getByLcscIds(lcsc);
  const r = await eda.sch_SourcePrimitiveComponent.add({ ...ctx, libraryUuid: dev.libraryUuid, name: dev.name, x, y, designator: des, rotation: 0 });
  if (!r.ok) log.push([des, r.error]);
}
// 标签坐标 = 器件锚点 + 符号引脚相对坐标（rotation 0 时直接相加）
const g = await eda.lib_Symbol.getGeometry(dev.symbol.uuid, dev.libraryUuid);
await eda.sch_SourcePrimitiveAttribute.addNetLabel({ ...ctx, net: 'VCC3V3', x: 300 + g.pins[0].x, y: 400 + g.pins[0].y, rotation: 180 });
await eda.sch_SourceDocument.waitForPersistReady({ projectId: ctx.projectId, timeoutMs: 60000 });
await eda.sch_Document.save();
```

## 卡住与常见失败

- 工具报错，或提示「同一调用已连续 N 次，结果不会变」时，不要原样重试：换参数、换工具，或改用本文已有调用。签名见「接口事实」，`eda_doc_api` 只查本文没覆盖的少数接口，别一个接口查一次。
- 读 canvas（`sch_read`/`sch_layout`/`sch_audit`）前用 `eda_open_document`（内部 `openDocument` + `waitForDocumentReady`）打开目标图页，uuid 用 `eda_documents` 拿；别用 `activateDocument`/`getDocumentReadyState`/`getCurrentDocumentInfo`（后者不是函数）。headless 会话读不了文档，插件会自动重定向到同工程可见会话；没有可见会话就 `eda_open` headless=false，不要叫用户手动打开。Source 放器件可不打开文档。
- `sch_read` 已返回每个引脚坐标（`components[].pins[].x/y`）和 `net_flags`，接线/贴标签的坐标一次拿全，别再用 `eda_invoke` 调 `getAllPinsByPrimitiveId` 重复读；拿到坐标后在一次 invoke 里循环把全部 `addNetLabel` 贴完，再 `sch_read`/`sch_audit` 验收一次。半离线 `get` 可能回旧快照，连通性交给 `sch_audit`/网表/DRC 判定。
- 参考设计里的无源件（BOOT/SS/COMP、软启动、补偿、去耦）按 datasheet 典型应用电路直接补，缺料按参数平替，不要因为参考电路没列全就停下来问用户。
- `sch_place_components` 返回的 `primitiveId` 要留着：删除器件用 `eda.sch_SourcePrimitiveComponent.remove({primitiveId, withWires:true})`，只认 `primitiveId`（传 designator 报 `PARAM_REQUIRED`）。`sch_connect_pins` 走 Source，不依赖画布，放完件即可连。`sch_remove_primitives` 删 `wire` 会连带整条连通网络（Source 侧一个网络只留一个导线组），只要拆某个引脚就改用 `sch_remove_pin_wires`。
- 多次尝试仍不通时，把当前状态和阻塞点写进方案.md，先把能做的（布局、其余网络、导出）做完，再统一说明并给解决建议，不要空停在验证上。

## 边界

- lceda-pro CLI 不支持 SPICE 仿真、电磁/热仿真、3D 光追导出；需要这些要明说。
- AI 生成的原理图必须用网表/DRC 验证，不能只看 `ok:true`；`sch_Drc.check(false,false,true)` 取详细条目。写脚本前用 `eda_doc_api` 确认签名。

最后校验: 2026-12-19