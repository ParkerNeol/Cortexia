---
name: hardware
description: 当用户要开关灯、调亮度、查设备状态或控制继电器/传感器时使用，走 hardware 插件的 MQTT 工具，不要跑 shell 脚本
enables:
  - hw_devices
  - hw_status
  - hw_command
---

# 硬件交互（hardware 插件）

设备清单是数据，不是代码：`.cortexia/hardware.json`。新增设备改这个文件，不用改插件。

## 三个工具

- `hw_devices`：列出设备和每个设备支持的指令名
- `hw_status`：读 retained 状态，返回在线状态 + 解析后的字段，只读
- `hw_command`：发一条指令并回读确认，参数 device / command / value

## 标准流程

1. 不确定设备名和指令名时先调 `hw_devices`；台灯只有 `desk_lamp` 时可以直接按下面写。
2. 控制：`hw_command(device="desk_lamp", command="on")`，一次调用完成，不要先 list_dir 找脚本，也不要跑 `lamp_ctl.py`。
3. 用户只问状态："灯现在亮着吗/有人吗" → `hw_status(device="desk_lamp")`，按 state 字段回答：on 是开关，pct 是亮度百分比，override=1 表示人工压制雷达，person=1 表示雷达有人，uptime 是板子上电秒数。
4. 亮度和开关分开：`brightness` 是设定绝对百分比（1-100），`dim`/`bright` 是相对减/加。

## 桌面台灯（desk_lamp）固件语义

- `lamp_off`：灭灯并置 override=1，之后雷达有人也不亮
- `lamp_on`：点亮并清 override，控制权交回雷达；雷达无人时约 120 秒后自动灭
- `brightness 0` 等价于 `lamp_off`
- 用户说"别让它自己灭/锁定"时说明 override 的机制，需要就发 `off` 后不要再发 `on`

## 回复怎么写

- 指令返回 `changed=true` 说明状态真的变了，按 state_after 念给用户（开/关、亮度百分比）
- `changed=false` 且 online 正常：说明指令没有改变当前状态（例如本来就亮着），如实说，不要编造成"已执行"
- `online="offline"`：板子不在线，指令进了 broker，要明确说等设备上线才生效
- 失败时把 error 原文带上，不要只说"失败了"

## 常见失败

- `缺少 paho-mqtt`：pip install paho-mqtt
- `连接 broker 失败`：broker.emqx.io 公共 broker 偶尔抽风，重试一次；仍失败就说网络问题
- `状态没变化`：先 `hw_status` 看板子是否在线、override 是否卡在 1

最后校验: 2026-12-16
