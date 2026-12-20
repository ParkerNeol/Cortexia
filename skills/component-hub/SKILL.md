---
name: component-hub
description: 当用户问元器件库存、查料、补货、低库存、立创（LCSC）订单导入或批量出入库时使用，走 component-hub 插件的 ch_* 工具，不要直接改 workspace/项目/component-hub/data 下的文件
enables:
  - ch_status
  - ch_search
  - ch_low_stock
  - ch_add
  - ch_update
  - ch_import_order
---

# 元器件库（component-hub 插件）

数据在中立服务里：`workspace/项目/component-hub/` 用 node 起在 127.0.0.1:5000。
页面和 Cortexia 都通过 REST 读写，`data/` 下文件由服务写入，禁止直接用 write_file 改。

## 常用工具

- `ch_status`：服务状态、数据版本、总数、低库存数、库存总值
- `ch_search`：关键词/类别/低库存筛选，返回简要清单（id、名称、型号、库存、位置）
- `ch_get`：按 id / model / product_code 取完整信息
- `ch_add`：新增元器件，可 auto_location=true 自动分配位置编号
- `ch_update`：改字段；`stock_delta` 增减库存，`set_stock` 直接设值
- `ch_checkout` / `ch_inbound`：批量出入库，带历史记录
- `ch_low_stock`：低库存清单
- `ch_stats`：总数、总值、类别分布、近 N 天出入库
- `ch_orders`：立创订单列表；带 order_code 看详情
- `ch_import_order`：按订单号导入，默认 dry_run，先看计划再执行
- `ch_import_xlsx`：从订单导出的 XLSX 导入
- `ch_lcsc_search`：立创商城搜料（料号/型号/品牌/封装/库存/阶梯价），本地没命中或选型时用
- `ch_lcsc_detail`：按 productId 看商品详情（品牌、目录、封装、最小包装）
- `ch_lcsc_price` / `ch_lcsc_stock`：按 C 编号批量查阶梯价 / 实时库存
- `ch_lcsc_bom_search`：按型号批量匹配立创料号
- `ch_lcsc_bom_submit` / `ch_lcsc_bom_result`：上传 BOM 文件自动匹配，再用 bom_uuid 查结果
- `ch_lcsc_enquiry`：询价（create / info / pre_order）
- `ch_lcsc_pre_order`：现货预下单，返回下单链接，调用前先向用户确认清单
- `ch_settings_get` / `ch_settings_set`：子类别、位置前缀、参数定义
- `ch_credentials`：保存 LCSC appId/accessKey/secretKey 到服务端
- `ch_export`：导出 JSON/CSV 到 workspace/exports/

## 标准流程

1. 问库存/找料：`ch_search`，拿到 name/model/stock/location 直接回答，别把整条 JSON 念出来。
2. 改库存：先 `ch_search` 或 `ch_get` 确认唯一对象，再 `ch_update(stock_delta=…)` 或 `ch_checkout`/`ch_inbound`。
3. 多件同名（比如一堆 0603 电阻）：按 location 或 id 区分；不要凭 model 猜。
4. 导入订单：先 `ch_import_order(order_code, dry_run=true)`，把 create/inbound/skip 数量报给用户；用户确认后再 `dry_run=false`。
   已存在条目默认 strategy=inbound（入库并保留参数）；要更新参数用 update；不想动已存在用 skip。
5. 导入失败提示凭据缺失：让用户在设置页「LCSC API 凭据」填，或让用户把凭据给你后调 `ch_credentials`。
6. 选型找料：本地 `ch_search` 没命中，用 `ch_lcsc_search` 搜立创；拿到 C 编号后用 `ch_lcsc_stock` / `ch_lcsc_price` 确认有货和价格。
7. BOM 匹配：`ch_lcsc_bom_search` 适合少量型号；整份 BOM 用 `ch_lcsc_bom_submit(file_path)` 再 `ch_lcsc_bom_result(bom_uuid)`。

## 服务管理

插件会先探 `/api/data/health`，服务没起时按 `.cortexia/component_hub.json` 的 auto_start 自动
用 node 拉起，日志在 `.cortexia/component_hub/server.log`。找不到 node 或端口被占用时工具会返回错误原文，
按错误里给的提示处理（端口占用先用 stop.bat 关掉旧实例）。

## 常见失败

- "匹配到多个元器件"：返回了候选 id，用 id 重试，不要猜。
- "库存不足"：批量出库整体被拒，报缺口给用户，别拆成部分执行。
- 页面里的旧数据：页面以服务端为准，刷新即可；不要从浏览器 localStorage 迁数据（首次打开会自动提示迁移一次）。
- 不要把 ch_* 的返回包成自己的话术重复一遍；字段直接用用户能懂的说法：剩 3 个、阈值 10、位置 R-012。

最后校验: 2026-12-20
