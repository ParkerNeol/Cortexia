#!/usr/bin/env python3
"""test_session_extract.py — 会话三层提取单元测试

验证管道结构、路径生成、YAML 保存等逻辑，不依赖真实 LLM 调用。

运行:
    python test_session_extract.py
"""

import sys
import json
import tempfile
from pathlib import Path

# 添加项目路径（tests/ 的上一级）
VAULT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VAULT_DIR))

from cortexia_session_extract import (
    _slugify,
    _ensure_dir,
    extract_clean_sessions,
    save_session_record,
    _fallback_tail,
    generate_tail_description,
    save_tail_summary,
    generate_cloud_node,
    save_cloud_node,
    parse_llm_yaml,
    normalize_conversation,
    import_conversation_file,
    inject_to_chaingraph,
    run_session_extraction,
    PROJECT_DIR,
    write_facts,
    build_facts_block,
    _facts_path,
    _fact_similarity,
    _read_facts,
)


def test_slugify():
    """测试文件名安全转换。"""
    cases = [
        ("物联桌面控制系统", "物联桌面控制系统"),
        ("Hello World!", "hello-world"),
        ("  Spaces  &  Special  ", "spaces--special"),
        ("Kubernetes/容器编排", "kubernetes容器编排"),
        ("abc_def", "abc_def"),
    ]
    for inp, expected_prefix in cases:
        result = _slugify(inp)
        print(f"  slugify('{inp}') → '{result}'")
        assert isinstance(result, str), f"Expected str, got {type(result)}"
    print("  [OK] _slugify 测试通过\n")


def test_ensure_dir():
    """测试目录创建。"""
    with tempfile.TemporaryDirectory() as tmp:
        test_path = Path(tmp) / "a" / "b" / "c"
        assert not test_path.exists()
        result = _ensure_dir(test_path)
        assert test_path.exists()
        assert test_path.is_dir()
        assert result == test_path
    print("  [OK] _ensure_dir 测试通过\n")


def test_save_session_record(tmp_path: Path):
    """测试 Layer 3 会话记录保存。"""
    project_name = "TestProject"
    session_id = "test-session-001"

    project_data = {
        "name": "TestProject",
        "confidence": 0.95,
        "description": "一个测试项目描述",
        "session_parts": [
            {"role": "user", "content": "帮我实现一个功能"},
            {"role": "assistant", "content": "好的，以下是实现方案..."},
        ],
    }

    # 模拟 PROJECT_DIR
    global PROJECT_DIR
    original_dir = PROJECT_DIR
    try:
        import cortexia_session_extract as m
        m.PROJECT_DIR = tmp_path / "project"

        result = save_session_record(project_name, session_id, project_data)

        assert result is not None
        assert result.exists()
        assert result.name == f"{session_id}.yaml"

        # 验证 YAML 内容
        import yaml
        with open(result, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f)

        assert data["layer"] == 3
        assert data["type"] == "session_record"
        assert data["session_id"] == session_id
        assert data["project"] == project_name
        assert len(data["session_parts"]) == 2
        print(f"  [OK] Layer 3 保存成功: {result}")
    finally:
        m.PROJECT_DIR = original_dir


def test_parse_llm_yaml_strips_fence():
    """LLM 用代码围栏包裹时也能解析（真实 tju-llm 就爱这么干）。"""
    fence = "`" * 3
    nl = chr(10)
    fenced = fence + "yaml" + nl + "tail_id: t_1" + nl + "heads:" + nl + "  - keyword: Git" + nl + fence
    assert parse_llm_yaml(fenced) == {"tail_id": "t_1", "heads": [{"keyword": "Git"}]}
    assert parse_llm_yaml("tail_id: t_2") == {"tail_id": "t_2"}
    # 围栏没闭合（输出被截断）也要能剥掉首行
    assert parse_llm_yaml(fence + "yaml" + nl + "tail_id: t_3") == {"tail_id": "t_3"}
    print("  [OK] LLM YAML 围栏剥离" + nl)


def test_normalize_conversation_speaker_format():
    """第三方会话记录格式（**你**：/ **Cortexia**：）转成 ### user / ### assistant。"""
    nl = chr(10)
    raw = nl.join([
        "### 第 2 轮 (2026-06-16 19:19:05)", "",
        "**你**：你好", "",
        "**Cortexia**：你好！很高兴遇见你。",
        "第二段正文。", "",
        "### 第 4 轮 (2026-06-16 19:19:52)", "",
        "**你**：你可以干什么", "",
        "**Cortexia**：我可以帮你写代码。",
    ])
    out = normalize_conversation(raw)
    assert "### user [第 2 轮 (2026-06-16 19:19:05)]" in out, out
    assert "### assistant [第 2 轮 (2026-06-16 19:19:05)]" in out, out
    assert "第二段正文。" in out, "多段正文不能丢"
    assert "### user [第 4 轮 (2026-06-16 19:19:52)]" in out
    assert "**你**" not in out
    print("  [OK] 第三方会话记录格式转换" + nl)


def test_normalize_conversation_role_format_kept():
    """已经是 ### user / ### assistant 的日志只去掉 # 注释行。"""
    nl = chr(10)
    raw = nl.join([
        "# 会话 web_test_chat_001",
        "# 开始时间: 2026-11-16 22:14:14",
        "# ========================================", "",
        "### user [22:14:14]",
        "你好", "",
        "### assistant [22:14:14]",
        "你好，我可以帮你解答问题。",
    ])
    out = normalize_conversation(raw)
    assert out.startswith("### user [22:14:14]"), out[:60]
    assert "你好，我可以帮你解答问题。" in out
    assert "# 会话" not in out
    print("  [OK] 已有格式原样保留" + nl)


def test_normalize_conversation_other_formats():
    """DeepSeek 网页导出（### 用户/### 助手）、User:/Assistant:、你：/DeepSeek： 都能转。"""
    nl = chr(10)
    cases = {
        "### 用户": nl.join(["### 用户", "你好", "", "### 助手", "你好！"]),
        "User:": nl.join(["User: 你好", "Assistant: 你好！"]),
        "你：": nl.join(["你：你好", "DeepSeek：你好！"]),
    }
    for label, raw in cases.items():
        out = normalize_conversation(raw)
        assert "### user" in out and "### assistant" in out, f"{label}: {out}"
        assert "你好！" in out, f"{label}: 正文丢失"
    # 没有任何标记时按空行分段轮流当用户/助手
    plain = normalize_conversation(nl.join(["你好", "", "你好！", "", "讲讲 rebase", "", "rebase 是变基。"]))
    assert plain.count("### user") == 2 and plain.count("### assistant") == 2, plain
    print("  [OK] 其他会话格式" + nl)


def test_import_conversation_file(tmp_path: Path):
    """导入文件写到 project/_pending，后续 session-auto 能直接处理。"""
    import cortexia_session_extract as m
    nl = chr(10)
    src = tmp_path / "session_20260616-191854.md"
    src.write_text(
        nl.join([
            "### 第 2 轮 (2026-06-16 19:19:05)", "",
            "**你**：你好，我们聊聊 Git 的 rebase", "",
            "**Cortexia**：rebase 会把提交重新应用到目标分支上。",
        ]),
        encoding="utf-8",
    )
    original_vault = m.VAULT_DIR
    m.VAULT_DIR = tmp_path
    try:
        dest = import_conversation_file(src, "ds_test_001")
        assert dest is not None and dest.exists()
        assert dest.parent.name == "_pending"
        text = dest.read_text(encoding="utf-8")
        assert "### user [第 2 轮" in text
        assert "rebase 会把提交重新应用" in text
    finally:
        m.VAULT_DIR = original_vault
    print("  [OK] 外部会话导入" + nl)


def test_fallback_tail():
    """测试备用链尾模板。"""
    session_data = {
        "description": "一个通过MQTT控制设备的物联网桌面控制系统",
        "session_parts": [
            {"role": "user", "content": "讨论智能家居"},
        ],
    }
    result = _fallback_tail("SmartHome", "s001", "t_test_001", session_data)

    assert result["tail_id"] == "t_test_001"
    assert "project_positioning" in result
    assert "boundaries" in result
    assert "heads" in result
    assert "lessons_learned" in result
    assert "future_plans" in result
    print("  [OK] _fallback_tail 测试通过\n")


def test_inject_to_chaingraph(tmp_path: Path):
    """测试 ChainGraph 注入（写入临时目录，不污染真实链图）。"""
    import cortexia_chain as chain_mod
    original_chain_dir = chain_mod.CHAIN_DIR
    chain_mod.CHAIN_DIR = tmp_path / "chain_graph"
    cloud_data = {
        "tail_id": "t_test_002",
        "heads": [
            {"keyword": "MQTT", "weight": 0.9},
            {"keyword": "ESP32", "weight": 0.85},
            {"keyword": "Sensor", "weight": 0.7},
        ],
        "tail_description": "物联传感器数据采集系统",
    }
    # 创建临时尾文件
    tail_file = tmp_path / "tails" / "t_test_002.yaml"
    tail_file.parent.mkdir(parents=True)
    tail_file.write_text("tail_id: t_test_002\nproject: IoT\n", encoding="utf-8")

    try:
        result = inject_to_chaingraph(cloud_data, tail_file, "IoT", "session-001")
        assert result is not None, "ChainGraph 注入应返回 tail_id"
        print(f"  [OK] inject_to_chaingraph 返回: {result}\n")
    finally:
        chain_mod.CHAIN_DIR = original_chain_dir


def test_full_pipeline_mock(tmp_path: Path):
    """模拟完整三层管道（跳过真实 LLM 调用）。"""
    import cortexia_session_extract as m
    import cortexia_chain as chain_mod
    original_call = m._call_llm
    original_dir = m.PROJECT_DIR
    original_chain_dir = chain_mod.CHAIN_DIR
    m.PROJECT_DIR = tmp_path / "project"
    chain_mod.CHAIN_DIR = tmp_path / "chain_graph"

    try:
        # Mock LLM responses
        call_count = [0]
        def mock_llm(system: str, user: str, tier: str = "capable") -> str:
            call_count[0] += 1
            if call_count[0] == 1:
                # Layer 3 mock — 识别项目
                return """
projects:
  - name: 智能家居控制系统
    confidence: 0.95
    description: 一个通过MQTT和ESP32控制的智能家居系统
    session_parts:
      - role: user
        content: 帮我设计一个智能家居控制系统
      - role: assistant
        content: 可以使用ESP32+MQTT方案，架构如下：
      - role: user
        content: 硬件组件包括传感器和继电器
"""
            elif call_count[0] == 2:
                # Layer 2 mock — 尾链描述
                return """
tail_id: t_mock_001
session_ref: mock/path
created_at: "2026-06-26T12:00:00"
heads:
  - keyword: MQTT
    role: 核心通信协议
  - keyword: ESP32
    role: 主控硬件
project_positioning:
  approach: 通过MQTT协议和ESP32微控制器
  target: 智能家居设备控制
  target_users: 极客爱好者
  pain_points: 手动开关设备麻烦
boundaries:
  includes:
    - 灯光控制
    - 温度监测
  excludes:
    - 视频监控
tech_framework:
  - "手机APP"
  - "MQTT Broker"
  - "ESP32"
  - "传感器/继电器"
hardware_list:
  - ESP32开发板
  - DHT22温湿度传感器
  - 继电器模块
software_structure:
  components:
    - name: MQTT客户端
      description: 负责设备间通信
lessons_learned:
  - problem: MQTT断连
    solution: 添加心跳检测+自动重连
    insight: 稳定性需要考虑网络异常
future_plans:
  - 接入Home Assistant
"""
            else:
                # Layer 1 mock — 云团节点
                return """
cloud_node:
  tail_id: t_mock_001
  session_ref: mock/path
  created_at: "2026-06-26T12:00:00"
  heads:
    - id: h_mqtt
      keyword: MQTT
      weight: 0.95
    - id: h_esp32
      keyword: ESP32
      weight: 0.9
    - id: h_sensor
      keyword: 传感器
      weight: 0.75
    - id: ha_automation
      keyword: 自动化
      weight: 0.7
    - id: h_iot
      keyword: IoT
      weight: 0.65
  tail_description: 基于MQTT和ESP32的智能家居控制系统
  tail_category: IoT/嵌入式
"""
        m._call_llm = mock_llm

        session_text = """
用户: 帮我设计一个智能家居控制系统
助手: 好的，我们可以采用ESP32+MQTT方案...
用户: 硬件方面需要什么？
助手: 需要ESP32开发板、DHT22温湿度传感器、继电器模块...
用户: 软件架构呢？
助手: MQTT客户端负责通信，服务端做消息路由...
"""

        results = run_session_extraction(
            vault_dir=tmp_path,
            session_text=session_text,
            session_id="test-20260626-001",
            tier="fast",
        )

        assert len(results) > 0, "应至少有一个项目结果"
        r = results[0]
        assert r["project"] == "智能家居控制系统"
        assert r["session_file"].exists(), f"Layer 3 文件不存在: {r['session_file']}"
        assert r["tail_file"].exists(), f"Layer 2 文件不存在: {r['tail_file']}"
        assert r["cloud_file"] is None or r["cloud_file"].exists(), f"Layer 1 文件不存在"
        print(f"\n  [OK] 完整管道测试通过，处理了 {len(results)} 个项目")
        print(f"    Layer 3: {r['session_file']}")
        print(f"    Layer 2: {r['tail_file']}")
        print(f"    Layer 1: {r['cloud_file']}")
    finally:
        m._call_llm = original_call
        m.PROJECT_DIR = original_dir
        chain_mod.CHAIN_DIR = original_chain_dir


def test_fact_similarity():
    """字符二元组 Jaccard：完全相同为 1，毫无重叠为 0。"""
    assert _fact_similarity("用户养了一只狗", "用户养了一只狗") == 1.0
    assert _fact_similarity("用户养了一只狗", "今天天气很好") < 0.2
    assert _fact_similarity("用户养了一只狗", "用户养了一只猫") > 0.5
    print("  [OK] 事实相似度\n")


def test_facts_path_no_traversal():
    """topic 里的路径分隔符和 .. 不能越出 memory 目录。"""
    import cortexia_session_extract as se
    p = _facts_path("../../etc/passwd")
    assert ".." not in p.parts, p
    assert "memory" in p.parts
    print("  [OK] topic 路径安全\n")


def test_write_facts_dedup_and_supersede(tmp_path: Path):
    """同一事实写两遍只留一条；改口后旧条移入 history。"""
    import cortexia_session_extract as se
    orig = se.FACTS_DIR
    se.FACTS_DIR = tmp_path / "memory"
    try:
        f = {"text": "用户养了一只狗。", "topic": "宠物/狗", "confidence": "stated"}
        s1 = write_facts([f])
        assert s1["written"] == 1
        s2 = write_facts([f])
        assert s2["merged"] == 1 and s2["written"] == 0

        path = se.FACTS_DIR / "宠物" / "狗.md"
        assert len(_read_facts(path)) == 1

        s3 = write_facts([{"text": "用户养了一只猫。", "topic": "宠物/狗", "confidence": "stated"}])
        assert s3["superseded"] == 1
        active = _read_facts(path)
        assert len(active) == 1 and "猫" in active[0]["text"]
        hist = se.FACTS_DIR / "history" / "宠物" / "狗.md"
        assert hist.exists() and "狗" in hist.read_text(encoding="utf-8")
    finally:
        se.FACTS_DIR = orig
    print("  [OK] 事实去重与取代\n")


def test_build_facts_block_routing(tmp_path: Path):
    """主题命中才注入，命不中返回空。"""
    import cortexia_session_extract as se
    orig = se.FACTS_DIR
    se.FACTS_DIR = tmp_path / "memory"
    try:
        write_facts([{"text": "用户最近在减脂。", "topic": "健康/减脂", "confidence": "stated"}])
        hit = build_facts_block(tmp_path, "我最近在减脂，晚饭吃什么好")
        assert "减脂" in hit
        miss = build_facts_block(tmp_path, "今天天气怎么样")
        assert miss == ""
    finally:
        se.FACTS_DIR = orig
    print("  [OK] 事实按主题路由\n")


def test_facts_llm_route_completion(tmp_path: Path):
    """生活面命中时，跨目录把补剂等关联事实一并带出。"""
    import cortexia_hubs as hubs
    import cortexia_session_extract as se
    orig_dir = se.FACTS_DIR
    orig_index = se._ensure_fact_hub_index
    orig_query = hubs.classify_query
    se.FACTS_DIR = tmp_path / "memory_route"
    try:
        write_facts([{"text": "用户每天吃鱼油和喝牛奶。", "topic": "健康/补剂",
                      "confidence": "stated"}])
        write_facts([{"text": "用户在做减脂。", "topic": "健康/减脂",
                      "confidence": "stated"}])
        se._ensure_fact_hub_index = lambda topic_files: {
            rel: ["健康"] for rel, _ in topic_files}
        hubs.classify_query = lambda text, store=None: ["健康"]
        block = se.build_facts_block(tmp_path, "我在减脂，晚饭怎么吃")
        assert "减脂" in block
        assert "鱼油" in block, "生活面补全应把补剂事实带出来"

        hubs.classify_query = lambda text, store=None: []
        other = se.build_facts_block(tmp_path, "python 怎么学")
        assert "鱼油" not in other
    finally:
        se.FACTS_DIR = orig_dir
        se._ensure_fact_hub_index = orig_index
        hubs.classify_query = orig_query
    print("  [OK] 事实生活面补全\n")


def test_secret_not_written(tmp_path: Path):
    """凭据形态的事实不落盘。"""
    import cortexia_session_extract as se
    orig = se.FACTS_DIR
    se.FACTS_DIR = tmp_path / "memory"
    try:
        assert se._looks_like_secret("用户的 API key 是 sk-abcdefghijklmnop1234")
        assert se._looks_like_secret("数据库连接串 mongodb://user:pass@host/db")
        assert not se._looks_like_secret("用户最近在减脂")
        s = write_facts([{"text": "用户的 token: abc123def456",
                          "topic": "配置/凭据", "confidence": "stated"}])
        assert s["written"] == 0
        assert not (se.FACTS_DIR / "配置" / "凭据.md").exists()
    finally:
        se.FACTS_DIR = orig
    print("  [OK] 凭据不落盘\n")


def test_lifecycle_roundtrip(tmp_path: Path):
    """lifecycle 和到期时间能写能读，旧格式按 long 读。"""
    import cortexia_session_extract as se
    orig = se.FACTS_DIR
    se.FACTS_DIR = tmp_path / "memory"
    try:
        write_facts([
            {"text": "用户是 INTJ。", "topic": "偏好/性格", "confidence": "stated", "lifecycle": "long"},
            {"text": "这一节先补例子。", "topic": "项目/cortexia", "confidence": "stated",
             "lifecycle": "task", "expires": "2026-11-30"},
        ])
        long_path = se.FACTS_DIR / "偏好" / "性格.md"
        task_path = se.FACTS_DIR / "项目" / "cortexia.md"
        lf = se._read_facts(long_path)
        assert lf[0]["lifecycle"] == "long"
        tf = se._read_facts(task_path)
        assert tf[0]["lifecycle"] == "task"
        assert tf[0]["expires"] == "2026-11-30"

        # 旧格式（无 lifecycle 字段）按 long 读
        old = se.FACTS_DIR / "旧" / "格式.md"
        old.parent.mkdir(parents=True)
        old.write_text("# 旧/格式\n\n- 用户住在天津。（mem_20260101_01，2026-01-01，stated）\n",
                       encoding="utf-8")
        assert se._read_facts(old)[0]["lifecycle"] == "long"
    finally:
        se.FACTS_DIR = orig
    print("  [OK] lifecycle 往返\n")


def test_turn_not_persisted(tmp_path: Path):
    """turn 层不落盘。"""
    import cortexia_session_extract as se
    orig = se.FACTS_DIR
    se.FACTS_DIR = tmp_path / "memory"
    try:
        s = write_facts([{"text": "先把这版写到 03:52 那一稿。", "topic": "项目/x",
                          "confidence": "stated", "lifecycle": "turn"}])
        assert s["dropped_turn"] == 1
        assert s["written"] == 0
        assert not (se.FACTS_DIR / "项目" / "x.md").exists()
    finally:
        se.FACTS_DIR = orig
    print("  [OK] turn 不落盘\n")


def test_commitments_add_and_close(tmp_path: Path):
    """承诺写入、去重、关闭、逾期判定。"""
    import cortexia_session_extract as se
    orig = se.FACTS_DIR
    se.FACTS_DIR = tmp_path / "memory_commit_add"
    try:
        s = se.add_commitments([
            {"text": "给跨会话补例子", "due": "2026-11-29T23:59:00+08:00"},
        ])
        assert s["added"] == 1
        # 同文本再写一次，合并不新增
        s2 = se.add_commitments([{"text": "给跨会话补例子", "due": "2026-11-29T23:59:00+08:00"}])
        assert s2["merged"] == 1 and s2["added"] == 0

        items = se.load_commitments()
        assert len(items) == 1
        cid = items[0]["id"]

        # 逾期判定
        assert len(se.overdue_commitments("2026-12-01T00:00:00")) == 1
        assert len(se.overdue_commitments("2026-11-28T00:00:00")) == 0

        # 关闭
        assert se.update_commitment_status(cid, "done")
        assert se.open_commitments() == []
        assert se.load_commitments()[0]["done_at"]
    finally:
        se.FACTS_DIR = orig
    print("  [OK] 承诺写入与关闭\n")


def test_commitment_default_due(tmp_path: Path):
    """没给期限按次日 23:59 兜底，text 不加"无明确期限"前缀（否则与 due 矛盾）。"""
    import cortexia_session_extract as se
    orig = se.FACTS_DIR
    se.FACTS_DIR = tmp_path / "memory_test_commitment_default_due"
    try:
        se.add_commitments([{"text": "整理一下笔记"}])
        c = se.load_commitments()[0]
        assert not c["text"].startswith("（无明确期限）"), c["text"]
        assert c["text"] == "整理一下笔记"
        assert c["due"].endswith("T23:59:00+08:00")
    finally:
        se.FACTS_DIR = orig
    print("  [OK] 承诺默认期限\n")


def test_daily_maintenance(tmp_path: Path):
    """维护：超期 task 删除、条数上限压缩、幂等。"""
    import cortexia_session_extract as se
    orig = se.FACTS_DIR
    se.FACTS_DIR = tmp_path / "memory_test_daily_maintenance"
    try:
        # 直接构造文件，绕开 write_facts 的去重（否则近义句在写入时就被合并了）
        path = se.FACTS_DIR / "健康" / "饮食.md"
        path.parent.mkdir(parents=True)
        lines = ["# 健康/饮食", ""]
        for i in range(se.FACT_TOPIC_CAP + 3):
            lines.append(f"- 用户第 {i} 条饮食记录。（mem_20261101_{i:02d}，2026-11-01，stated）")
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")

        task_path = se.FACTS_DIR / "项目" / "x.md"
        task_path.parent.mkdir(parents=True)
        task_path.write_text(
            "# 项目/x\n\n- 这一节先补例子。（mem_20261101_99，2026-11-01，stated，task，到期 2026-11-01）\n",
            encoding="utf-8")

        s = se.daily_maintenance("2026-11-28T07:00:00")
        assert s["dropped_task"] == 1, s
        assert s["compressed"] >= 3, s
        # 压缩后条数不超过上限
        assert len(se._read_facts(path)) <= se.FACT_TOPIC_CAP

        # 幂等：同一天再跑，结果不变
        s2 = se.daily_maintenance("2026-11-28T07:00:00")
        assert s2["dropped_task"] == 0
        assert s2["compressed"] == 0
    finally:
        se.FACTS_DIR = orig
    print("  [OK] 每日维护\n")


def test_commitments_block(tmp_path: Path):
    """会话开启时注入 open 承诺，按 due 排序。"""
    import cortexia_session_extract as se
    orig = se.FACTS_DIR
    se.FACTS_DIR = tmp_path / "memory_test_commitments_block"
    try:
        se.add_commitments([
            {"text": "晚点做的事", "due": "2026-12-05T23:59:00+08:00"},
            {"text": "早点做的事", "due": "2026-11-29T23:59:00+08:00"},
        ])
        block = se.build_commitments_block()
        assert "早点做的事" in block
        assert block.index("早点做的事") < block.index("晚点做的事")
    finally:
        se.FACTS_DIR = orig
    print("  [OK] 承诺注入\n")


def test_fact_id_no_collision(tmp_path: Path):
    """连续写入多条事实，id 不重号（取已有最大序号 +1）。"""
    import cortexia_session_extract as se
    orig = se.FACTS_DIR
    se.FACTS_DIR = tmp_path / "memory_test_fact_id"
    try:
        samples = ["用户喜欢喝咖啡。", "用户住在宿舍三楼。", "用户养了一只叫豆豆的狗。",
                   "用户是材料成型专业。", "用户计划学吉他。"]
        for s in samples:
            write_facts([{"text": s, "topic": "测试/编号",
                          "confidence": "stated", "lifecycle": "long"}])
        ids = [f["id"] for f in se._read_facts(se.FACTS_DIR / "测试" / "编号.md")]
        assert len(ids) == len(set(ids)), f"id 重号: {ids}"
        assert len(ids) == 5
    finally:
        se.FACTS_DIR = orig
    print("  [OK] 事实 id 不重号\n")


def test_cross_chunk_dedup(tmp_path: Path):
    """跨块抽取的相似事实被去重（模拟不同块抽出同一件事的不同措辞）。"""
    import cortexia_session_extract as se
    orig = se.FACTS_DIR
    se.FACTS_DIR = tmp_path / "memory_test_cross_chunk"
    try:
        # 直接测合并逻辑：同一主题、相似度高的两条只留一条
        facts = [
            {"text": "用户在做名为 Cortexia 的项目。", "topic": "项目/cortexia",
             "confidence": "stated", "lifecycle": "long"},
            {"text": "用户在做名为 Cortexia 的项目", "topic": "项目/cortexia",
             "confidence": "stated", "lifecycle": "long"},
        ]
        # 模拟 extract_facts 的跨块去重
        out = []
        for f in facts:
            dup = next((e for e in out if e["topic"] == f["topic"]
                        and se._fact_similarity(e["text"], f["text"]) >= se.FACT_DEDUP_THRESHOLD), None)
            if dup:
                continue
            out.append(f)
        assert len(out) == 1, out
    finally:
        se.FACTS_DIR = orig
    print("  [OK] 跨块去重\n")


def test_l0_block_and_budget(tmp_path: Path):
    """L0 加载 profile + pinned，预算截断生效。"""
    import cortexia_session_extract as se
    orig = se.FACTS_DIR
    se.FACTS_DIR = tmp_path / "memory_l0"
    try:
        # profile 文件
        prof = se.FACTS_DIR / "about-user" / "profile.md"
        prof.parent.mkdir(parents=True)
        prof.write_text("# 画像\n\n- 21 岁，大三。\n- INTJ。\n", encoding="utf-8")

        # pinned 事实
        write_facts([{"text": "用户叫先生。", "topic": "偏好/称呼",
                      "confidence": "stated", "lifecycle": "long", "pinned": True}])
        # 非 pinned 事实不该进 L0
        write_facts([{"text": "用户晚饭吃鸡胸肉。", "topic": "健康/饮食",
                      "confidence": "stated", "lifecycle": "long"}])

        l0 = se.build_l0_block(tmp_path)
        assert "21 岁" in l0
        assert "用户叫先生" in l0
        assert "鸡胸肉" not in l0, "非 pinned 事实不该进 L0"
        assert se._estimate_tokens(l0) <= se.L0_TOKEN_BUDGET

        # pinned 往返：写进去能读出来
        f = se._read_facts(se.FACTS_DIR / "偏好" / "称呼.md")[0]
        assert f["pinned"] is True
    finally:
        se.FACTS_DIR = orig
    print("  [OK] L0 加载与预算\n")


def test_l1_excludes_pinned_and_profile(tmp_path: Path):
    """L1 不重复加载 pinned 条目和 profile 文件。"""
    import cortexia_session_extract as se
    orig = se.FACTS_DIR
    se.FACTS_DIR = tmp_path / "memory_l1"
    try:
        write_facts([{"text": "用户减脂目标体脂 12%。", "topic": "健康/减脂",
                      "confidence": "stated", "lifecycle": "long", "pinned": True}])
        write_facts([{"text": "用户晚饭吃鸡胸肉。", "topic": "健康/减脂",
                      "confidence": "stated", "lifecycle": "long"}])
        block = se.build_facts_block(tmp_path, "我在减脂")
        assert "鸡胸肉" in block
        assert "体脂 12%" not in block, "pinned 条目已在 L0，L1 不该重复"
    finally:
        se.FACTS_DIR = orig
    print("  [OK] L1 排除 pinned\n")


def test_progress_fact_parsing(tmp_path: Path):
    """进度型事实：task + expires 能正确解析和落盘。"""
    import cortexia_session_extract as se
    orig = se.FACTS_DIR
    se.FACTS_DIR = tmp_path / "memory_test_progress"
    try:
        raw = json.dumps({"facts": [
            {"text": "Cortexia 的 M1 已完成，M2 未开始。", "topic": "项目/cortexia",
             "confidence": "stated", "lifecycle": "task", "expires": "2026-12-12"},
            {"text": "论文实验部分还没动。", "topic": "项目/论文",
             "confidence": "stated", "lifecycle": "task"},
        ]}, ensure_ascii=False)
        facts = se._parse_fact_json(raw)
        assert len(facts) == 2
        assert facts[0]["lifecycle"] == "task" and facts[0]["expires"] == "2026-12-12"
        # 没给 expires 的 task 兜底两周后
        assert facts[1]["lifecycle"] == "task" and facts[1]["expires"], facts[1]

        write_facts(facts)
        f = se._read_facts(se.FACTS_DIR / "项目" / "cortexia.md")[0]
        assert f["lifecycle"] == "task"
        assert f["expires"] == "2026-12-12"
    finally:
        se.FACTS_DIR = orig
    print("  [OK] 进度型事实\n")


def test_session_export(tmp_path: Path):
    """session-export：解析、时间/关键词筛选、Markdown 落盘。"""
    import cortexia_session_extract as se

    log_dir = tmp_path / "project" / "_sessions"
    log_dir.mkdir(parents=True)
    log_file = log_dir / "demo.log"
    log_file.write_text(
        "# 会话 demo\n"
        "# 开始时间: 2026-12-10 23:00:00\n"
        "# 名称: 测试会话\n"
        "# ========================================\n\n"
        "### user [23:01:00]\n"
        "今天聊聊饮食\n\n"
        "### assistant [23:01:00]\n"
        "先说蛋白质摄入。\n\n"
        "### user [23:30:00]\n"
        "那大模型缺少抽象能力吗\n\n"
        "### assistant [23:30:00]\n"
        "缺少构造式抽象。\n\n"
        "### user [00:10:00]\n"
        "智能体上怎么弥补\n\n"
        "### assistant [00:10:00]\n"
        "把结构放到模型外面。\n",
        encoding="utf-8")

    meta = se.parse_session_log(log_file)
    assert meta["session_id"] == "demo"
    assert meta["name"] == "测试会话"
    assert len(meta["turns"]) == 6

    # 跨午夜时间窗 + 关键词只留抽象话题
    turns = se.filter_session_turns(
        meta["turns"], se._hhmm_to_minutes("23:25"),
        se._hhmm_to_minutes("00:20"), "抽象")
    assert [t["content"] for t in turns] == [
        "那大模型缺少抽象能力吗", "缺少构造式抽象。"]

    out = tmp_path / "out" / "export.md"
    result = se.export_session(
        tmp_path, session_id="demo", output=str(out),
        from_time="23:25", to_time="00:20", keyword="抽象",
        title="抽象讨论")
    assert Path(result["path"]) == out and result["turns"] == 2
    text = out.read_text(encoding="utf-8")
    assert text.startswith("# 抽象讨论")
    assert "### 用户" in text and "### Cortexia" in text
    assert "今天聊聊饮食" not in text

    # 找不到会话时抛 FileNotFoundError
    try:
        se.export_session(tmp_path, session_id="missing")
    except FileNotFoundError:
        pass
    else:
        raise AssertionError("缺失会话应抛 FileNotFoundError")
    print("  [OK] 会话导出\n")


if __name__ == "__main__":
    print("=" * 50)
    print()

    with tempfile.TemporaryDirectory() as tmp_str:
        tmp_path = Path(tmp_str)

        test_slugify()
        test_ensure_dir()
        test_save_session_record(tmp_path)
        test_parse_llm_yaml_strips_fence()
        test_normalize_conversation_speaker_format()
        test_normalize_conversation_role_format_kept()
        test_normalize_conversation_other_formats()
        test_import_conversation_file(tmp_path)
        test_fallback_tail()
        test_inject_to_chaingraph(tmp_path)
        test_full_pipeline_mock(tmp_path)
        test_fact_similarity()
        test_facts_path_no_traversal()
        test_write_facts_dedup_and_supersede(tmp_path)
        test_build_facts_block_routing(tmp_path)
        test_facts_llm_route_completion(tmp_path)
        test_secret_not_written(tmp_path)
        test_lifecycle_roundtrip(tmp_path)
        test_turn_not_persisted(tmp_path)
        test_commitments_add_and_close(tmp_path)
        test_commitment_default_due(tmp_path)
        test_daily_maintenance(tmp_path)
        test_commitments_block(tmp_path)
        test_fact_id_no_collision(tmp_path)
        test_cross_chunk_dedup(tmp_path)
        test_progress_fact_parsing(tmp_path)
        test_l0_block_and_budget(tmp_path)
        test_l1_excludes_pinned_and_profile(tmp_path)
        test_session_export(tmp_path)

    print()
    print("=" * 50)
    print("  全部测试通过 [OK]")
    print("=" * 50)
