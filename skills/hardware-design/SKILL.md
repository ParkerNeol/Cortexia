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
  - sch_route_nets
  - sch_no_connect
  - sch_add_net_flags
  - sch_rect_list
  - sch_rect_remove
  - pcb_route
  - pcb_autoroute
  - pcb_clear_routing
  - pcb_baseline
  - pcb_diff
  - pcb_rollback
  - pcb_recreate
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
  - pcb_move_text
  - pcb_add_texts
  - pcb_label_pins
  - pcb_place_designators
  - pcb_add_cutout
  - pcb_add_holes
  - pcb_normalize_text
  - pcb_visualize
  - pcb_layout
  - pcb_place
  - pcb_ca_place
  - pcb_resize_pads
  - pcb_remove_texts
  - pcb_remove_vias
  - sch_drc
  - sch_verify_netlist
  - sch_export
  - sch_update_texts
  - sch_update_wires
  - sch_add_buses
  - sch_add_graphics
  - sch_add_ports
  - sch_insert_cbb
  - sch_function_groups
  - sch_rect_edit
  - pcb_modify_tracks
  - pcb_remove_components
  - pcb_add_keepout
  - pcb_pour
  - pcb_modify_vias
  - pcb_update_pads
  - pcb_update_components
  - pcb_query
  - pcb_drc_config
  - pcb_netclass
  - pcb_diff_pair
  - pcb_fanout
  - pcb_add_shapes
  - pcb_add_fill
  - pcb_add_image
  - pcb_add_dimensions
  - pcb_equal_length
  - pcb_pad_pair_group
  - pcb_layers
  - pcb_render_3d
  - pcb_dfm
  - pcb_net_info
  - eda_lib_search
  - eda_lib_get
  - eda_schematic_pages
  - eda_document_control
  - eda_project_manage
  - eda_boards
  - eda_lib_manage
  - eda_lib_wizard
  - eda_lib_import
  - eda_panel
  - eda_design_compare
  - eda_render_view
  - eda_markers
  - eda_select
  - eda_zoom
  - eda_dialog
  - ch_search
  - ch_low_stock
---

# 硬件方案设计（eda 插件 + 嘉立创EDA）

工具：`eda_*` 驱动本机嘉立创EDA专业版（lceda-pro CLI），`ch_*` 查元器件库库存。
产出全部落在 `workspace/项目/<项目名>/`：方案文档、数据手册、工程目录（.eprj3）、导出文件。开工先用 `project_create` 建好这个项目目录（新建、续做、旧目录不见了都先建）；所有写盘只写这里，导出目录用绝对路径 `E:/Cortexia/workspace/项目/<项目名>/`，**不要写 `workspace/exports/`**。EDA 工程本身落在 `eda_paths` 的 projects 目录，建好后把工程路径写进方案/README。

## 流程

**一次做完**：方向确定后（用户说"按默认""继续""直接做"），在同一回合里把 选型 → 建工程 → 放器件 → 原理图排版/审计 → PCB 布局布线 → 导出 全部做完；不要每走一步就停下汇报或问「要不要继续」，只在最后统一汇报工程路径、导出文件、DRC 结果和未解决项。中途缺料/缺编号不是停下的理由，按第 4 条用平替。**不要带着未通过的审计项收尾**：`sch_audit` / `pcb_audit` / `pcb_review` 还有失败项时继续找办法修（换参数、换工具、用 `eda_invoke` 查/试，或提出新的工具方法），直到全过；确实受工具/EDA 硬约束做不到时，才作为未解决项汇报，并写清已尝试的办法和找到的可行方法。**找到的解决办法要汇报**：最终回答单独列「可固化方法」一节——问题 → 解决办法 → 建议固化到哪个工具（`sch_layout`/`sch_route_nets`/`pcb_*` 等），方便用户决定是否固化成功能。

1. 需求：确认输入/输出、供电、尺寸、接口、成本、数量，以及机械安装要求：是否需要挖槽/开槽、安装孔位置与孔径（M3 约 126mil）、固定方式、外壳/限高约束。缺关键参数就问，其余按常规值先做再标假设。
2. 选型 + 读数据手册：先用 `eda_search` 按型号找器件和 C 编号；已有编号用 `getByLcscIds` 拿 `otherProperty.Datasheet` URL，用 `fetch_page` 找 PDF（`atta.szlcsc.com/...pdf`），存 `datasheets/<型号>.pdf`。**数据手册一律派给外部 agent 解析**：调 `ext_dispatch` 把 PDF 路径交给 WorkBuddy，任务描述里写明允许它自行安装并运行 pdftotext / pymupdf / OCR，要求输出结构化全文加精确抽取（引脚定义与编号、电气参数表、绝对最大额定值、封装尺寸、表号图号页码），不做摘要压缩；`ext_status` 轮询，`ext_accept` 验收输出文件是否覆盖全篇。不要用 `cortexia_files.extract` 或 `read_file` 自己啃 PDF——用户明确要求 PDF/PPT 全部外派，token 成本不是限制。解析结果落 `datasheets/<型号>.txt`，后续引参数注明页码。引脚连接以 datasheet 为准；读不到就在方案里标「未核实」。
3. 方案文档 `方案.md`：模块划分、选型表（立创 C 编号 + 封装 + 关键参数 + datasheet）、电源预算、引脚分配、接口定义、风险与替代料。
4. 查库存 + 选型：`ch_search` / `ch_low_stock`。缺料优先 Basic Part、有库存、0603/0805/SOT-23 等常规封装。
   **缺 C 编号/参数就用平替**：按已确认的关键参数（耐压、电流、精度、封装、饱和电流）用 `eda_search` 找相近料号，在选型表里标「平替」和替换依据，不要停下来等用户给编号；`eda_search` 搜不到再 `https://so.szlcsc.com/global.html?k=<型号>` 或本地 component-hub 兜底。 **仍然取不到编号的料**：把型号 + 关键参数写进方案/BOM，标「待补编号」，先完成其余部分，不要为单个料卡住整条流程。
5. 建工程：`eda_status` 确认 connected=true → `eda_open`（headless 默认 true）→ `dmt_Project.createProject(friendly, name, ..., 'EPRJ3')` + `openProject` + `waitForReady`；工程落盘在 `eda_paths` 的 projects 目录，`.eprj3` 与编辑器双向同步。
6. 原理图：先按「电路计算与 ERC 预检」跑计算器和网表 ERC，再用 `sch_place_components` 放器件、`sch_add_net_labels`（或 `sch_add_wires` / `sch_connect_pins`）把网络建出来；网络名是后续自动连线的依据。`sch_layout` 会按导线优先重建连线，`sch_route_nets` 不移动器件只重布线；手工打叉用 `sch_no_connect`，手工放电源/地符号用 `sch_add_net_flags`。
   改错不要删了重放：改参数/位号/位置用 `sch_update_components`（properties 里写 Value/Footprint），换料用 `sch_replace_components`（保留 Unique ID 和 PCB 关联），删标签/符号/文本/导线用 `sch_remove_primitives`（id 从 `sch_read` 取），只拆某个引脚用 `sch_remove_pin_wires`，注释用 `sch_add_texts`。
   注意 `updateComponents` 的 `Value` 只改原理图显示值，BOM 仍按器件号；真要换料必须用 `sch_replace_components`，否则原理图写 2.2k、BOM 还是 10k。
7. 原理图排版与连线：先 `sch_read` 看器件和网络，再 `sch_layout`（显式传 `groups` 最稳；不给就自动分区）。默认 `wire_first=true`：**同分区内**能布通的信号网络用正交导线连接（避让器件、标签、位号和值文字及已有导线）；**跨分区的信号网络一律改用命名网络标签**（每端引脚贴标签，不拉跨区导线）；电源/地符号按引脚方向旋转使符号朝外（Power rotation=(pin_rot-90)%360，Ground rotation=(pin_rot+90)%360，朝上/朝下/朝左/朝右均可，不强制地朝下、电源朝上）；悬空引脚自动标为非连接（打叉）。`clean_orphans` 默认 true，画新分区框前先清掉旧分区框/孤立框和框内标题，不会叠出两套边框；孤框排查用 `sch_rect_list`，单独清理用 `sch_rect_remove`。分区按信号流从左到右排（电源/输入在左、主控居中、接口/输出在右），画分区框写功能名，装不下自动升图幅（A4→A3→A2→A1）。落盘后自动跑 `sch_audit`，`counts` 全 0 才算过（同分区多脚信号网只贴标签会报 `label_only_signal`，跨分区信号网允许只贴标签；电源/地缺符号会报 `power_ground_flags_missing`；位号/值/标签文字压导线报 `text_on_wire`、压器件/符号报 `text_on_symbol`）；要改回全标签传 `wire_first=false`，不想自动打叉传 `auto_nc=false`。分区宽默认受图幅约束、放不下自动换行，避免横排超纸。
8. PCB：按「PCB 绘制流程」七步走（`pcb_state` 看现状 → `pcb_sync_schematic` 同步网表 → 构思布局 → 摆件 → 布线/必要过孔 → 铺铜/补过孔 → 顶层丝印 → DRC 清零；细则见下节）。**布局前** `pcb_review(stage=before)` 看板框/器件度量，`sch_read` 读取器件网络并整理原理图功能分区 → `pcb_set_outline`（需求阶段没确认过就顺带问用户是否需要挖槽/安装孔以便固定，需要则 `pcb_add_cutout` 开槽、`pcb_add_holes` 打安装孔）→ `pcb_layout` 读每颗器件与每个焊盘的坐标/网络，AI 结合 `sch_read` 功能分区逐颗定位置与朝向（去耦电容贴对应电源脚、晶振及负载电容靠 MCU 振荡脚、连接器贴边朝外、主控按信号流），用 `pcb_move` 分批落位并把摆放依据写进回复；`pcb_review(stage=during)` 回读重叠/短路/出框，没达标由 AI 继续调坐标。`pcb_ca_place` 仅可选冷启动建议（apply=false 拿候选）、`pcb_place` 仅通用兜底消解残余重叠（`fixed` 指定 AI 要锁的器件），都不作默认设计大脑。同步后器件常在板框外，需先调整板框或把器件纳入可行范围。→ **布局中** `pcb_review(stage=during)` → 重布前 `pcb_clear_routing` 清旧走线 → `pcb_route`（自研执行器：AI 传 layers/power_net/net_widths/net_order/clearance/allow_vias 定策略；默认只走两层，地网走表层 GND 铺铜+缝合过孔，电源网按 net_widths 加宽直连、不无故打过孔绕底层/内层，不再自动升四层（升四层须显式 layers=4 且先征得用户同意）；**不要用编辑器自带自动布线**；无网络/机械焊盘也避让、过孔按实际铜半径避让所有焊盘（含同网）及异网走线；布不通时由 AI 改策略（net_order/net_widths/layers/间距）重跑、或对难网用 pcb_add_tracks/pcb_add_vias 给引导几何，执行器不自动挪器件；电感/磁珠下方自动建禁布区，铺铜最后做；收尾自动统一文字方向、给连接器所有网络焊盘（含 GND/VCC 等电源地脚）加网络名丝印、把位号字整理到所属器件旁并自动缩字号）→ 需要补线/补孔用 `pcb_add_tracks`/`pcb_add_vias`（过孔最后做，不要打在焊盘上；旧板压焊盘过孔用 `pcb_remove_vias(on_pad=true)` 清，需让位用 `pcb_resize_pads` 适当缩焊盘）→ **布局后** `pcb_review(stage=after)` + `pcb_check_drc` 到 0。audit 只查硬规则（丝印、过孔压盘、电感禁布区、器件重叠、焊盘短路、连通）；不适用或已取舍的项在汇报里说明。丝印压焊盘/位号出框/位号离器件太远用 `pcb_place_designators` 自动摆或 `pcb_move_text` 手挪（`pcb_move` 会把位号字平移跟随并重新整理）；连接器缺网络名丝印用 `pcb_label_pins` 给所有网络焊盘（含 GND/VCC 等电源地脚）补，让使用者知道排针各脚功能；旧版误删的电源地丝印重新跑 `pcb_label_pins` 即可；看不清问题在板上哪个位置时 `pcb_visualize` 出带标注的板图（图会自动附到下一轮）。走线只能落铜层（top/bottom/inner1..）；板框必须用 Polyline（`pcb_set_outline` 已封装），线对象画不了板框层和丝印层。板子没有 PCB / 要删了重建用 `pcb_recreate`，不要手试参数。
9. 导出：优先 `pcb_export({dir, formats})` 一次导出，`dir` 传 `E:/Cortexia/workspace/项目/<项目名>/`（绝对路径、用 / 分隔）。现在走 `pcb_ManufactureData` 直出：gerber/bom/pickplace/pdf/netlist/step/3d_shell/dxf/ipc_d356a/ipc_2581c/odbpp/ibom/testpoint/flying_probe/altium/pads/idx/disa_footprint/pcb_info；`overwrite` 默认 true，`export_timeout_ms` 默认 90000（总预算，单格式超时会记入 `failed` 并继续，不会卡死；DXF 在部分板上会超时，必要时换格式或改用 `sch_export`/其它导出）。原理图导出用 `sch_export({dir, formats})`，支持 bom/netlist/sim_netlist/png/svg/pdf/altium/disa/variants。文件一律写项目目录，不要写 `workspace/exports/`。收尾汇报工程路径、导出文件、DRC 结果、未解决项；审计还有未通过项时不要收尾，先继续修；找到的通用解决办法写进「可固化方法」一节（问题 → 方法 → 建议固化位置）；`eda_close` 只关自己开的会话。
10. 收尾：汇报工程路径、导出文件、DRC 结果、未解决项和「可固化方法」（问题 → 办法 → 建议固化到哪个工具）。审计未清零时先继续修，不带着未解决审计项交付；确实受硬约束做不到的，列出已尝试办法。`eda_close` 只关自己开的会话。

## 电路计算与 ERC 预检（jlc/）

- `skills/hardware-design/jlc/` 是第三方 MIT 脚本（schem.py / rules.py，纯标准库），在项目根用 `python` 直接跑；只用来算数值和查网表，不当作 PCB 审计规则。电路数值：`python skills/hardware-design/jlc/scripts/schem.py calc led --vcc 3.3 --vf 1.9 --i-ma 5`（子命令 led/crystal/i2c/divider/ldo/rs485-bias/relay/buck/tvs/usb-cc）；PCB 工艺数值：`python skills/hardware-design/jlc/scripts/rules.py width --current 3 --copper 1oz`（子命令 width/clearance/via/layers/spacing/impedance）。上拉/限流/负载电容/TVS 档位/线宽先算再定值，不凭记忆报。
- 网表 ERC：按 `jlc/examples/spec.example.json` 写 spec.json → `schem.py netlist spec.json -o netlist.json --report` → `schem.py erc netlist.json`；FAIL 必须清零，WARN/INFO 逐条确认（INFO 不等于通过）。`schem.py blocks` 看 15 个功能块，`schem.py chips` 看芯片实例（只有 ams1117_33 引脚+料号完整）。网表只是设计自检，落笔仍走 `sch_*` 工具；`schem.py playbook` 生成的是另一套 CLI 的脚本，不用。

## 原理图分区排版（sch_layout）

- `sch_read` 看器件/引脚/标签 → `sch_layout` 分区、排布、连线、画框 → `sch_audit` 验收；器件已摆好只想重连用 `sch_route_nets`。
- 分区名固定：电源 / 主控 / 时钟 / 复位 / 调试接口 / USB接口 / 接口 / LED指示 / 其他。显式 `groups` 每项 `{name, members:[位号]}`，没列出的自动归类；分区按从左到右信号流排布，区内器件成行排开不重叠。**连线规范：同分区导线优先、跨分区用网络标签**——同分区能布通的信号网络用正交导线（全局路由网格共享避障，避让器件/位号值/标签/已有导线）；跨分区信号网络一律两端贴命名网络标签，不拉跨区导线；单脚网络用标注/悬空处理；电源/地网络用 `addNetFlag` 符号，符号按引脚方向旋转朝外（不强制地朝下；Power rotation=(pin_rot-90)%360，Ground rotation=(pin_rot+90)%360，如引脚朝下时 Power=90、Ground=270，四方向均可），并从引脚拉一小段导线再接符号（避免压引脚 OVERLAPPIN）；没有网络的悬空脚用 `setNoConnect` 打叉，已连接的脚会清掉旧 NC；网络必须有名字。
- **网络标签是「引线 + 文字」**：EDA 的 `updateNetLabel` 只挪文字、不动引线，会把网断掉。正确做法是删标签+删旧引线/旧导线/旧符号，再重建引线 + `addNetLabel`。标签文字在引线末端**总是向右**延伸，`rotation` 不改左右；左侧引脚要把锚点再左移一个文字宽度。`sch_layout` / `sch_route_nets` 已封装，不要手写。
- 图幅：A4=1170×825、A3=1655×1170、A2=2338×1652、A1=3304×2338（10mil），装不下时 `sch_layout` 自动升图幅；`sch_audit` 返回 component_overlap / label_overlap / label_on_component / text_overlap / text_on_component / text_on_wire / text_on_symbol / unconnected_pins / wire_overlap / power_ground_direction / label_only_signal / power_ground_flags_missing，验收要求全 0，并看 `stats` 里导线/标签/符号数量。`wire_overlap` / 连通判断按 EDA 回读的真实线段对解析（`line` 是成对线段，不是连续折线）；标签/位号/值文字都算障碍，不能压导线、引脚或器件符号。
- **不要把画布拖到超大坐标再批量操作**：器件一旦飞到几万单位外，`waitForAllDocsConsistent` 会卡到超时。批量移动优先用 Source API（`sch_SourcePrimitiveComponent.update` + `waitForPersistReady`），几秒完成；画布 API 只做少量收尾。
- 画布 `sch_PrimitiveText.create` 可能写出缺 `strikeout` 的 TEXT 记录，工程会因此打不开。分区标题优先用 Source 文本，或写完后 `format validate` 检查并补字段。重排后务必跑一次 `eda_validate`。编辑器被脚本搞坏（菜单损坏/扩展卸不掉）时，客户端按三次 F12 在控制台执行 `window.location.href='https://client/editor?safetyMode=true'` 可临时禁用扩展/脚本。

## PCB 绘制流程

- 硬规则（`pcb_audit` / `pcb_review` 客观检查）：丝印不出板框、不压焊盘、丝印之间不重叠（文字/位号之间，含位号压自身器件外框如 J2 位号压 J2 边框；以及不同器件的外框轮廓之间）；位号要贴在所属器件旁（≤60mil，`designator_near_component`）；连接器**所有网络焊盘**（含 GND/VCC/VBAT 等电源地脚，只要焊盘有网络）旁都要有网络名丝印（`connector_pin_labels`，`pcb_route`/`pcb_label_pins` 自动加），让使用者知道排针各脚功能；过孔不压焊盘（按过孔铜皮半径与焊盘矩形真实重叠判，含同网焊盘，`pcb_route` 的过孔落点已避开全部焊盘外扩区）、过孔不打在丝印上；文字方向统一（属性/丝印文字只用 0°/90° 两个标准方向，180°→0°、270°→90°，`pcb_normalize_text` 或 `pcb_route` 收尾自动处理）；布线时电感/磁珠（L/FB）下方留禁止区域，不铺铜不过线；铺铜外沿严格贴板框线（不再内缩）；同网过孔必须落在该网铺铜铜区内（GND 过孔要接到背面/内层地铜）；器件外框不重叠、异网焊盘不短路、所有网（含电源/地和底层/内层铜皮）连通。
- 判断偏好（可取舍，由 AI 自己权衡并在回复里说明依据）：按原理图功能分区摆放（`sch_read`/`sch_layout` 分区框），同区器件相对接近，不同区按功能嵌合；器件可按需要旋转；走线连贯、减少拐弯；过孔一般最后做；铺铜最后做（`pcb_route` 内置在走线后铺铜）；连接器贴板边外沿且插口朝板外。布局/布线的具体取舍都由 AI 依据原理图分区、每个焊盘的网络、走线长度和 DRC 决定，不套固定阈值，也不交给硬编码优化器替 AI 做决定。

1. 构思大体布局：`sch_read` 看器件网络和功能分区 → `pcb_set_outline` 定板框（用 Polyline，线对象画不了板框层和丝印层；需求阶段没确认过就顺带问用户是否需要挖槽/安装孔以便固定，需要则 `pcb_add_cutout` 开槽、`pcb_add_holes` 打安装孔）→ `pcb_review(stage=before)` 看板框/器件度量。
2. 布局（AI 决策，执行器只落位）：先用 `pcb_layout` 读每颗器件的位号、坐标、外框和每个焊盘的坐标与网络（这是 AI 做布局的依据），结合 `sch_read` 的原理图功能分区，由 AI 逐颗判断目标位置与朝向——去耦/滤波电容贴对应电源脚并就近接地、晶振及负载电容紧靠 MCU 振荡脚、复位/BOOT 电路聚在 MCU 旁、连接器贴板边且插口朝外、主控按信号流摆——并在回复里说清摆放依据。然后用 `pcb_move` 分批把器件落到 AI 定的坐标（`pcb_move` 会带着位号字平移并整理）。`pcb_review(stage=during)` 回读重叠/短路/出框/位号，没达标就由 AI 继续调坐标，循环到无器件重叠、无焊盘短路、丝印不压盘。**布局主决策是 AI 的**：`pcb_ca_place` 只是可选的确定性冷启动建议（想要初始排布时 `apply=false` 拿候选，最终由 AI 判断），`pcb_place` 只是通用兜底消解残余重叠（用 `fixed` 指定 AI 要锁的器件），都不作为默认设计大脑。
3. 布线（AI 定策略、执行器画几何）：重布前 `pcb_clear_routing` 清旧走线。布线前由 AI 定策略并写清理由，再交给 `pcb_route` 执行——`layers` 两层/四层与是否做电源平面、`power_net` 指定内层电源平面网、`net_widths` 按网络电流/性质给每网线宽（电源/大电流加宽，信号默认细，不靠内置固定线宽）、`net_order` 安排布线顺序（时钟/USB 差分/晶振/复位等敏感难布网优先）、`clearance`/`sensitive_clearance`/`allow_vias` 定间距与是否允许换层（纯单层就 `allow_vias=false`）。执行器（自研栅格 A*，默认只走两层、地网表层铺铜+缝合过孔、45 度切角校验不切焊盘、无网焊盘也作障碍、过孔宽线按铜半径留异网间距）照策略落线并回 DRC。**布不通时别指望工具自动挪器件**（`auto_adjust_layout` 默认关）：AI 改策略再跑——换 `net_order`、加减 `net_widths`、改层数或间距，或对最难的几根网用 `pcb_add_tracks`/`pcb_add_vias` 直接给出引导几何（"AI 定引导点、执行器画"），再增量 `pcb_route(nets=...)` 补其余。**自研布线器优先**；确需内置自动布线时只允许 `pcb_autoroute(existing="keep")` 增量补布（见「布线卡住与 DRC 死结处置」一节），禁止用 remove 模式清空重布。走线连贯少拐弯，只落铜层（top/bottom/inner1..）。
4. 铺铜：底层整面 GND 铺铜（顶层可同铺），外沿严格贴板框线，电感/磁珠下方留禁布区。层数由 AI 定：`pcb_route(layers=2/4)` 显式控制，不传时只走两层、不再自动升四层；确需四层须显式 layers=4 且先征得用户同意，四层可指定 `power_net` 做内层电源平面、GND 做内层地平面。要手工组合时用 `pcb_add_tracks`/`pcb_add_vias`/`pcb_pour`/`pcb_set_copper_layers`。
5. 补打过孔：补接地过孔和 SMD 电源/地焊盘短引线过孔，把顶层地连到底层铜；密脚器件（LQFP/QFN/BGA）电源/地扇出用 `pcb_via_in_pad`（见「密脚 IC 扇出」一节），别用它去打已经靠铺铜直连的 GND 脚；孔避焊盘（含同网焊盘外扩区）、避丝印，落在同网铜区内；旧板过孔压焊盘用 `pcb_remove_vias(on_pad=true)` 清理后重布；实在要让位可 `pcb_resize_pads` 适当缩小连接器焊盘（通孔自动守住环宽）。
6. 顶层丝印：排位号、功能标注、极性标记（位置在布局阶段预留）；`pcb_normalize_text` 统一 0°/90°；丝印压焊盘/位号出框/位号离器件太远用 `pcb_place_designators` 自动摆（空间不够时自动缩小字号）或 `pcb_move_text` 手挪（`pcb_add_texts` 新建丝印文字）；连接器缺网络名丝印用 `pcb_label_pins` 给所有网络焊盘（含电源/地脚）补；看不清问题在板上哪个位置时 `pcb_visualize` 出带标注的板图（图会自动附到下一轮）。
7. DRC：`pcb_review(stage=after)` + `pcb_audit` + `pcb_check_drc` 到 0；audit 只查硬规则（丝印不出板框/不压焊盘/丝印不重叠含位号压自身器件外框与器件外框轮廓、位号离所属器件超 60mil 的 `designator_near_component`、连接器任一网络焊盘缺网络名丝印的 `connector_pin_labels`（含 GND/VCC 等电源地脚）、文字方向统一、过孔不压焊盘（铜皮半径判定）不打丝印、电感/磁珠禁布区、铺铜贴板框、同网过孔落铜区、器件外框不重叠、异网焊盘不短路、所有网含电源/地和底层/内层铜皮连通），不适用或已取舍项在汇报里说明；失败先看摆放，不要用 `eda_invoke` 手改图元死磕。

## 接手已有 PCB / 增量修改（改板、返工）

- 先 `pcb_baseline(action="save")` 存接手基线（其它 PCB 写操作前也会自动留底）→ `pcb_layout`/`pcb_audit`/`pcb_review` 看现状 → 只改涉及部分：挪件 `pcb_move`、丝印 `pcb_move_text`；重布只走受影响网络：`pcb_diff` 拿 `affected_nets`，再 `pcb_route(nets=affected, ripup_nets=affected)`（其它网络既有走线/过孔当障碍避让、同网既有铜皮可接续，不自动升层、不动铺铜/缝合过孔/文字/位号，只补新布局涉及的电源地短线）；只拆指定网络旧走线用 `pcb_clear_routing(nets=[...])`，不要为局部改动 `clear_existing=true` 整板重布；`pcb_add_components`/`pcb_sync_schematic`/`pcb_add_tracks`/`pcb_add_vias` 等扩展类写操作不会自动留底，改前先 `pcb_baseline`。
- 改动前后审计：`pcb_diff` 对比基线/上一步（`against="last"` 或快照 id），看器件移动、各网络走线/过孔增删、铺铜/丝印变化与 `affected_nets`；不满意用 `pcb_rollback(to="last"|"baseline"|快照id)` 回滚（先 `dry_run=true` 预览）：自动恢复器件位置旋转、全部走线与过孔、丝印文字/属性字位置旋转；铺铜/禁布区/挖槽/安装孔/铜层/增删器件不自动还原，按 `remaining_changes`/`warnings` 人工收尾。

## 布线卡住与 DRC 死结处置（实测打法）

布线/DRC 卡住时按下面的顺序自己判断，不要反复同参重跑：

1. **DRC 批量跑**：改完一批再跑一次 `pcb_check_drc`，别每改一步就跑。
2. **先看失败分型**：`pcb_route` 返回 `failure_summary.by_kind` / `failures[].diagnosis.kind` / `next_actions`，按型处理：
   - `budget`：单网搜爆预算 → 缩范围只布该网或提高 `net_budget` 重试一次；加了仍不通说明被堵，按下面两型处理，别再堆预算。
   - `local_blocked`（unroutable 且扩展 <300）：焊盘出口被相邻铜/走线封死 → 挪器件 / 换扇出 / 焊盘处换层 / 缩线宽；加预算无效。
   - `congestion`（扩展 ≥10 万）：整板拥堵 → 挪器件（`pcb_ca_place` 候选或 `pcb_move` 手工）、换 `net_order`、放宽间距、给难网引导几何（`pcb_add_tracks`/`pcb_add_vias`）。
   - `unroutable`：中等搜索无路 → 改布局。
   同一网同参数重跑结果不会变；连续 2~3 次同结果就换布局/换扇出。**0 欧电阻飞线是下下策**，能挪器件或换扇出就别用。
3. **剩十几个 disconnected 时**先分是不是「内层孤岛」：`Track (3V3): eN is disconnected` + 同网 `SMD Pad disconnected` 往往是自动布线留下的漂浮短 stub，或电源平面铺铜没铺到焊盘。修法：找最近已连通的同网铜（via/track/pour 填充）拉一段同层短走线桥接；或在焊盘旁开阔处打 via 接平面。**via-in-pad 会压到异网内层走线**（报 Track-to-Via / Hole-to-Track 0mil），先腾挪那条异网线再打；过孔外径 ≥19.7mil、孔径 ≥11.8mil。
4. **内置自动布线 `pcb_autoroute` 只准增量补布**：`existing="keep"` 能把几根难网补通（实测把 DRC 25→12）。`existing="remove"`（清空重布）不可用——引擎必留 TearDrop-to-Track 间距错，泪滴图元删不掉，结果一片清不掉的错。用前确认没有残留后台 job（未结束的 job 完成后会异步改板，冲掉当前好状态）；用后等它结束或取消。
5. **何时认定是布局密度问题**：整板连通失败成片、关键芯片在密脚区、内层被走线占位、布线器报「no solution」→ 不是再跑一次能解决的，回到布局：挪去耦电容、换扇出、重排器件。层数（2→4）变更必须先征得用户同意；`layers=4` 若内层已被占用会弹盲埋孔模态框并被 `upgrade_blocked` 拦回两层，别硬升。
6. **大动作前自己留底**：`pcb_baseline(action="save")`（并发写已加锁不会丢快照）；回滚到某条历史会丢掉它之后的分支（设计如此）。不确定的尝试可先导出 lines/vias/comps 几何到文件，失败整板恢复。
7. **硬规则**：`pcb_audit` 的 `routing_complete` / `pad_short` / `component_overlap` 是硬项；丝印类先修再布线。别手删 Teardrop/Region 图元。
8. **铺铜别删重来**：板上已有铺铜（`pcb_pour action=list` 能看到）就保留，动过走线/过孔后只 `pcb_pour action=rebuild`（或 `connect_check`）；不要 `action=delete` 清掉再 create——Cortexia 实测把 4 块铺铜删掉后 create 连续失败，板子直接断连。GND/3V3 这类平面网靠铺铜连通，**不要**把它们当信号网塞进 `pcb_route nets=[...]` 硬布。真需要新建用 `pcb_pour action=create items=[{layer:"inner_1"|"top",net:"GND",fit:"board",preserveSilos:false}]`（fit=board 的 Y 方向已修；不传 preserveSilos:false 会留孤岛，DRC 报一堆 free copper region）。
9. **别盲手画长线**：`pcb_add_tracks` 穿过已有布线会一次造出上百条 0mil 间距 DRC（实测 190 条）。难网优先 `pcb_route(nets=[该网], ripup_nets=[该网])` 或局部 ripup 后重试；手画只给短引导几何（焊盘出口 stub 那几段）。
10. **工具结果落盘路径**：大输出落在 `workspace/.spill/<session>/`，`read_file`/`list_dir`/`grep_search` 用 `workspace/.spill/...` 开头；直接传 `.spill/...` 会被 PATH_ESCAPE 拒掉。

## 密脚 IC 扇出（电源/地落 via-in-pad）

LQFP/QFN/BGA 这类密脚器件，GND/电源脚要接到内层平面，焊盘出口又被相邻脚封死、走线出不去时，用 via-in-pad（过孔直接打在焊盘里接平面），不要去硬拉走线。

- **别用编辑器自带扇出**：`pcb_fanout`（底层 `eda.pcb_Document.fanout`，`fanoutType=ViaInPad`）在 v4.1.128 对 LQFP48 实测返回 `accepted=true` 但一个孔都不落（过孔数不变、DRC 不变），不可靠。
- **用 `pcb_via_in_pad`**：`pcb_via_in_pad(session_id, designators=["U1"], nets=["GND","3V3"])`。先 `dry_run=true` 看 `placed`（位号/焊盘号/坐标/直径/偏移）和 `skipped`（含原因），认可再去掉 dry_run 落孔，落孔后默认 `rebuild` 重建铺铜。`nets` 不传时取板上平面网（GND+电源平面网）。
- **几何规则（工具已内置，照它结果走）**：优先 24mil 外径，跟异网焊盘/过孔/走线冲突就沿焊盘长边错位，还不行逐级缩径到 `min_diameter`(16)；相邻异网脚（如 GND 紧挨 3V3）会自动朝相反方向让开避免短路；过孔贯穿所有铜层，逐层避让异网走线。经验值：pitch 19.7mil 的 LQFP 焊盘（宽约 10.6mil）能放外径 20/孔径 12，24 会挤到邻盘。
- **skipped 怎么读**：「焊盘上已有同网过孔」是正常（已连通，跳过）；「焊盘太小或相邻异网铜过近」说明缩到最小仍无位 → 挪件、换更细孔或该脚改走表层。
- **GND 脚多数靠表层 GND 铺铜直接连上**，不需要单独打孔；真正要 via-in-pad 的是电源网（如 3V3 接内层电源平面）和表层铺铜盖不到的 GND 脚。工具会检测焊盘上已有同网过孔并跳过，别重复打。
- via-in-pad 压到异网内层走线会报 `Track-to-Via` / `Hole-to-Track` 0mil，先把那条异网线腾开。落完 `pcb_check_drc` + `pcb_audit` 复核。

## 平面网靠铺铜连通（GND / 电源）

GND/3V3/VDD 这类整片网络不要当信号网塞进 `pcb_route nets=[...]` 硬布——靠铺铜连，不靠走线。

- **链路**：内层铺平面 → 焊盘 via-in-pad 接到平面 → 重建 → 复核。内层铺：`pcb_pour action=create items=[{layer:"inner_1"|"inner_2", net:"GND"|"3V3", fit:"board", preserveSilos:false}]`（`fit:"board"` 按板框整板铺最省心，Y 方向坑已修；必须传 `preserveSilos:false`，否则留孤岛 DRC 报一堆 free copper region）。再接 `pcb_via_in_pad` 把电源/地脚落到平面。
- **已有铺铜别删重来**：`pcb_pour action=list` 看得到就保留，动过走线/过孔后只 `action=rebuild` 或 `action=connect_check`，绝不 `action=delete` 清掉再 create。
- **验证连通**：`pcb_pour action=status` / `action=verify` 看每块铺铜 `fill_count` / `inside_board`（区分「有边框没铜」和「有铜没连通」）；`action=connect_check` 先跑 DRC→重建→再跑 DRC，返回 `unconnected_delta` 和 `by_net`，用来看铺铜到底有没有把断连修好。
- **连接方式（直连/热焊/不连）是设计规则**：在 `pcb_drc_config action=pour_connect_get` 读、`action=set_pour_connect`（`mode=direct|thermal|none`）改 Plane 段 `connectMode`，改完 `pcb_pour action=rebuild` + `pcb_check_drc`。不要叫用户去 EDA 界面点铺铜属性面板，都在 `pcb_drc_config` 覆盖内。

## 接口事实（v4.1.128 半离线实测）

- 类都挂 `eda.` 下，实例名 = 类名前缀小写 + 其余原样（`SCH_PrimitiveComponent`→`eda.sch_PrimitiveComponent`、`DMT_Board`→`eda.dmt_Board`）；裸写类名报 `is not defined`；`I` 开头的 `ISCH_*/IPCB_*` 是图元对象（`getState_*`），由操作类返回、不挂 `eda`。操作类失败**抛 `SYS_ApiError`**（看 `error.code`）；`*_Source*` 源数据接口**不抛异常**、返回 `{ok,error}`，写完异步落盘、立刻读可能是旧数据，部分接口返回 `NOT_IMPLEMENTED`。
- **找器件**：优先 `eda_search`（走 `lib_Device.search(型号)`，官方支持，半离线系统库完整可用，返回 name/uuid/libraryUuid/lcsc），拿到 uuid+libraryUuid 即可放置；已有 C 编号用 `lib_Device.getByLcscIds('C25804')`。`batchSearchDevices` 等批量接口可能报错，别用。
- `getByLcscIds` 返回 `{name, libraryUuid, symbol:{uuid}, footprint, otherProperty}`；`add` 要的是**器件 name + libraryUuid**，不是符号 uuid。引脚名和相对坐标用 `lib_Symbol.getGeometry(symbolUuid, libraryUuid)`；`sch_SourcePin.getGeometry` 只给绝对坐标、没有引脚名。
- Source 类**没有批量读**，但画布类有：`sch_PrimitiveComponent.getAllPrimitiveId()` + `get(ids[])`（带 `getAllPins`）。读之前先 `openDocument(pageUuid)` + `waitForDocumentReady(tabId)` + `sch_Document.waitForAllDocsConsistent()`。
- 网络标签 `addNetLabel({...ctx, net, x, y, rotation})` 贴在引脚端点上就能建网，**不需要导线**。但它会自动生成 30 单位引线，文字在引线末端向右延伸，`rotation` 只影响上下，左引脚标签容易压回器件；要整齐用 `sch_layout`。
- 相邻标签的文字框重叠会被并成同一网络并报 `PARAM_INVALID 网络名冲突`；同名网络的两处标签至少隔 60 单位，或用 `sch_SourcePrimitiveWire.add({line:[[x,y],[x2,y2]], net})` 拉一段短线。
- 导线端点必须和引脚坐标完全一致，只能横平竖直，不吸附；`line` 每个顶点都保留，一次调用建一个独立导线组；连通只在同一 WIRE 组内成立，十字交叉中段不算连通，斜线直接拒。`sch_SourcePrimitiveWire.add` 不会自动拆分已有线段：T 型分支要把横线先拆成两段/所有分支点都作为线段端点逐段 add，同网络才并入同一组（`sch_label`/`sch_route_nets` 已做平面化切分）。
- 电源/地符号 `addNetFlag({...ctx, type, net, x, y, rotation, mirror})`：`type` 必须是枚举值 `Power` / `Ground` / `AnalogGround` / `ProtectGround`（写 `POWER` 报 PARAM_INVALID）；`(x,y)` 是符号引脚连接点；rotation 语义：Power 0 朝上(+y)、90 朝左(-x)、180 朝下(-y)、270 朝右(+x)，Ground 0 朝下(-y)、90 朝右(+x)、180 朝上(+y)、270 朝左(-x)；按引脚方向旋转使符号朝外，不强制固定方向；别把符号直接放在器件引脚同一点（DRC 报 OVERLAPPIN），从引脚拉一小段导线再放符号（短导线不传 net 可避免多出自动网络标签）。非连接用 `setNoConnect({...ctx, primitiveId, pinId, noConnect:true/false})`，`primitiveId` 是器件图元 id，`pinId` 取自 `getGeometry` 的 `pinId`（或画布 pin 的 `primitiveId`）；画布 pin 回读 `noConnected`，打叉后 DRC 不再报 CHECKFLOATPIN。
- 工程信息用 `dmt_Project.getCurrentProjectInfo()`（`getCurrentProject` 不存在）；`createProject` 后显式补 Board/Schematic 页再 `waitForReady`。
- `sch_SourcePrimitiveComponent.get` 必须传 projectId+schematicName+pageName+designator、返回 `{ok,value}`；`update` 必须传 primitiveId；`replace` 必须 primitiveId+工程三件套+libraryUuid+name。放器件用 `.add` 不用 `sch_PrimitiveComponent.create`；properties 里 Symbol/Footprint/Unique ID 等保留键不要传。半离线 `get` 常回旧快照，用 `sch_audit`/网表判定。

## 关键陷阱

- 一个工程可能同时有两个 alive 会话（一个 `path:null` 的空壳）。只对 path 指向工程目录的那个动手；`eda_sessions` 只列 alive，别把空壳当环境异常。插件选会话已跳过 path:null 的空壳，一个可见工程会话都没有时会按已知工程路径自动 `eda_open` headless=false 开一个，不用你去手动开窗。
- 别每轮重新确认环境。工具定义用一次 `tool_search` 的 `select:` 批量取（列出要用的 eda_/sch_/pcb_ 名），不要一个工具搜一次；API 签名本文和模板已给，别反复 `eda_doc_api`（一次设计 3~5 次以内，签名不确定才查）。建工程、放置、打标、DRC 各一个 invoke，脚本内部循环；`eda_invoke` 只用于本文没封装的一次性操作，别拿它逐个试 API。
- 旧会话放的器件可能缺 device/footprint 绑定，DRC 报 `MISSDEVICE` / `MISSFOOTPRINT`；用 `sch_SourcePrimitiveComponent.replace` 传 `primitiveId + 工程三件套 + libraryUuid + name` 重绑，位号和 Unique ID 保留。
- `createBoard(schUuid, pcbUuid)` 返回的名字可能与工程树不一致；用 `schematic.uuid === schUuid` 去 `info.data` 找 board。写 Source 后 `waitForPersistReady({projectId, timeoutMs:60000})` 再 `save()`；DRC/网表前 `waitForAllDocsConsistent()`。删掉板子里的 PCB 重新画（或板子没有 PCB 要补一块）用 `pcb_recreate`，不要手试参数：EDA 没有「给已有 Board 直接挂新 PCB」的 API（`createPcb({boardName})` 无效）；实测序列是删旧 PCB → `createPcb()` 建游离 PCB → `createBoard(原理图实体 UUID, PCB UUID)`（返回名带后缀）→ `modifyBoardName` 改回原板名，每步后 `waitForReady()` 回读；重建后是空板，接着 `pcb_sync_schematic` 导入器件再布局布线。
- PCB 坐标单位是 **mil**。板框必须用 `pcb_MathPolygon.createPolygon` + `pcb_PrimitivePolyline.create('', 11, polygon, 10, false)`（层 11 = BOARD_OUTLINE）；`pcb_PrimitiveLine` 不支持板框层。
- PCB 规范：只查「PCB 绘制流程」的硬项，`pcb_audit` 逐条返回 ok/测量值，失败项直接说原因：`silkscreen_outside_board` / `silkscreen_on_pad` / `silkscreen_overlap`（丝印）、`text_orientation_uniform`（文字方向 0°/90°）、`via_on_pad`（过孔压焊盘，按铜皮半径判定）、`via_on_silkscreen`（过孔压丝印）、`inductor_keepout`（电感/磁珠下方走线/过孔/缺禁布区）、`pour_board_outline`（铺铜没贴板框线）、`via_in_pour`（同网过孔落在铺铜外）、`designator_near_component`（位号离所属器件超 60mil）、`connector_pin_labels`（连接器所有网络焊盘含电源/地缺网络名丝印）、`routing_complete`（还没布通的网，含电源/地和底层/内层铜皮）、`pad_short`（异网焊盘重叠，真短路）、`component_overlap`（器件外框重叠）。后两条和丝印类是摆放问题，直接 `pcb_place` 自动消解或 `pcb_move` 调；要手工微调才用 `pcb_layout` 拿坐标配 `pcb_move`。`pcb_ca_place` 用网络连线代价 + 整板填充/居中势能做基础目标，可传 `groups`（从原理图功能分区整理）与 `relations`（分区间 near/left_of/right_of/above/below 软关系），只提供偏好，不设固定距离；连接器始终受「贴板边+插口朝外」硬约束，不套核心居中/去耦锚点模板。默认 `apply=false` 只看方案和 score（含 `board_balance`），认可后再 `apply=true`；只有用户明确要求锁定器件才传 `fixed`（锁定件不参与可行性判定，自身越界/重叠只在 `fixed_violations` 提示；apply 被拦时看 `apply_blocked.violations` 里的位号+原因）。不要用走线去迁就，也别自己读 pad 属性（`c.pads` 是空属性，坐标全是 0）。手写 JS 时签名是 `await eda.pcb_PrimitiveComponent.modify(primitiveId, {x, y, rotation})`，改完必须 `get(primitiveId)` 回读才看得到新值；`doc api` 查文档用大写类名 `PCB_PrimitiveComponent`，运行时的类名是小写。PCB 新建丝印文字用 `pcb_add_texts`（底层 `pcb_PrimitiveString.create(layer, x, y, text, 'default', fontSize, lineWidth, alignMode, rotation, false, 0, false, false)`，层 3 顶层丝印/4 底层丝印，可给 cx/cy 按 bbox 居中）、挖槽用 `pcb_add_cutout`（板框层 11 闭合 Polyline）、安装孔用 `pcb_add_holes`（多层 12 非网络圆孔焊盘）。位号字/丝印文字手调仍用 `pcb_move_text`（底层 `pcb_PrimitiveAttribute.modify(id, {x, y, rotation})` / `pcb_PrimitiveString.modify`）：锚点 (x,y) 是文字框一角，字号 45 时 rot 0 框=[x,x+45]×[y,y+45]，rot 90 框=[x-45,x]×[y,y+45]，不知道锚点就传 cx/cy 让工具按外框中心换算；`pcb_layout` 的 `texts` 和 `pcb_audit` 失败项 `items` 里都有图元 id、锚点、rotation、bbox。
- `pcb_route` 直接在会话里下线段和过孔，没有作业模型；铺铜严格贴板框中心线，过孔选位避让丝印与所有焊盘（含同网，按铜皮半径），结束时自动统一文字方向；整体重布先 `clear_existing=true`，否则旧走线会被当成障碍。改已有板子/局部重布用增量：`pcb_route(nets=[...], ripup_nets=[...])` 只拆/只布指定网络，已有异网走线过孔当障碍、同网已连通铜皮不重铺；`pcb_baseline`/`pcb_diff`/`pcb_rollback` 做基线/差异审计/回滚。只清走线/过孔（保留器件、板框、铺铜）用 `pcb_clear_routing`（可传 `nets` 只清指定网络），不要翻 `eda_doc_api` 手拼 `clearRouting`。默认两层：GND 焊盘打过孔接底层/表层 GND 铺铜，电源网在顶层拉 20~40mil 宽线直连；默认不再自动升四层，确需四层须显式 layers=4 且先征得用户同意（内层 GND 平面 + 主电源平面，电源/地 SMD 焊盘打短线+过孔接平面）。无网络/机械焊盘也参与障碍避让，过孔和宽线按实际铜半径留异网间距，45 度切角若会切进异网焊盘/禁布区自动退回直角折线。布不通时默认自动小幅平移牵涉失败网络的器件（连接器/电感/晶振不动，可用 `layout_fixed` 锁定、`auto_adjust_layout=false` 关闭、`layout_rounds` 控轮数）后重试；改坏会自动回退。板内挖槽/安装孔下方自动禁布。内置自动布线只允许 `pcb_autoroute(existing="keep")` 增量补布（见下节），remove 模式必留泪滴间距 DRC，不用。任务被取消时布线/插件调用会及时中止，前端显示「已中断当前操作」。空工程直接调 `pcb_ManufactureData.getBomFile` 会挂住，先导入器件再导出。官方面板工具少，以下封装好的扩展工具优先用：`pcb_resize_pads` 改焊盘铜皮（保留形状/孔径，通孔守环宽，支持 width/height/scale/delta，apply=false 预览）、`pcb_remove_texts` 删丝印文字（按 ids/texts 或 `connector_power_labels=true` 清连接器电源地误标，只删 PrimitiveString 不动位号）、`pcb_remove_vias` 删过孔（按 ids 或 `on_pad=true` 清压焊盘过孔）。
- `pcb_check_drc` 的 `items[].message` 已填好对象类型/编号/网络（`pos_mil` 是位置），按它修：`Board Outline : eN to SMD Pad (...): Cx_y distance is 0mil` 表示器件挂出板框，`pcb_move` 挪回板内或 `pcb_set_outline` 扩板框后重布；`SMD Pad (GND): U1_1 is disconnected` / `Via (GND): eN is disconnected` 是焊盘/过孔没接到同网铜（焊盘出板框铺铜盖不到、stub 过孔不在平面铜里或平面被切开），先把器件挪回板内，再用 `pcb_route(clear_existing=true)` 整体重布并 `pcb_check_drc` 复核；别手删 Teardrop/Region 图元，删泪滴只会把一条 DRC 换成另一条。器件出板框、丝印压焊盘（`pcb_audit` 的 `silkscreen_on_pad`，如 `attr:C1×F1.2` 是 C1 位号字压到 F1 焊盘，用 `pcb_move_text` 挪 C1 位号字）要在 `pcb_review(stage=during)` 阶段就修，别带着这类失败项去布线。`saveFileToFileSystem` 不覆盖已有文件，子目录先 `createDirectoryInFileSystem`；下单 API 只返回 URL，不要自动打开，先问用户。

## 扩展工具速查（v0.9.0+，均走 `eda` 插件）

- 原理图校验/导出/编辑：`sch_drc`（`sch_Drc.check` 详细条目）、`sch_verify_netlist`（原理图网表 vs PCB 网表，返回 missing/extra/pin_differences，空网表会报错不会假通过）、`sch_export`、`sch_update_texts`、`sch_update_wires`、`sch_add_buses`、`sch_add_graphics`、`sch_add_ports`、`sch_insert_cbb`、`sch_function_groups`、`sch_rect_edit`。矩形/圆/多边形走 Source 接口（`sch_PrimitiveRectangle` 无画布 modify/delete），删改前先重建；`sch_update_wires`/`sch_add_buses` 用 `items` 数组批量，写后自动保存。
- PCB 查询与编辑：`pcb_query`（`action=net/query/point/region/id/type`，按网络/坐标/区域/图元 ID 查）、`pcb_net_info`（net/all/info/primitives/length/highlight）、`pcb_modify_tracks`、`pcb_remove_components`、`pcb_modify_vias`、`pcb_update_pads`、`pcb_update_components`、`pcb_add_keepout`、`pcb_pour`、`pcb_fanout`、`pcb_add_shapes`、`pcb_add_fill`、`pcb_add_image`、`pcb_add_dimensions`。写操作走命令组，失败自动回滚；删器件等破坏性动作要 `confirm=true`。只读 action（list/get/stackup 等）不会激活 PCB 文档，可在原理图会话直接查。
- PCB 规则/层/渲染：`pcb_drc_config`（get/list_configs/save/overwrite 等，直接读写当前 DRC 规则配置）、`pcb_netclass`、`pcb_diff_pair`、`pcb_equal_length`、`pcb_pad_pair_group`（list/create/delete/rename/add_*/remove_*）、`pcb_layers`（list/stackup/show/hide/lock/unlock/select/color/transparency/add_custom/remove/modify/set_type）、`pcb_render_3d`（camera_get/camera_set/image）、`pcb_dfm`（availability/rules/check；非私有化构建会返回不可用，属正常）。
- 库/工程/文档：`eda_lib_search`（device/symbol/footprint/cbb/model3d/panel，支持 `list_libraries`、`lcsc_ids`、`properties`、`batch`）、`eda_lib_get`（详情/几何/渲染图）、`eda_lib_manage`（create/modify/copy/delete）、`eda_lib_wizard`、`eda_lib_import`（altium/disa 转 EDA 库）、`eda_project_manage`（list/current/info/tree/open/create/copy/delete/rename/describe/move/folders/create_folder/rename_folder/delete_folder）、`eda_boards`（list/info/current/create/copy/rename/delete/rename_board/delete_board）、`eda_panel`（list/info/create/copy/rename/delete/save）、`eda_schematic_pages`（list/create_page/rename_page/copy_page/delete_page/reorder_pages/delete_schematic/rename_schematic/title_block）、`eda_document_control`（save/activate/open/close/ready_state/wait_ready/current/info）、`eda_design_compare`（netlist/schematic/pcb 对比）。
- 视图/交互：`eda_render_view`（当前可见画布截图到 `path`，可传 `region`/`tab_id`/`wait_ms`）、`eda_markers`（在画布标出问题点，`action=add/markers/remove/clear`）、`eda_select`、`eda_zoom`（board/all/selected/point/region）、`eda_dialog`（操作编辑器确认/警告弹窗：`action=list` 看当前弹窗和按钮，`confirm` 点「应用修改/确定/确认」等，`cancel` 点取消，`click` 按 `button` 文字点任意按钮；可用 `title`/`match`/`dialog_id`/`index` 限定，默认置顶弹窗，先 list 再动手）。这些工具在 headless 会话会跳到同工程可见会话；一个可见工程会话都没有时插件会按已知工程路径自动 `eda_open(headless=false)` 开一个。`eda_render_view` 已实测可出 PNG。

## 原理图模板

```js
const info = await eda.dmt_Project.getCurrentProjectInfo(); const board = info.data.find(b => b.schematic && b.schematic.page && b.schematic.page.length);
const ctx = { projectId: info.uuid, schematicName: board.schematic.name, pageName: board.schematic.page[0].name };
let dev; for (const [des, lcsc, x, y] of parts) { dev = await eda.lib_Device.getByLcscIds(lcsc);
  const r = await eda.sch_SourcePrimitiveComponent.add({ ...ctx, libraryUuid: dev.libraryUuid, name: dev.name, x, y, designator: des, rotation: 0 }); if (!r.ok) log.push([des, r.error]); }
const g = await eda.lib_Symbol.getGeometry(dev.symbol.uuid, dev.libraryUuid); // 标签坐标 = 器件锚点 + 引脚相对坐标（rotation 0 时直接相加）
await eda.sch_SourcePrimitiveAttribute.addNetLabel({ ...ctx, net: 'VCC3V3', x: 300 + g.pins[0].x, y: 400 + g.pins[0].y, rotation: 180 });
await eda.sch_SourceDocument.waitForPersistReady({ projectId: ctx.projectId, timeoutMs: 60000 }); await eda.sch_Document.save();
```

## 卡住与常见失败

- 工具报错，或提示「同一调用已连续 N 次，结果不会变」时，不要原样重试：换参数、换工具，或改用本文已有调用。签名见「接口事实」，`eda_doc_api` 只查本文没覆盖的少数接口，别一个接口查一次。
- 读 canvas（`sch_read`/`sch_layout`/`sch_audit`）前用 `eda_open_document`（内部 `openDocument` + `waitForDocumentReady`）打开目标图页，uuid 用 `eda_documents` 拿；别用 `activateDocument`/`getDocumentReadyState`/`getCurrentDocumentInfo`（后者不是函数）。headless 会话读不了文档，插件会自动跳到同工程的可见会话；一个可见工程会话都没有时，插件会按已知工程路径自动 `eda_open` headless=false 开一个，所以别停手去叫用户手动打开。实在连工程路径都没有时，自己 `eda_open(headless=false, path=<工程.eprj3>)`，仍然不是让用户去开。
- `sch_read` 已返回每个引脚坐标（`components[].pins[].x/y`）和 `net_flags`，接线/贴标签的坐标一次拿全，别再用 `eda_invoke` 调 `getAllPinsByPrimitiveId` 重复读；拿到坐标后在一次 invoke 里循环把全部 `addNetLabel` 贴完，再 `sch_read`/`sch_audit` 验收一次。半离线 `get` 可能回旧快照，连通性交给 `sch_audit`/网表/DRC 判定。
- 参考设计里的无源件（BOOT/SS/COMP、软启动、补偿、去耦）按 datasheet 典型应用电路直接补，缺料按参数平替，不要因为参考电路没列全就停下来问用户；多次尝试仍不通时，把当前状态和阻塞点写进方案.md，先把能做的（布局、其余网络、导出）做完，再统一说明并给解决建议，不要空停在验证上。
- 同一处 DRC/audit 失败连续 2~3 次修不掉时换思路（不是停手）：先看是不是摆放问题（`pcb_review` / `pcb_audit`），再换参数/换工具；常规工具确实覆盖不到时，可以读 `eda_doc_api` / 读图元回读数据写 `eda_invoke` 小脚本试（改前先 `pcb_baseline`/保留原状态，改后回读并重跑审计），或提出新工具能力并汇报「可固化方法」。不要反复用同一参数死磕同一调用；审计还有未通过项时不要收尾交付，直到修完全过或证明确实是硬约束做不到（并列出已尝试办法）。
- `sch_place_components` 返回的 `primitiveId` 要留着：删除器件用 `eda.sch_SourcePrimitiveComponent.remove({primitiveId, withWires:true})`，只认 `primitiveId`（传 designator 报 `PARAM_REQUIRED`）。`sch_connect_pins` 走 Source，不依赖画布，放完件即可连。`sch_remove_primitives` 删 `wire` 会连带整条连通网络（Source 侧一个网络只留一个导线组），只要拆某个引脚就改用 `sch_remove_pin_wires`。

## 边界

- lceda-pro CLI 不支持 SPICE 仿真、电磁/热仿真、3D 光追导出；需要这些要明说。AI 生成的原理图必须用网表/DRC 验证，不能只看 `ok:true`；`sch_Drc.check(false,false,true)` 取详细条目，写脚本前用 `eda_doc_api` 确认签名。jlc 脚本的 44 条 PCB 审计规则不纳入验收，只做计算与 ERC。

最后校验: 2026-12-28
