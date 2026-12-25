'use client';

import {
  ArrowLeft,
  ArrowRight,
  BookOpen,
  Brain,
  CalendarDays,
  CheckCircle2,
  ChevronRight,
  Circle,
  ClipboardCheck,
  FolderOpen,
  History,
  Lightbulb,
  MessageSquare,
  Network,
  RefreshCw,
  Rocket,
  Search,
  Settings,
  ShieldAlert,
  ShieldCheck,
  Terminal,
  Wrench,
} from 'lucide-react';
import Link from 'next/link';
import { useEffect, useMemo, useState } from 'react';

type IconType = typeof BookOpen;

const PARTS = [
  { id: 'start', label: '入门' },
  { id: 'memory', label: '记忆' },
  { id: 'daily', label: '日常' },
  { id: 'advanced', label: '进阶' },
] as const;

type PartId = (typeof PARTS)[number]['id'];

interface Step {
  title: string;
  body: string;
  say?: string;
  code?: string;
  tip?: string;
}

interface Chapter {
  id: string;
  part: PartId;
  icon: IconType;
  title: string;
  subtitle: string;
  minutes: number;
  href?: string;
  hrefLabel?: string;
  tag?: string;
  intro: string;
  steps: Step[];
  checklist: string[];
}

const CHAPTERS: Chapter[] = [
  {
    id: 'start',
    part: 'start',
    icon: Rocket,
    title: '启动与界面',
    subtitle: '打开 Desktop，认识九个入口',
    minutes: 3,
    tag: 'Desktop',
    intro:
      'Cortexia 只跑在 Desktop 应用里。前端是 Next.js，后端是 Python，所有数据存在本机，不上云。',
    steps: [
      {
        title: '启动 Desktop',
        body: '双击项目根目录的「启动Cortexia.vbs」，或开始菜单里的 Cortexia。桌面壳会拉起 Next 生产服务和 Python 后端；首次启动需要先构建前端，约 1-3 分钟，之后秒开。',
        tip: '不要用 next dev 跑桌面壳。开发模式每开一个页面就常驻一个 webpack 进程，内存会吃掉几个 GB。',
      },
      {
        title: '看侧栏九个入口',
        body: '会话、锚点、历史、记忆、图谱、项目、MQTT、教程、设置。侧栏底部实时显示链图状态、链尾项目、会话日志、知识笔记，相当于大脑体检仪。',
      },
      {
        title: '看首页概览',
        body: '中间是功能卡片，下面四个数字：链尾项目、链首关键词、知识笔记、健康度。再往下是数据源、链图最近更新、运行中会话和待提取数量。',
        tip: '第一次使用时数字很小是正常的，后面几章会把它填满。',
      },
      {
        title: '桌面通知',
        body: '桌面壳每 30 秒拉一次主动消息队列。日程提醒、天气预警、信息源 digest 会弹系统通知，点一下跳到锚点页或会话页。',
      },
      {
        title: '数据放在哪',
        body: '源码运行时，数据在仓库根目录；安装版在 %APPDATA%\\Cortexia\\。配置、链图、会话日志、笔记、日程全部在本机，不经过任何云端。',
      },
    ],
    checklist: [
      '桌面应用能正常打开',
      '侧栏底部数字能显示出来',
      '知道源码版和安装版的数据目录不同',
    ],
  },
  {
    id: 'chat',
    part: 'start',
    icon: MessageSquare,
    title: '第一次对话',
    subtitle: '聊天、附件、工具模式与审批',
    minutes: 8,
    href: '/session',
    hrefLabel: '打开会话页',
    intro:
      '会话页是主战场。每轮对话都会自动写进 project/_sessions/ 下的日志，聊完就能直接做三层提取。',
    steps: [
      {
        title: '发第一句话',
        body: '在输入框打字，Enter 发送，Shift+Enter 换行。空对话时页面会给四个示例问题，点一下直接填进输入框。',
      },
      {
        title: '把文件带进对话',
        body: '点输入框上方的「附件」，或把文件直接拖进聊天区。支持 Excel、Word、PDF、文本和图片；发送时会一起交给 Cortexia，同时复制到「附件/」留档，之后还能用 read_file 找回。',
        tip: '图片会先走图片识别模型，识别不了再退回本机 Windows OCR。复杂地图和表格可以让模型调用 vision_assist 再看一遍。',
      },
      {
        title: '看回复底部的意图标签',
        body: '每条回复下面有一行小标签，例如「事实 / 回忆 · 82%」。这是 Cortexia 先判断这轮是什么问题，再决定要不要检索链图或笔记、开放哪组工具。',
        tip: '问候类消息一般不会触发检索，只有命中链首关键词或概念时才注入记忆。',
      },
      {
        title: '理解五档本机工具',
        body: '关闭：不碰本机文件。只读：只能查看。每次确认：读取放行，写入和命令弹审批。自动执行：工作区内自动跑，高危命令仍拦截。完全信任：不弹窗，按 Esc 紧急中止。',
      },
      {
        title: '先出计划',
        body: '勾上「先出计划」，模型只能读文件，读完提交一份计划。你点「批准计划」它才开始动手；点「继续规划」它会保持只读，重新提交。',
      },
      {
        title: '体验一次审批',
        body: '把工具模式切到「每次确认」，说「在 workspace 里创建一个 hello.txt，内容是 hello」。弹窗会显示操作、路径和写入预览；「允许一次」只执行当前操作，「总是允许」会记住这个精确操作。',
      },
      {
        title: '新会话与命名',
        body: '点右上角「新会话」立即换一个会话 ID；旧对话保留在历史页。点会话标题可以重命名，名字会写进日志头。每天 07:30 应用会自动开新会话，旧会话进入待提取流程。',
      },
      {
        title: '一个会话里多任务并行',
        body: '同一个会话可以连续发多个问题，每个问题一个任务同时跑（后端每会话并发上限 3，超出排队）。顶部「工作台」显示进行中任务的阶段、最近工具和耗时，完成后回答挂在对应问题下，可以用「回复 #N」跳回。不用切新会话，旧问题也不会打断新问题。',
      },
    ],
    checklist: [
      '成功发出至少一条消息并收到回复',
      '看到过回复底部的意图标签',
      '带过一次附件或拖入过一个文件',
      '在「每次确认」模式下完成过一次允许或拒绝',
    ],
  },
  {
    id: 'extract',
    part: 'memory',
    icon: History,
    title: '三层提取与历史',
    subtitle: '把对话沉降成记忆',
    minutes: 8,
    href: '/history',
    hrefLabel: '打开历史页',
    intro:
      '三层提取是 Cortexia 的海马体：把一段对话压成三层文件，同时把关键词注入链图。历史页负责回放、提取、导入和删除。',
    steps: [
      {
        title: '对话自动落盘',
        body: '每轮对话都会写进 project/_sessions/<会话ID>.log，附件在日志里记成「原文件 → 附件/路径」。不需要手动保存。',
      },
      {
        title: '历史页三个区',
        body: 'Cortexia 聊天记录：还在运行中的会话。已提取会话：已经归档到项目下的三层产物。第三方会话记录：从 DeepSeek 等导出的 .md / .txt。顶部搜索同时匹配标题、项目和正文。',
      },
      {
        title: '手动触发提取',
        body: '在聊天记录右侧点「提取」，会调用 LLM，通常 1-3 分钟。历史页顶部出现提取任务面板，可以切到别的页面，提取不会中断。完成后自动刷新并写入链图。',
      },
      {
        title: '认识三层文件',
        body: 'L3 是清洁会话记录 project/<项目>/sessions/，L2 是尾链摘要 project/<项目>/tails/，L1 是云团节点 project/<项目>/cloud/。层数越高越精简，越适合塞进提示词。',
      },
      {
        title: '导入第三方会话',
        body: '点「上传会话记录」选 .md / .txt，或在 Desktop 里用「导入本机文件」。文件会进「第三方会话记录/」，然后点「导入并提取」一步到位。',
        tip: '支持「### 用户 / ### 助手」「User: / Assistant:」「你： / DeepSeek：」等常见格式。',
      },
      {
        title: '删除与清理',
        body: '删除已提取会话会连带删掉三层 YAML、链尾和关联边，删除前会二次确认。会话页还能清理没有正文的空壳日志，有正文的日志和当前会话都会保留。',
      },
      {
        title: '自动收尾',
        body: '守护进程每天 07:30 把旧会话复制到 _pending/，加上结束标记后批量跑三层提取。一直没命名过的会话会自动补上当天日期。',
      },
      {
        title: '导出话题片段',
        body: '想把某个话题单独留档，用会话导出按时间窗或关键词圈定范围，整理成 Markdown 写到桌面。默认目录读注册表的桌面位置，桌面被重定向到别的盘也能写对。界面里走 session_export 工具，命令行如下。',
        code: 'python cortexia-ai.py session-export --from 00:11 --to 00:35 -g 抽象 --title "抽象讨论"',
      },
    ],
    checklist: [
      '完成过一次「提取」',
      '看到过提取任务面板和完成提示',
      '知道 L1 / L2 / L3 分别存在哪个目录',
      '导入过一份第三方会话记录',
    ],
  },
  {
    id: 'graph',
    part: 'memory',
    icon: Network,
    title: '链图记忆',
    subtitle: '链首、链尾、引力与筛选',
    minutes: 7,
    href: '/graph',
    hrefLabel: '打开图谱页',
    intro:
      '链图是二分图：链首是关键词，链尾是一次会话或一篇笔记。一次提取产生一个链尾和最多 5 个链首，自动连线。',
    steps: [
      {
        title: '挑一个视图',
        body: '图谱设置里有「分区布局」和「时间轴」两种视图。分区依据可以选云团、学科领域或维度；云团视图还能在 Canvas 全量和 SVG 截断之间切换。',
      },
      {
        title: '点节点看详情',
        body: '点链尾：右侧显示它的链首关键词和「引力邻居」，括号里是引力值。点链首：显示关联的所有链尾和「相关链首」，相关度越高说明两个概念越接近。',
      },
      {
        title: '边太多就分层',
        body: '边分层可以单独开关 H→T 边、引力边、跨维度引力、脉线和标签。第一次打开建议先关掉引力边，只看会话和关键词的原始关系。',
      },
      {
        title: '筛选',
        body: '按维度、学科领域、云团过滤节点。筛选后没有节点，就调整条件，或直接在下方手动加一条链尾。',
      },
      {
        title: '手动加一条记忆',
        body: '右下角「手动添加链尾」：填标题、逗号分隔的关键词、可选摘要。适合把一次没走提取流程的讨论补进链图。关键词是整个系统的检索入口，尽量用专业术语。',
        tip: '关键词最多 10 个，标题最多 120 字。',
      },
      {
        title: '验证召回生效',
        body: '回到会话页问「我之前研究过 <刚填的关键词> 吗？」，回复里应该能引用到刚加的链尾。如果关键词对不上口语，语义召回会把链尾目录交给 LLM 再选一次。',
      },
    ],
    checklist: [
      '切换过两种图谱视图',
      '点开过一个链首和一个链尾的详情',
      '看懂引力邻居和相关链首的区别',
      '手动添加过一条链尾并能被聊天召回',
    ],
  },
  {
    id: 'memory',
    part: 'memory',
    icon: Brain,
    title: '记忆事实层',
    subtitle: '一行条事实、承诺与想法',
    minutes: 6,
    href: '/memory',
    hrefLabel: '打开记忆页',
    intro:
      '链图记的是「哪次会话聊过什么」，记忆页记的是「你说过的一行条事实」。事实按主题分文件存在 memory/，抽取和检索都比链尾更直接。',
    steps: [
      {
        title: '看四个统计',
        body: '事实、主题、未完成承诺、逾期承诺。事实是对话里抽出来的短句，主题对应 memory/ 下的目录。',
      },
      {
        title: '列表与时间轴',
        body: '列表按主题分组，时间轴按日期倒序。顶部搜索框过滤事实，下面一排主题标签可以只看某一类。',
      },
      {
        title: '未完成承诺',
        body: '你说过的「明天给你」「下周整理一下」会被抽成承诺。未完成的会单独列出来，临近到期进入晨报和主动提醒。',
      },
      {
        title: '随笔与想法',
        body: 'memory/随笔/ 下的长文想法单独一栏，带 status、trigger 和久未推进天数。想法不是知识库笔记，不会被拆成一行条事实；久未推进会每天提醒你一次。',
      },
      {
        title: '和知识库的区别',
        body: '知识笔记是外部资料摄入进来的，事实是关于你的信息，随笔是你自己的思考。三者都进链图，但在记忆页和知识页分开呈现。',
      },
      {
        title: '会话内句柄与自查',
        body: '召回结果会带 [m1] 这类句柄。想让模型展开某条记忆，直接说「展开 m1」或调 memory_open 取全文；记忆没覆盖时用 memory_search 按线索自查，结果也带句柄。句柄只在当前会话内有效，失效了就重新检索。',
      },
    ],
    checklist: [
      '看到过至少一条事实',
      '切换过列表和时间轴',
      '知道承诺和随笔分别在哪里',
    ],
  },
  {
    id: 'schedule',
    part: 'daily',
    icon: CalendarDays,
    title: '锚点与主动推送',
    subtitle: '日程到点提醒，条件成立时巡查',
    minutes: 6,
    href: '/schedule',
    hrefLabel: '打开锚点页',
    intro:
      '锚点页分日程和巡查两个页签。聊天里提到的时间安排会被后台抽取成事件，低置信度的先标成待确认；条件型需求会被写成 check(ctx) 脚本，在巡查页签里定期检查。提醒、天气、信息源和想法回顾共用一套投递队列。',
    steps: [
      {
        title: '从对话里自动记录',
        body: '说「我周五要去找一下导师」，后台线程会调 fast 档模型抽事件，静默写入日程，不阻塞回复。置信度 0.55-0.75 的标「待确认」，低于 0.55 只写审计日志。',
      },
      {
        title: '管理事件',
        body: '锚点页的日程页签按未来 30 天分组。待确认的可以确认，已记录的可以标完成或取消。取消、改期、稍后、静音也能从对话里识别。',
      },
      {
        title: '条件巡查',
        body: '说「帮我盯着链尾数量，到 500 提醒我采用 embedding 方案」，系统会写一条 check(ctx) 脚本，批准后在巡查页签里定期检查。条件成立时走推送队列，脚本可以随时查看、试跑或取消。',
      },
      {
        title: '提醒规则',
        body: '全天事件前一天 20:00 提醒；有钟点的事件默认提前 120 分钟、30 分钟，再加前一天 20:00。同一条提醒会去重，不会重复轰炸。',
      },
      {
        title: '晨报与主动消息',
        body: '每天 07:30 后生成晨报：昨天干了什么、今天有什么日程、哪些承诺到期。天气预警、信息源 digest、想法回顾也走同一个出站队列，桌面通知和企业微信各投各的。',
      },
      {
        title: '防打扰',
        body: '默认 23:00-07:30 静默；reminder、weather、digest 有每日配额；刚聊过天时，非高优先级消息会延后 10 分钟。',
        tip: '想先观察推送效果，可以在 .cortexia/proactive.json 里把 dry_run 设成 true，只写队列不投递。',
      },
      {
        title: 'MQTT 调试',
        body: 'MQTT 页可以配 broker、订阅主题、发布消息、看实时消息流。接智能家居设备或调试传感器时用，和日程提醒是两套东西。',
      },
    ],
    checklist: [
      '在聊天里说一个带时间的安排，看到日程出现',
      '确认或完成过一条日程',
      '知道晨报在什么时候生成',
    ],
  },
  {
    id: 'projects',
    part: 'daily',
    icon: FolderOpen,
    title: '项目工作区',
    subtitle: '看 README、建项目、打开文件',
    minutes: 5,
    href: '/projects',
    hrefLabel: '打开项目页',
    intro:
      '项目页管理 workspace/项目/ 下的真实工作区项目，不是 project/ 里的提取产物。新建、查看、重命名、删除、打开文件夹都在这里。',
    steps: [
      {
        title: '项目放在哪',
        body: '每个项目是 workspace/项目/<名字>/，里面至少有一个 README。你会在这里写代码、放资料、跑脚本。',
      },
      {
        title: '新建项目',
        body: '底部表单填名字和一句话描述，点新建。也可以直接对聊天说「新建项目，名字叫 X」，模型会调用 project_create，不用反问。',
      },
      {
        title: '看项目卡片',
        body: '卡片显示 README 标题、描述、文件数、更新时间。点「查看 README」就地展开，不用进详情。',
      },
      {
        title: '进目录树',
        body: '点卡片进入 /projects/<名字>。文件夹可以展开折叠，点文件用系统默认程序打开；「打开文件夹」和「定位」通过 Desktop 桥接调用资源管理器。',
      },
      {
        title: '重命名与删除',
        body: '在项目页直接改名或删除。删除会移除整个项目目录，属于不可恢复操作，操作前会确认。',
      },
      {
        title: '别和 project/ 混淆',
        body: 'project/ 是三层提取的产物：sessions、tails、cloud。workspace/项目/ 是你实际开发的项目。两个目录名字像，用途完全不同。',
      },
    ],
    checklist: [
      '看到过至少一个工作区项目',
      '新建过一个项目',
      '进过目录树并用系统程序打开过文件',
    ],
  },
  {
    id: 'settings',
    part: 'advanced',
    icon: Settings,
    title: '设置与模型',
    subtitle: '供应商、模型操作、Token 流量',
    minutes: 7,
    href: '/settings',
    hrefLabel: '打开设置页',
    intro:
      '设置页是分类入口：LLM 配置、插件配置、外部智能体、系统信息。所有改动直接写 .cortexia/config.json，保存前自动备份，不需要重启。',
    steps: [
      {
        title: '模型页',
        body: '左侧供应商，右侧编辑。填名称、API Key、请求地址、API 格式、认证方式和默认模型。每个模型可以单独设 tier、是否支持图片输入、是否多模态、max_tokens。',
      },
      {
        title: '测试连接',
        body: '每个模型后面的「测试」会发一次 ping，完成后显示响应耗时。返回成功再保存，避免把坏配置写进去。',
        tip: '页面上能看到完整密钥，因为只在本机运行。绝对不要把服务暴露到局域网。',
      },
      {
        title: '模型操作',
        body: '给路由、意图解析、分词、语义召回、图片识别这些语义操作指定主模型、副模型和兜底模型。主模型失败或超时，副模型接管；副模型也失败或冷却时轮到兜底模型，再往后才是其余启用后端，都失败才退回确定性实现。还可以给模型起别名（模型变量），操作里引用变量名，改变量指向时所有引用一起生效。',
        tip: '标「可慢速」的操作可以放心分配给天翼这类慢模型；标「响应敏感」的不要用慢模型。主回答和工具循环不在这张表里，按 fast / capable 层级调度，工具循环可单独指定后端。',
      },
      {
        title: 'Token 流量',
        body: '按天堆叠柱状图，按后端和模型聚合 token 与平均响应时间。悬停看当天合计、输入输出和调用次数，下方表格保留明细。数据只在本机。',
      },
      {
        title: '插件配置',
        body: '列出所有插件，展开看工具清单和 risk，一键启停。manifest 每次请求重新扫描，启停立即生效；改插件入口 tools.py 需要重启后端。',
      },
      {
        title: '外部智能体',
        body: '把任务派给本机 CLI agent（CodeBuddy Code）后台跑，跑完验收后写回链图。这里配置主 agent 的适配器、命令、模型、权限模式、最大轮次和超时，点「测试连接」确认 CLI 可用且已登录。登录态归 CLI 自己管，Cortexia 不碰 token。',
        tip: 'CodeBuddy 走 -p 非交互模式，用前必须先在本机终端登录过一次；不传工作目录时在独立临时目录执行，不会碰现有工程。',
      },
      {
        title: '系统信息',
        body: '显示项目根目录、主配置路径、链图路径、项目产物路径、版本和用户偏好摘录。可以在这里直接打开项目根目录。',
      },
    ],
    checklist: [
      '测试连接成功过一次',
      '知道配置备份存在哪里',
      '看过一次 Token 流量图',
      '启停过一个插件',
      '配置过外部智能体或看懂它的用法',
    ],
  },
  {
    id: 'safety',
    part: 'advanced',
    icon: ShieldCheck,
    title: '工具与安全边界',
    subtitle: '工作区、只读内核、Esc 中止',
    minutes: 6,
    href: '/session',
    hrefLabel: '去会话页试试',
    intro:
      'Cortexia 的工作区默认就是项目根目录，所以它能读改自己的源码。边界分三层：哪些禁写、哪些只读、其余放开。这是应用层守卫，不是操作系统沙箱。',
    steps: [
      {
        title: '工作区就是项目根',
        body: '默认工作区是 D:\\Desktop\\Cortexia。聊天里的 read_file、write_file、apply_patch、execute_command 都只能落在这个目录里，路径逃逸会被拒绝。',
      },
      {
        title: '禁写与只读',
        body: '禁写：.git、.env、.cortexia/config.json、user_preferences.yml、node_modules、构建产物。只读内核：cortexia_workspace.py、cortexia_permissions.py、tests/ 等。改这些文件等于改权限判定本身，所以直接拒绝写入。',
      },
      {
        title: '工具清单',
        body: '读取用 list_dir、read_file、grep_search、glob_files；修改用 apply_patch、write_file；执行用 execute_command。改已有文件优先用 apply_patch，整文件重写才用 write_file。',
      },
      {
        title: '大输出落盘',
        body: '工具结果超过 12000 字符会全文写进 workspace/.spill/<会话>/，上下文只留头 4000 字、尾 1000 字和路径。模型用 read_file 带 offset/limit 回读，不会一次把上下文撑爆。',
      },
      {
        title: '失败经验',
        body: '同类工具失败会带上历史参数、错误和是否已经成功过；反复复发的规则会提示先检查再操作。同一规则 relapse 到阈值，会导出成待修复清单，由人看源码。',
      },
      {
        title: 'Esc 与远程急停',
        body: '本机按 Esc 会在下一个检查点中断当前操作。手机上看不到键盘，给企业微信发「停 / 停止操作 / 别动了 / stop」，网关会置同一个中断标志。',
        tip: '高风险删除、格式化、关机、改启动项会硬拦截；rm -rf、del /s 这类即使「自动执行」也要确认。',
      },
    ],
    checklist: [
      '用 read_file 或 grep_search 查过工作区文件',
      '用 apply_patch 改过一个小文件',
      '知道只读内核文件不能写',
      '按过一次 Esc 或发过一次「停」',
    ],
  },
  {
    id: 'cli',
    part: 'advanced',
    icon: Terminal,
    title: '命令行与远程',
    subtitle: 'CLI、技能、插件、企业微信',
    minutes: 6,
    tag: 'CLI',
    intro:
      '网页之外还有一层：命令行、技能、插件、MCP 和企业微信远程。日常主流程在界面里，批量维护和扩展能力在这里。',
    steps: [
      {
        title: '常用 CLI',
        body: '在项目根目录执行 python cortexia-ai.py <子命令>。chain stats / recall / add 管链图，session-auto 批量提取，ingest 摄入文件，experience 看失败经验，proactive 看主动推送，health-check 做完整审计。',
        code: 'python cortexia-ai.py chain recall transformer nlp --top-k 5\npython cortexia-ai.py session-auto --tier fast\npython cortexia-ai.py ingest -f "文件路径"',
      },
      {
        title: '技能',
        body: 'skills/<name>/SKILL.md 是给模型的说明书。系统提示只注入 name 和 description，模型调 skill(name) 时才读正文。改了 CLI 子命令或工具名，跑 skill check 校验。',
      },
      {
        title: '插件',
        body: 'plugins/<name>/plugin.json 加 tools.py，可以注册新工具。risk 分 readonly / normal / high，由框架层统一执行权限，插件内部不需要自己判断。',
        code: 'python cortexia-ai.py plugin list\npython cortexia-ai.py plugin check',
      },
      {
        title: '在 Claude Code 里用',
        body: '本项目接了 cortexia MCP 服务器。可以直接自然语言说「我之前研究过 transformer 吗？」「把这次讨论记入链图」「帮我做三层提取」，Claude 会调对应工具。',
      },
      {
        title: '企业微信远程',
        body: 'cortexia_wecom.py 走官方智能机器人长连接，手机上随时对话。本机部署一般把 tool_mode 设成 trust，直接干活不弹窗，靠「停」和 Esc 兜底。',
        tip: '同一个 BotID 只能有一个长连接；睡眠时消息会丢，插电设「从不睡眠」能保持在线。',
      },
      {
        title: '守护进程',
        body: 'proactive daemon 每 60 秒一轮，负责晨报、日程提醒、天气、信息源扫描和想法回顾。cortexia_wecom_start.py 会顺带把它拉起来，开机自启脚本已经放进 Startup。',
        code: 'python cortexia-ai.py proactive status\npython cortexia-ai.py proactive tick --dry-run',
      },
    ],
    checklist: [
      '跑过一次 chain recall',
      '跑过一次 ingest 或 session-auto',
      '跑过 skill check 或 plugin check',
      '知道企业微信怎么发「停」',
    ],
  },
  {
    id: 'hardware',
    part: 'advanced',
    icon: Wrench,
    title: '硬件设计',
    subtitle: '从需求到原理图、PCB 与生产文件',
    minutes: 10,
    href: '/session',
    hrefLabel: '去会话页试试',
    tag: 'EDA',
    intro:
      '硬件设计是一条长流程：需求 → 方案文档 → 查料 → 画原理图 → 排 PCB → 布线 → 审计 → 导出生产文件。靠 eda 插件驱动嘉立创EDA专业版，配合 component-hub 查库存，硬件任务会拿到更大的工具额度并被「一次做完」闸门推着走到底，不用中途停下来问要不要继续。',
    steps: [
      {
        title: '前置准备',
        body: '先装好嘉立创EDA专业版（默认 D:/software/嘉立创EDA/lceda-pro/lceda-pro.exe，可在 .cortexia/eda.json 覆盖）。在 EDA「高级 → 扩展管理器」导入 eda-extension 构建的 .eext，扩展提供 external.cortexia.* 批量接口。扩展只在可见会话加载，画图时保持 EDA 窗口打开，headless 会话画不了。',
        tip: '没导入扩展时，eda_* 基础工具仍可用，sch_* 批量写入工具会返回导入提示。',
      },
      {
        title: '找料与库存',
        body: '缺 C 编号时用 eda_search 搜系统库器件，返回立创编号、封装和 uuid；再按 uuid 用 component-hub 的 ch_search 查库存。component-hub 是独立项目，监听本机 5000 端口，没部署就跳过库存查询，不影响画图。',
      },
      {
        title: '原理图排版',
        body: 'sch_read 读器件、网络标签和导线；sch_layout 按功能分区画框、区内器件排开不重叠、标签拉到引线末端，装不下自动升图幅（A4→A1）；sch_audit 查重叠。布局前用 sch_read 整理分区，再交给 sch_layout。',
      },
      {
        title: 'PCB 布局',
        body: 'pcb_review 分布局前/中/后三阶段：给板框、器件包络余量、利用率、连接器间距、去耦到电源脚距离这些数字，以及基本规则失败项。布局用 pcb_ca_place，它按连线代价加分区/相对位置软偏好自动重排，可以只预览（apply=false）或应用；指定 fixed 的器件会锁定不动。',
      },
      {
        title: '布线与审计',
        body: 'pcb_route 自研布线（4 层 + 内层平面 + 45 度，不用编辑器自带自动布线），pcb_clear_routing 只清走线和过孔准备重布。pcb_audit 跑基本规则（丝印不出板框、过孔不压焊盘、电感下方禁布、器件不重叠、焊盘不短路、信号连通）；布局后跑一次详细 DRC。',
      },
      {
        title: '导出与长流程',
        body: 'pcb_export 导出 Gerber、BOM、坐标、网表等生产文件到指定目录。整条流程由「一次做完」闸门兜底：模型中途停（承诺下一步、要料号、问要不要继续）会被推回，缺料号会按参数找平替，不用等用户。硬件任务默认 180 步 / 320 次调用，用尽自动续。',
        tip: '想批量取工具，用一次 tool_search 的 select: 一次带出多个工具名，少反复查 eda_doc_api。完整流程见 skills/hardware-design/。',
      },
    ],
    checklist: [
      '装好嘉立创EDA并导入 eda-extension',
      '用 eda_search 找过一次器件',
      '跑过 pcb_review 的布局前检查',
      '用 pcb_ca_place 预览或应用过一次布局',
      '导出过一次生产文件',
    ],
  },
];

const CONCEPTS = [
  { term: '链首（Head）', desc: '会话提取或笔记标签里的关键词，是检索入口。' },
  { term: '链尾（Tail）', desc: '一次会话或一篇知识笔记，是记忆本体。' },
  { term: '引力（Gravity）', desc: '两个链尾共享的链首越多，引力越大。' },
  { term: '相关度（Relevance）', desc: '两个链首共享的链尾越多，相关度越高。' },
  { term: '脉线（Pulse Line）', desc: '新链尾与召回过的旧链尾之间的加固连线。' },
  { term: 'L3 / L2 / L1', desc: '清洁会话记录 / 尾链摘要 / 云团节点，越高越精简。' },
  { term: '云团（Cloud）', desc: '按核心、内环、外环组织的提示词系统。' },
  { term: '记忆簇（Hub）', desc: '零词面重叠但同属一个生活面的会话链尾。' },
  { term: '事实层（Fact）', desc: 'memory/ 下的一行条事实，按主题分文件。' },
  { term: '工作区（Workspace）', desc: '默认是项目根目录，聊天工具只能在这里读写执行。' },
  { term: '工具模式（Tool Mode）', desc: 'off / readonly / ask / auto / trust，决定要不要审批。' },
  { term: '计划模式（Plan Mode）', desc: '模型只读文件，先交计划，批准后才动手。' },
  { term: '向量预筛（Embedding）', desc: '语义召回前先用 embedding 取 top-K 候选，再交给 LLM 挑，目录不膨胀。' },
  { term: '记忆句柄（[mN]）', desc: '召回结果带的会话内编号，用 memory_open 展开全文，只在本会话有效。' },
  { term: '模型变量', desc: '给模型起别名，操作里引用变量名，改变量指向时所有引用一起生效。' },
  { term: '外部智能体', desc: '把任务派给本机 CLI agent 后台执行，验收通过后写回链图。' },
  { term: '工具搜索（tool_search）', desc: '按名字批量取工具，用 select: 一次带出多个，少反复查询。' },
  { term: '嘉立创EDA（eda 插件）', desc: '驱动专业版画原理图与 PCB，扩展只在可见会话可用。' },
];

const TOTAL_MINUTES = CHAPTERS.reduce((sum, chapter) => sum + chapter.minutes, 0);
const DONE_KEY = 'cortexia.tutorial.done';
const CHECK_KEY = 'cortexia.tutorial.checks';

function readJSON<T>(key: string): T | null {
  try {
    const raw = window.localStorage.getItem(key);
    return raw ? (JSON.parse(raw) as T) : null;
  } catch {
    return null;
  }
}

function useProgress() {
  const [done, setDone] = useState<Record<string, boolean>>({});
  const [checks, setChecks] = useState<Record<string, number[]>>({});
  const [loaded, setLoaded] = useState(false);

  useEffect(() => {
    const storedDone = readJSON<Record<string, boolean>>(DONE_KEY);
    const storedChecks = readJSON<Record<string, number[]>>(CHECK_KEY);
    if (storedDone && typeof storedDone === 'object') setDone(storedDone);
    if (storedChecks && typeof storedChecks === 'object') setChecks(storedChecks);
    setLoaded(true);
  }, []);

  function toggleChapter(id: string) {
    setDone((prev) => {
      const next = { ...prev, [id]: !prev[id] };
      window.localStorage.setItem(DONE_KEY, JSON.stringify(next));
      return next;
    });
  }

  function toggleCheck(chapterId: string, index: number) {
    setChecks((prev) => {
      const current = new Set(prev[chapterId] ?? []);
      if (current.has(index)) current.delete(index);
      else current.add(index);
      const next = {
        ...prev,
        [chapterId]: [...current].sort((a, b) => a - b),
      };
      window.localStorage.setItem(CHECK_KEY, JSON.stringify(next));
      return next;
    });
  }

  function reset() {
    window.localStorage.removeItem(DONE_KEY);
    window.localStorage.removeItem(CHECK_KEY);
    setDone({});
    setChecks({});
  }

  const completed = CHAPTERS.filter((chapter) => done[chapter.id]).length;
  return { done, checks, loaded, completed, toggleChapter, toggleCheck, reset };
}

function matchesText(text: string, query: string): boolean {
  return !query || text.toLowerCase().includes(query);
}

function chapterText(chapter: Chapter): string {
  return [
    chapter.title,
    chapter.subtitle,
    chapter.intro,
    chapter.tag ?? '',
    ...chapter.steps.flatMap((step) => [
      step.title,
      step.body,
      step.say ?? '',
      step.tip ?? '',
      step.code ?? '',
    ]),
    ...chapter.checklist,
  ].join(' ');
}

function ProgressRing({ percent }: { percent: number }) {
  const radius = 22;
  const circumference = 2 * Math.PI * radius;
  const offset = circumference - (percent / 100) * circumference;
  return (
    <svg width="56" height="56" viewBox="0 0 56 56" className="shrink-0 -rotate-90">
      <circle cx="28" cy="28" r={radius} fill="none" stroke="currentColor" strokeWidth="5" className="text-border" />
      <circle
        cx="28"
        cy="28"
        r={radius}
        fill="none"
        stroke="currentColor"
        strokeWidth="5"
        strokeLinecap="round"
        strokeDasharray={circumference}
        strokeDashoffset={offset}
        className="text-primary transition-all duration-500"
      />
    </svg>
  );
}

export default function TutorialPage() {
  const { done, checks, loaded, completed, toggleChapter, toggleCheck, reset } = useProgress();
  const [activeId, setActiveId] = useState<string>(CHAPTERS[0].id);
  const [showConcepts, setShowConcepts] = useState(false);
  const [query, setQuery] = useState('');
  const [initialized, setInitialized] = useState(false);

  const normalizedQuery = query.trim().toLowerCase();

  const filteredChapters = useMemo(
    () => CHAPTERS.filter((chapter) => matchesText(chapterText(chapter), normalizedQuery)),
    [normalizedQuery]
  );

  const filteredConcepts = useMemo(
    () =>
      CONCEPTS.filter((concept) =>
        matchesText(`${concept.term} ${concept.desc}`, normalizedQuery)
      ),
    [normalizedQuery]
  );

  const active = CHAPTERS.find((chapter) => chapter.id === activeId) ?? CHAPTERS[0];
  const activeIndex = CHAPTERS.indexOf(active);
  const percent = loaded ? Math.round((completed / CHAPTERS.length) * 100) : 0;
  const checkedCount = (checks[active.id] ?? []).length;
  const nextOpen = CHAPTERS.find((chapter) => !done[chapter.id]);

  useEffect(() => {
    if (initialized) return;
    const hash = window.location.hash.replace('#', '');
    if (hash && CHAPTERS.some((chapter) => chapter.id === hash)) {
      setActiveId(hash);
      setInitialized(true);
      return;
    }
    if (!loaded) return;
    const firstOpen = CHAPTERS.find((chapter) => !done[chapter.id]);
    setActiveId((firstOpen ?? CHAPTERS[0]).id);
    setInitialized(true);
  }, [done, initialized, loaded]);

  function select(id: string) {
    setActiveId(id);
    window.history.replaceState(null, '', `#${id}`);
    document.getElementById('tutorial-top')?.scrollIntoView({ behavior: 'smooth', block: 'start' });
  }

  return (
    <div id="tutorial-top" className="p-8">
      <div className="mb-6 flex flex-wrap items-center justify-between gap-4">
        <div className="flex items-center gap-4">
          <BookOpen className="h-8 w-8 text-primary" />
          <div>
            <h1 className="text-2xl font-bold text-foreground">上手教程</h1>
            <p className="text-sm text-muted-foreground">
              {CHAPTERS.length} 章 · 约 {TOTAL_MINUTES} 分钟 · 跟着做一遍就能上手
            </p>
          </div>
        </div>

        <div className="flex items-center gap-3">
          <div className="flex items-center gap-3 rounded-xl border border-border bg-muted/40 px-4 py-2.5">
            <ProgressRing percent={percent} />
            <div>
              <p className="text-xs text-muted-foreground">学习进度</p>
              <p className="text-lg font-semibold leading-tight text-foreground">
                {completed}
                <span className="text-sm font-normal text-muted-foreground"> / {CHAPTERS.length}</span>
              </p>
            </div>
          </div>
          <button
            onClick={reset}
            disabled={completed === 0 && Object.keys(checks).length === 0}
            className="rounded-lg bg-muted px-3 py-2 text-xs text-muted-foreground transition-all hover:bg-primary hover:text-primary-foreground disabled:opacity-40"
          >
            重置进度
          </button>
        </div>
      </div>

      <div className="mb-6 neural-card p-4">
        <div className="flex flex-wrap items-center justify-between gap-4">
          <div className="min-w-[220px] flex-1">
            <div className="flex items-center justify-between text-xs text-muted-foreground">
              <span>总进度</span>
              <span className="text-foreground">{percent}%</span>
            </div>
            <div className="mt-2 h-2 w-full overflow-hidden rounded-full bg-background">
              <div
                className="h-full rounded-full bg-primary transition-all duration-500"
                style={{ width: `${percent}%` }}
              />
            </div>
            <p className="mt-2 text-xs text-muted-foreground">
              进度只存在本机浏览器。勾完检查点后点「标记本章完成」。
            </p>
          </div>
          {nextOpen ? (
            <button
              onClick={() => select(nextOpen.id)}
              className="flex items-center gap-2 rounded-lg bg-primary px-4 py-2 text-sm font-medium text-primary-foreground transition-all hover:bg-primary/90"
            >
              继续学习 · {nextOpen.title}
              <ArrowRight className="h-4 w-4" />
            </button>
          ) : (
            <span className="rounded-lg bg-[#00ff88]/15 px-4 py-2 text-sm text-[#00ff88]">
              全部章节已完成
            </span>
          )}
        </div>
      </div>

      <div className="grid grid-cols-1 gap-6 xl:grid-cols-[280px_minmax(0,1fr)]">
        <aside className="neural-card self-start p-3 xl:sticky xl:top-6">
          <div className="relative mb-3">
            <Search className="absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-muted-foreground" />
            <input
              value={query}
              onChange={(event) => setQuery(event.target.value)}
              placeholder="搜索章节、步骤或术语…"
              className="w-full rounded-lg border border-border bg-background py-2 pl-8 pr-3 text-xs text-foreground outline-none placeholder:text-muted-foreground focus:border-primary"
            />
          </div>

          {filteredChapters.length === 0 && filteredConcepts.length === 0 && (
            <p className="px-2 py-6 text-center text-xs text-muted-foreground">没有匹配的内容</p>
          )}

          <div className="space-y-4">
            {PARTS.map((part) => {
              const items = filteredChapters.filter((chapter) => chapter.part === part.id);
              if (items.length === 0) return null;
              return (
                <div key={part.id}>
                  <p className="mb-1.5 px-2 text-[10px] font-semibold uppercase tracking-wider text-muted-foreground">
                    {part.label}
                  </p>
                  <div className="space-y-1">
                    {items.map((chapter) => {
                      const index = CHAPTERS.indexOf(chapter) + 1;
                      const isActive = chapter.id === active.id;
                      const isDone = Boolean(done[chapter.id]);
                      return (
                        <button
                          key={chapter.id}
                          onClick={() => select(chapter.id)}
                          className={`flex w-full items-start gap-2.5 rounded-lg border p-2.5 text-left transition-all ${
                            isActive
                              ? 'border-primary bg-primary/10'
                              : 'border-transparent hover:border-primary/40 hover:bg-muted'
                          }`}
                        >
                          <span
                            className={`mt-0.5 flex h-5 w-5 shrink-0 items-center justify-center rounded-full text-[10px] font-semibold ${
                              isDone
                                ? 'bg-[#00ff88]/20 text-[#00ff88]'
                                : isActive
                                  ? 'bg-primary text-primary-foreground'
                                  : 'bg-muted text-muted-foreground'
                            }`}
                          >
                            {isDone ? <CheckCircle2 className="h-3.5 w-3.5" /> : index}
                          </span>
                          <span className="min-w-0 flex-1">
                            <span
                              className={`block truncate text-xs font-medium ${
                                isActive ? 'text-primary' : 'text-foreground'
                              }`}
                            >
                              {chapter.title}
                            </span>
                            <span className="mt-0.5 block truncate text-[11px] text-muted-foreground">
                              {chapter.minutes} 分钟{chapter.tag ? ` · ${chapter.tag}` : ''}
                            </span>
                          </span>
                        </button>
                      );
                    })}
                  </div>
                </div>
              );
            })}
          </div>

          <button
            onClick={() => setShowConcepts((value) => !value)}
            className="mt-3 flex w-full items-center justify-between rounded-lg bg-muted px-3 py-2 text-xs text-muted-foreground transition-all hover:bg-primary/15 hover:text-primary"
          >
            <span className="flex items-center gap-2">
              <Lightbulb className="h-3.5 w-3.5" />
              术语速查
              {normalizedQuery && (
                <span className="rounded bg-primary/15 px-1.5 py-0.5 text-[10px] text-primary">
                  {filteredConcepts.length}
                </span>
              )}
            </span>
            <ChevronRight
              className={`h-3.5 w-3.5 transition-transform ${
                showConcepts || normalizedQuery ? 'rotate-90' : ''
              }`}
            />
          </button>
          {(showConcepts || normalizedQuery) && (
            <div className="mt-2 space-y-2.5 rounded-lg bg-background p-3">
              {filteredConcepts.length === 0 && (
                <p className="text-[11px] text-muted-foreground">没有匹配的术语</p>
              )}
              {filteredConcepts.map((concept) => (
                <div key={concept.term}>
                  <p className="text-[11px] font-medium text-primary">{concept.term}</p>
                  <p className="text-[11px] leading-relaxed text-muted-foreground">{concept.desc}</p>
                </div>
              ))}
            </div>
          )}
        </aside>

        <section className="min-w-0 space-y-5">
          <div className="neural-card p-6">
            <div className="mb-4 flex flex-wrap items-start justify-between gap-4">
              <div className="flex items-start gap-4">
                <div className="rounded-xl bg-primary/10 p-3 text-primary">
                  <active.icon className="h-6 w-6" />
                </div>
                <div>
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="rounded bg-muted px-1.5 py-0.5 text-[10px] font-medium text-muted-foreground">
                      {PARTS.find((part) => part.id === active.part)?.label}
                    </span>
                    <span className="text-[10px] text-muted-foreground">
                      第 {activeIndex + 1} 章 · {active.minutes} 分钟
                    </span>
                    {active.tag && (
                      <span className="rounded bg-primary/10 px-1.5 py-0.5 text-[10px] font-medium text-primary">
                        {active.tag}
                      </span>
                    )}
                  </div>
                  <h2 className="mt-1 text-xl font-semibold text-foreground">{active.title}</h2>
                  <p className="mt-0.5 text-sm text-muted-foreground">{active.subtitle}</p>
                </div>
              </div>
              {active.href && (
                <Link
                  href={active.href}
                  className="rounded-lg bg-primary px-4 py-2 text-sm font-medium text-primary-foreground transition-all hover:bg-primary/90"
                >
                  {active.hrefLabel ?? '前往'}
                </Link>
              )}
            </div>

            <p className="mb-6 leading-relaxed text-muted-foreground">{active.intro}</p>

            <div className="space-y-3">
              {active.steps.map((step, index) => (
                <div key={step.title} className="flex gap-3">
                  <div className="flex flex-col items-center">
                    <span className="flex h-7 w-7 shrink-0 items-center justify-center rounded-full border border-primary/30 bg-primary/10 text-xs font-semibold text-primary">
                      {index + 1}
                    </span>
                    {index < active.steps.length - 1 && (
                      <span className="mt-1 w-px flex-1 bg-border" />
                    )}
                  </div>
                  <div className="min-w-0 flex-1 rounded-xl border border-border/70 bg-muted/40 p-4">
                    <p className="font-medium text-foreground">{step.title}</p>
                    <p className="mt-1 text-sm leading-relaxed text-muted-foreground">{step.body}</p>
                    {step.say && (
                      <div className="mt-3 rounded-lg border border-primary/30 bg-primary/5 p-3">
                        <p className="mb-1 flex items-center gap-1.5 text-xs text-muted-foreground">
                          <MessageSquare className="h-3 w-3" />
                          在会话页里这样说
                        </p>
                        <p className="text-sm text-primary">「{step.say}」</p>
                      </div>
                    )}
                    {step.code && (
                      <pre className="mt-2 overflow-auto whitespace-pre-wrap rounded-lg bg-background p-3 font-mono text-xs leading-relaxed text-foreground">
                        {step.code}
                      </pre>
                    )}
                    {step.tip && (
                      <div className="mt-3 flex items-start gap-2 rounded-lg border border-[#ffb347]/40 bg-[#ffb347]/10 p-3">
                        <Lightbulb className="mt-0.5 h-4 w-4 shrink-0 text-[#ffb347]" />
                        <p className="text-xs leading-relaxed text-[#ffb347]">{step.tip}</p>
                      </div>
                    )}
                  </div>
                </div>
              ))}
            </div>
          </div>

          <div className="neural-card p-6">
            <div className="mb-3 flex items-center justify-between gap-3">
              <div className="flex items-center gap-3">
                <ClipboardCheck className="h-5 w-5 text-[#00ff88]" />
                <h3 className="text-lg font-semibold text-foreground">本章检查点</h3>
              </div>
              <span className="text-xs text-muted-foreground">
                {checkedCount} / {active.checklist.length} 已勾选
              </span>
            </div>
            <ul className="space-y-1">
              {active.checklist.map((item, index) => {
                const checked = (checks[active.id] ?? []).includes(index);
                return (
                  <li key={item}>
                    <button
                      onClick={() => toggleCheck(active.id, index)}
                      className={`flex w-full items-start gap-2 rounded-lg px-2 py-1.5 text-left text-sm transition-colors hover:bg-muted ${
                        checked ? 'text-muted-foreground/60' : 'text-muted-foreground'
                      }`}
                    >
                      {checked ? (
                        <CheckCircle2 className="mt-0.5 h-4 w-4 shrink-0 text-[#00ff88]" />
                      ) : (
                        <Circle className="mt-0.5 h-4 w-4 shrink-0 text-muted-foreground/50" />
                      )}
                      <span className={checked ? 'line-through' : ''}>{item}</span>
                    </button>
                  </li>
                );
              })}
            </ul>

            <div className="mt-5 flex flex-wrap items-center justify-between gap-3 border-t border-border pt-4">
              <button
                onClick={() => toggleChapter(active.id)}
                className={`flex items-center gap-2 rounded-lg px-5 py-2.5 font-medium transition-all ${
                  done[active.id]
                    ? 'bg-[#00ff88]/15 text-[#00ff88] hover:bg-[#00ff88]/25'
                    : 'bg-primary text-primary-foreground hover:bg-primary/90'
                }`}
              >
                <CheckCircle2 className="h-4 w-4" />
                {done[active.id] ? '本章已完成（点击撤销）' : '标记本章完成'}
              </button>

              <div className="flex items-center gap-2">
                <button
                  onClick={() => select(CHAPTERS[Math.max(activeIndex - 1, 0)].id)}
                  disabled={activeIndex === 0}
                  className="flex items-center gap-1.5 rounded-lg bg-muted px-4 py-2 text-sm text-muted-foreground transition-all hover:bg-primary hover:text-primary-foreground disabled:opacity-40"
                >
                  <ArrowLeft className="h-4 w-4" />
                  上一章
                </button>
                <button
                  onClick={() => select(CHAPTERS[Math.min(activeIndex + 1, CHAPTERS.length - 1)].id)}
                  disabled={activeIndex === CHAPTERS.length - 1}
                  className="flex items-center gap-1.5 rounded-lg bg-muted px-4 py-2 text-sm text-muted-foreground transition-all hover:bg-primary hover:text-primary-foreground disabled:opacity-40"
                >
                  下一章
                  <ArrowRight className="h-4 w-4" />
                </button>
              </div>
            </div>
          </div>

          {active.id === 'safety' && (
            <div className="neural-card p-6">
              <div className="mb-3 flex items-center gap-3">
                <ShieldAlert className="h-5 w-5 text-[#ff4757]" />
                <h3 className="text-lg font-semibold text-foreground">安全红线</h3>
              </div>
              <ul className="space-y-2 text-sm leading-relaxed text-muted-foreground">
                <li>· 服务只绑定 127.0.0.1，设置页会显示完整密钥，不要暴露到局域网。</li>
                <li>· 本机工具只能读写工作区，路径逃逸会被拒绝；只读内核文件不能改。</li>
                <li>· 删除根目录、格式化、关机、改启动项等灾难命令硬拦截，任何模式都绕不过。</li>
                <li>· 企业微信网关只允许 allowed_users 里的账号，不接个人微信。</li>
                <li>· 这是应用层守卫，不是操作系统沙箱，重要数据仍然要自己备份。</li>
              </ul>
            </div>
          )}

          <div className="flex items-center justify-between rounded-xl border border-border bg-muted/30 px-4 py-3 text-xs text-muted-foreground">
            <span className="flex items-center gap-2">
              <RefreshCw className="h-3.5 w-3.5" />
              教程会随产品更新，看到过期步骤直接改这一页
            </span>
            <button
              onClick={() => select(CHAPTERS[0].id)}
              className="font-medium text-primary hover:underline"
            >
              回到第一章
            </button>
          </div>
        </section>
      </div>
    </div>
  );
}
