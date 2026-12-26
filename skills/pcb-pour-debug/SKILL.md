---
name: pcb-pour-debug
description: 当 PCB 铺铜断连、DRC 报大量未连接、铺铜 rebuild 没铜、或 set_pour_connect 改不动时使用，用 pcb_pour 的实铜诊断和断连闭环一步步定位，不靠猜也不让用户去界面点
enables:
  - pcb_pour
  - pcb_drc_config
  - pcb_check_drc
  - pcb_audit
---

# 铺铜断连排查

铺铜（Plane / Copper Region）的连通问题只有三类，先分清再动手，别把布线器当黑盒重跑。

## 第 0 步：先看实铜，别猜

`pcb_pour action=status` 会逐块回报 fill_count / fill_bbox / inside_board：

- fill_count 全是 0 → 有边框没铜，是坐标或净空问题（见第 3 步）
- 有 fill_count 但 inside_board=false → 实铜跑出板框，是坐标方向问题（见第 3 步）
- 有实铜且 inside_board=true 仍报断连 → 是连接方式/热焊问题（见第 2 步）

`pcb_pour action=rebuild check_drc=true` 重建后再看 status 和 drc，确认 rebuild 到底生成了几块铜。

## 第 1 步：断开铺铜前先确认它是不是主因

通孔焊盘、GND 过孔物理穿过内层平面也报断连时，几乎一定是铺铜/平面连接方式，不是走线。
这时不要拿走线去补，先修连接方式。

## 第 2 步：连接方式（connectMode / 热焊）

- `pcb_drc_config action=pour_connect_get`：只回 Plane 段里所有 connectMode / trackConnectMode / 线宽 / 间隙的真实值和路径，先看清楚结构。
- `pcb_drc_config action=set_pour_connect mode=direct`：枚举值官方没公开，direct 只是默认猜测。
- 若改完 `persisted=false`，说明规则没真写回，换 `connect_mode=<数字>` 直接试，或核对 pour_connect_get 的路径。
- 改完 `pcb_pour action=rebuild`，再 `pcb_pour action=connect_check`。

## 第 3 步：坐标与实铜

新建铺铜优先 `pcb_pour action=create` 传 `{net, layer, fit:"board"}`，让工具按板框包围盒生成，彻底绕开 rect 的 y 轴方向坑。
create 会自检实铜：没铜或出板框的铺铜会自动删除，并在 failed[].hint 里说明原因。
用 rect 手写时，先 `pcb_pour action=status` 看 fill_bbox 是否落在板框内，再判断坐标对不对。

## 第 4 步：闭环验证

`pcb_pour action=connect_check` 先跑 DRC、重建、再跑 DRC，返回 unconnected_delta（负数是变好）和 by_net（断连集中在哪些网络）。
每次都看 delta，别用同一种改法反复重跑；delta 不动就换根因假设。

## 常见失败

- rebuild 返回 region_count=0：没真正重建出铜，立刻用 status 看 fill_count，不是“成功了”。
- pcb_pour modify 传 points 被静默忽略：改几何走 create + delete，不要反复 modify。
- 连接方式改完 persisted=false：规则结构不对或没重新 open，用 pour_connect_get 核对，不要假定改成功了。
- 断连数越补越多：先停手，回头看是不是新打的桩压到别的焊盘，回滚到 baseline 再换策略。

全程用工具完成，不要让用户去 EDA 界面点属性面板。同类操作连续做 3 次没改善就停下来换根因，别原样重试。

最后校验: 2026-12-26
