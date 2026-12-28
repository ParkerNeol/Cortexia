"""
cortexia_health.py — 知识库健康检查引擎（7 阶段审计）

实现 Karpathy 自进化知识库模板中的月度健康检查概念。
运行 7 阶段审计，产出体检报告到 元笔记/知识库体检/。
"""

import json
import re
import threading
import time
from datetime import date, datetime
from pathlib import Path
from typing import Optional


# 需要外部调用 call_llm_with_failover 和 resolve_wikilink
# 这些在 cortexia-ai.py 和 cortexia_graph.py 中定义，通过参数传入


# 体检扫描时跳过的大目录（node_modules 等第三方内容不属于知识库）
_SKIP_PARTS = {"元笔记", "待处理", "已处理", "node_modules", ".git", "opencode-dev"}


def _iter_vault_md(vault: Path):
    """遍历 vault 下的 Markdown，跳过第三方/非知识目录。"""
    for f in sorted(Path(vault).rglob("*.md")):
        if _SKIP_PARTS & set(f.parts):
            continue
        yield f


class HealthCheck:
    """知识库健康检查引擎，运行 7 阶段审计。"""

    def __init__(self, vault_dir: Path, llm_func=None):
        """
        Args:
            vault_dir: Obsidian vault 根目录
            llm_func: callable(system_prompt, user_prompt) -> str，LLM 调用函数
        """
        self.vault = Path(vault_dir)
        self.llm = llm_func
        self.report_lines: list[str] = []
        self.issues: dict[str, int] = {}  # 各阶段问题计数
        self._dot_stop = False

    # ------------------------------------------------------------------
    # 进度指示器（运行时每秒输出一个 . 不换行）
    # ------------------------------------------------------------------

    def _start_dots(self) -> None:
        """启动后台线程，每秒打印一个点表示正在工作。"""
        self._dot_stop = False
        def _dotter():
            while not self._dot_stop:
                print(".", end="", flush=True)
                time.sleep(1)
        t = threading.Thread(target=_dotter, daemon=True)
        t.start()

    def _stop_dots(self) -> None:
        self._dot_stop = True
        time.sleep(0.05)  # 确保线程退出后再换行

    # ------------------------------------------------------------------
    # 报告生成
    # ------------------------------------------------------------------

    def _add(self, text: str) -> None:
        self.report_lines.append(text)

    def _count(self, stage: str, n: int) -> None:
        self.issues[stage] = self.issues.get(stage, 0) + n

    def run_all(self) -> str:
        """运行全部 7 阶段审计，返回完整报告。"""
        today = date.today().strftime("%Y-%m-%d")
        self._add(f"# 知识库体检 {today}")
        self._add(f"> 自动生成 | 以下分析基于 vault 实际文件内容\n")

        # 概况
        kb_count = len(list(self.vault.glob("知识/**/*.md")))
        exp_count = sum(
            1 for f in self.vault.glob("知识/**/*.md")
            if re.search(r"^type:\s*经验\s*$", f.read_text(encoding="utf-8", errors="ignore")[:500], re.M)
        )
        pending_count = len(list(self.vault.glob("待处理/*")))
        self._add("## [DATA] 概况")
        self._add(f"- 知识笔记: {kb_count} 篇")
        self._add(f"- 经验笔记: {exp_count} 篇")
        self._add(f"- 待处理文件: {pending_count} 个\n")

        self.run_cloud_status()
        print("  体检中", end="", flush=True)
        self._start_dots()
        self.run_contradictions()
        self.run_broken_links()
        self.run_missing_sources()
        self.run_coverage_gaps()
        self.run_expired_content()
        self.run_unprocessed_raw()
        self.run_suggest_topics()
        self._stop_dots()
        print()

        # 整体健康度
        self._add("## [OK] 整体健康度")
        total_issues = sum(self.issues.values())
        if total_issues == 0:
            verdict = "[WARN] 良好 — 知识库状态健康"
        elif total_issues <= 5:
            verdict = "[NOTE] 需维护 — 少量问题可快速修复"
        else:
            verdict = "[FAIL] 待修复 — 建议安排时间处理"
        self._add(f"- 总问题数: {total_issues}")
        self._add(f"- 健康度: {verdict}")

        worst_stage = max(self.issues, key=self.issues.get) if self.issues else ""
        if worst_stage:
            self._add(f"- 最需优先处理: {worst_stage} ({self.issues[worst_stage]} 项)")

        return "\n".join(self.report_lines)

    # ------------------------------------------------------------------
    # 阶段①：矛盾检测
    # ------------------------------------------------------------------

    def run_cloud_status(self) -> None:
        """体检报告中加入链图状态仪表盘（取代旧云团）。"""
        self._add("## [CHAIN] 链图状态")
        try:
            from cortexia_chain import ChainGraph
            cg = ChainGraph()
            s = cg.stats()
        except Exception:
            self._add("- 无法加载链图数据\n")
            return

        if s["heads_count"] == 0 and s["tails_count"] == 0:
            self._add("- 无链图项目\n")
            return

        top_heads = ", ".join(h["keyword"] for h in ChainGraph().get_top_heads(5))
        top_tails = ", ".join(t["title"][:20] for t in ChainGraph().get_top_tails(5))

        self._add(f"- 链首（关键词）: {s['heads_count']}")
        self._add(f"- 链尾（项目）:   {s['tails_count']}")
        self._add(f"- 边:             {s['edges_count']}")
        self._add(f"- 引力边:         {s['gravity_edges']}")
        self._add(f"- 脉线:           {s['pulse_lines']}")
        self._add(f"- 热门关键词:     {top_heads}")
        self._add(f"- 热门项目:       {top_tails}")
        self._add("")

    def run_contradictions(self) -> None:
        """检测同领域知识/经验笔记间的潜在矛盾。"""
        self._add("## ① 矛盾检测")
        contradictions = []

        # 按领域分组扫描笔记标题 + 摘要
        domain_map: dict[str, list[dict]] = {}
        for md_file in _iter_vault_md(self.vault):
            if "元笔记" in md_file.parts or "待处理" in md_file.parts or "已处理" in md_file.parts:
                continue
            try:
                if md_file.stat().st_size == 0:
                    continue
            except OSError:
                continue
            try:
                text = md_file.read_text(encoding="utf-8", errors="ignore")[:500]
                # 提取 domain 字段
                domain_match = re.search(r"domain:\s*\[([^\]]+)\]", text)
                domain_str = domain_match.group(1) if domain_match else "未分类"
                for d in [x.strip() for x in domain_str.split(",") if x.strip()]:
                    domain_map.setdefault(d, []).append({
                        "path": str(md_file.relative_to(self.vault)),
                        "title": md_file.stem,
                        "text": text[:300],
                    })
            except Exception:
                continue

        # 矛盾检测：只检 top-12 领域，每批合并多个领域减少 LLM 调用
        contradictory_pairs = []
        if self.llm:
            domains_with_notes = [(d, notes) for d, notes in domain_map.items() if len(notes) >= 3]
            domains_with_notes.sort(key=lambda x: -len(x[1]))  # 笔记多的优先
            top_domains = domains_with_notes[:12]

            # 每批 3 个领域合并一次 LLM 调用
            for batch_start in range(0, len(top_domains), 3):
                batch = top_domains[batch_start:batch_start + 3]
                batch_prompt_parts = []
                for domain, notes in batch:
                    sample = notes[:5]
                    note_texts = "\n\n".join(
                        f"--- {n['title']} ---\n{n['text'][:500]}" for n in sample
                    )
                    batch_prompt_parts.append(
                        f"【领域：{domain}】\n{note_texts}\n"
                    )
                prompt = (
                    "以下多个领域各有若干笔记。逐个领域判断其中是否有事实/数字/结论层面的矛盾。\n"
                    "输出格式：\n"
                    "【领域A】\n- 无矛盾\n"
                    "【领域B】\n- 笔记「X」↔ 笔记「Y」：矛盾描述\n"
                    "【领域C】\n- 无矛盾\n\n"
                    + "\n---\n".join(batch_prompt_parts)
                )
                result = self.llm("你是一位严谨的知识审计员。只输出事实矛盾，不编造。", prompt)
                if result:
                    for line in result.strip().split("\n"):
                        line = line.strip()
                        if line and ("↔" in line or "矛盾" in line):
                            contradictory_pairs.append(line)

        if contradictory_pairs:
            for pair in contradictory_pairs:
                self._add(f"- [WARN] {pair}")
            self._count("矛盾", len(contradictory_pairs))
        else:
            self._add("- [OK] 未发现明显矛盾")

        self._add("")

    # ------------------------------------------------------------------
    # 阶段②：断链/孤儿检测
    # ------------------------------------------------------------------

    def run_broken_links(self, resolve_fn=None) -> None:
        """检测断链 [[链接]] 和孤儿页面（无入链）。"""
        self._add("## ② 断链 / 孤儿页面")

        all_md = list(_iter_vault_md(self.vault))
        all_stems = {}
        for f in all_md:
            rel = f.relative_to(self.vault)
            stem = f.stem
            all_stems[stem] = str(rel)
            # Also map the path without extension as a wikilink target
            parts = list(rel.parts[:-1]) + [stem]
            all_stems["/".join(parts)] = str(rel)

        broken_links = []
        all_outgoing_links: dict[str, list[str]] = {}  # page → links going out
        all_incoming_links: dict[str, list[str]] = {}  # page → links coming in

        for md_file in all_md:
            if "元笔记" in md_file.parts or "待处理" in md_file.parts or "Cortexia理论" in md_file.parts or "会话记忆" in md_file.parts or "第三方会话记录" in md_file.parts:
                continue
            try:
                text = md_file.read_text(encoding="utf-8", errors="ignore")
            except Exception:
                continue
            rel_path = str(md_file.relative_to(self.vault))
            links = re.findall(r'\[\[([^\]]+?)(?:\|([^\]]+))?\]\]', text)
            outgoing = []
            for link, _ in links:
                target = link.strip()
                if target.startswith("tp.") or not target:
                    continue
                outgoing.append(target)
                # Check if target resolves (either by stem or full path)
                resolved = False
                if target in all_stems:
                    resolved = True
                # Try matching the last segment (Obsidian-style)
                target_stem = target.split("/")[-1]
                if target_stem in all_stems:
                    resolved = True
                if not resolved:
                    broken_links.append((rel_path, target))
            all_outgoing_links[rel_path] = outgoing

        # Compute incoming links
        for page, outgoing in all_outgoing_links.items():
            for target in outgoing:
                target_stem = target.split("/")[-1]
                # Find which page this target refers to
                if target in all_stems:
                    target_page = all_stems[target]
                elif target_stem in all_stems:
                    target_page = all_stems[target_stem]
                else:
                    continue
                all_incoming_links.setdefault(target_page, []).append(page)

        # Orphan pages (have no incoming links from other pages)
        orphan_pages = []
        for md_file in all_md:
            if "元笔记" in md_file.parts or "待处理" in md_file.parts or "已处理" in md_file.parts or "Cortexia理论" in md_file.parts or "会话记忆" in md_file.parts or "第三方会话记录" in md_file.parts:
                continue
            if md_file.name == "index.md":
                continue
            rel_path = str(md_file.relative_to(self.vault))
            # If no one links to this page, it's an orphan
            if rel_path not in all_incoming_links or not all_incoming_links[rel_path]:
                # But check if it has outgoing links (meaning it's not a total isolate)
                if all_outgoing_links.get(rel_path):
                    orphan_pages.append(rel_path)

        if broken_links:
            for path, link in broken_links[:15]:
                self._add(f"- [LINK] 断链: {path} → [[{link}]]")
            if len(broken_links) > 15:
                self._add(f"  ... 以及 {len(broken_links) - 15} 条更多")
            self._count("断链", len(broken_links))
        else:
            self._add("- [OK] 无断链")

        if orphan_pages:
            for p in orphan_pages[:10]:
                self._add(f"- [ORPHAN] 孤儿页面: {p}（无其他笔记链接到它）")
            if len(orphan_pages) > 10:
                self._add(f"  ... 以及 {len(orphan_pages) - 10} 个更多")
            self._count("孤儿", len(orphan_pages))
        else:
            self._add("- [OK] 无孤儿页面")

        self._add("")

    # ------------------------------------------------------------------
    # 阶段③：来源缺失检测
    # ------------------------------------------------------------------

    def run_missing_sources(self) -> None:
        """检测知识/经验笔记中缺少来源标注的条目。"""
        self._add("## ③ 来源缺失")

        missing = []
        for md_file in _iter_vault_md(self.vault):
            if "元笔记" in md_file.parts or "待处理" in md_file.parts or "已处理" in md_file.parts:
                continue
            try:
                text = md_file.read_text(encoding="utf-8", errors="ignore")
            except Exception:
                continue
            # Check frontmatter for source field
            source_match = re.search(r"source:\s*", text)
            has_unknown_source = re.search(r'source:\s*"[^"]*未核实[^"]*"', text) or \
                                 re.search(r"source:\s*“[^”]*未核实[^”]*”", text) or \
                                 re.search(r"source:\s*\[未核实\]", text) or \
                                 re.search(r"source:\s*\-", text)
            if source_match and has_unknown_source:
                rel = md_file.relative_to(self.vault)
                missing.append(str(rel))

        if missing:
            for m in missing[:10]:
                self._add(f"- [SRC] 缺来源: {m}")
            if len(missing) > 10:
                self._add(f"  ... 以及 {len(missing) - 10} 篇更多")
            self._count("缺来源", len(missing))
        else:
            self._add("- [OK] 未发现明显缺来源")
        self._add("")

    # ------------------------------------------------------------------
    # 阶段④：覆盖缺口检测
    # ------------------------------------------------------------------

    def run_coverage_gaps(self) -> None:
        """检测待处理/中的文件是否有未被 知识/ 覆盖的主题。"""
        self._add("## ④ 覆盖缺口")

        pending_dir = self.vault / "待处理"
        knowledge_dir = self.vault / "知识"
        if not pending_dir.exists():
            self._add("- 待处理目录不存在，跳过\n")
            return

        pending_files = list(pending_dir.iterdir())
        if not pending_files:
            self._add("- 待处理目录为空，无覆盖缺口\n")
            return

        if not self.llm:
            self._add("- 跳过（需要 LLM 分析）\n")
            return

        # 用 LLM 比较待处理文件主题和知识目录覆盖情况
        pending_names = [f.name for f in pending_files if f.is_file()]
        knowledge_dirs = [d.name for d in knowledge_dir.iterdir() if d.is_dir()] if knowledge_dir.exists() else []

        prompt = (
            f"待处理文件（{len(pending_names)} 个）：\n"
            + "\n".join(f"- {n}" for n in pending_names[:20])
            + "\n\n"
            f"现有知识领域：\n"
            + "\n".join(f"- {d}" for d in knowledge_dirs)
            + "\n\n"
            "请分析：哪些待处理文件的核心主题已被现有知识覆盖，哪些是新的需要补充的领域？"
            "如果有未覆盖的新主题，列出文件名和主题。如果没有，输出：全已覆盖"
        )
        result = self.llm("你是一位知识库覆盖分析专家。只依据给出的信息分析。", prompt)

        if result and "全已覆盖" not in result:
            self._add(f"- 分析结果：\n{result.strip()}")
            # 简单计数缺口行数
            gap_lines = [l for l in result.split("\n") if l.strip() and "待处理" in l or "缺口" in l or "新" in l]
            self._count("覆盖缺口", max(len(gap_lines), 1))
        else:
            self._add("- [OK] 待处理内容已被知识库覆盖")
        self._add("")

    # ------------------------------------------------------------------
    # 阶段⑤：过期内容检测
    # ------------------------------------------------------------------

    def run_expired_content(self) -> None:
        """检测超过 90 天未更新的知识/经验笔记。"""
        self._add("## ⑤ 过期内容（>90 天无更新）")
        today = date.today()
        expired = []

        for md_file in _iter_vault_md(self.vault):
            if "元笔记" in md_file.parts or "待处理" in md_file.parts or "已处理" in md_file.parts:
                continue
            try:
                text = md_file.read_text(encoding="utf-8", errors="ignore")
            except Exception:
                continue

            # 尝试从文件名提取日期 (YYYY-MM-DD-title)
            file_date = None
            name_match = re.match(r"(\d{4}-\d{2}-\d{2})", md_file.stem)
            if name_match:
                try:
                    file_date = datetime.strptime(name_match.group(1), "%Y-%m-%d").date()
                except ValueError:
                    pass

            # 尝试从 frontmatter 提取 last_reviewed 或 date
            if not file_date:
                lr = re.search(r"last_reviewed:\s*(\d{4}-\d{2}-\d{2})", text)
                if lr:
                    try:
                        file_date = datetime.strptime(lr.group(1), "%Y-%m-%d").date()
                    except ValueError:
                        pass
            if not file_date:
                fm_date = re.search(r"date:\s*(\d{4}-\d{2}-\d{2})", text)
                if fm_date:
                    try:
                        file_date = datetime.strptime(fm_date.group(1), "%Y-%m-%d").date()
                    except ValueError:
                        pass

            if file_date:
                days_old = (today - file_date).days
                if days_old > 90:
                    rel = md_file.relative_to(self.vault)
                    expired.append((str(rel), days_old))

        expired.sort(key=lambda x: -x[1])  # 最老的在前
        if expired:
            for path, days in expired[:10]:
                self._add(f"- [TIME] {path}（{days} 天未更新）")
            if len(expired) > 10:
                self._add(f"  ... 以及 {len(expired) - 10} 篇更多")
            self._count("过期", len(expired))
        else:
            self._add("- [OK] 无过期内容")
        self._add("")

    # ------------------------------------------------------------------
    # 阶段⑥：未处理 raw 统计
    # ------------------------------------------------------------------

    def run_unprocessed_raw(self) -> None:
        """列出 待处理/ 中尚未摄入的文件。"""
        self._add("## ⑥ 未处理 raw 文件")
        pending_dir = self.vault / "待处理"
        if not pending_dir.exists():
            self._add("- 待处理目录不存在\n")
            return

        pending_files = sorted(pending_dir.iterdir())
        if not pending_files:
            self._add("- 无待处理文件\n")
            return

        for f in pending_files[:15]:
            size = f.stat().st_size if f.is_file() else 0
            self._add(f"- [FILE] {f.name}（{size} bytes）")
        if len(pending_files) > 15:
            self._add(f"  ... 以及 {len(pending_files) - 15} 个文件")
        self._count("未处理raw", len(pending_files))
        self._add("")

    # ------------------------------------------------------------------
    # 阶段⑦：建议新主题
    # ------------------------------------------------------------------

    def run_suggest_topics(self) -> None:
        """基于现有知识库，建议 3 个值得补充的新主题。"""
        self._add("## ⑦ 建议新主题")
        if not self.llm:
            self._add("- 跳过（需要 LLM 分析）\n")
            return

        # 收集已有知识领域
        knowledge_dirs = set()
        for md_file in self.vault.rglob("知识/**/*.md"):
            parts = md_file.relative_to(self.vault).parts
            if len(parts) >= 2:
                knowledge_dirs.add(parts[1])

        # 收集已有经验领域
        exp_dirs = set()
        for md_file in self.vault.rglob("知识/**/*.md"):
            parts = md_file.relative_to(self.vault).parts
            if len(parts) >= 2:
                exp_dirs.add(parts[1])

        all_domains = knowledge_dirs | exp_dirs
        domain_text = "\n".join(f"- {d}" for d in sorted(all_domains))

        prompt = (
            f"以下是当前知识库覆盖的领域：\n{domain_text}\n\n"
            f"请基于这些领域，推荐 3 个有价值的、与现有知识互补但尚未覆盖的新主题。\n"
            f"每个新主题需给出：主题名、一句话理由、可能的来源类型（如书籍/论文/实践）"
        )
        result = self.llm("你是一位知识架构师。推荐的 3 个新主题需有明确理由，宁缺毋滥。", prompt)
        if result:
            self._add(f"{result.strip()}")
            self._count("建议新主题", 3)
        else:
            self._add("- 无法生成建议（LLM 未返回有效结果）")
        self._add("")


# ------------------------------------------------------------------
# CLI 入口（被 cortexia-ai.py 调用，clog 和 llm_func 由调用者提供）
# ------------------------------------------------------------------

def format_tool_check(report: dict) -> str:
    """把 tool check 结果格式化成 health-check 里的一段摘要。"""
    v2 = report.get("v2", 0)
    total = report.get("total", 0)
    legacy = report.get("legacy", 0)
    problems = report.get("problems") or []
    warnings = report.get("warnings") or []
    head = (f"[工具校验] v2={v2}/{total} legacy={legacy} "
            f"problems={len(problems)} warnings={len(warnings)}")
    if not problems and not warnings and not legacy and report.get("ok", True):
        return head + " 通过"
    lines = [head]
    for item in problems[:10]:
        lines.append(f"  - 问题: {item if isinstance(item, str) else item.get('message', item)}")
    if legacy:
        tools = report.get("legacy_tools") or []
        sample = ", ".join(str(t) for t in tools[:10])
        lines.append(f"  - legacy 工具: {sample}{' ...' if len(tools) > 10 else ''}")
    for item in warnings[:10]:
        lines.append(f"  - 警告: {item if isinstance(item, str) else item.get('message', item)}")
    if len(problems) > 10:
        lines.append(f"  - ... 还有 {len(problems) - 10} 条问题")
    if len(warnings) > 10:
        lines.append(f"  - ... 还有 {len(warnings) - 10} 条警告")
    return "\n".join(lines)


def format_memory_usage(report: dict) -> str:
    """把记忆应用层统计格式化成 health-check 里的一段摘要。"""
    if not report:
        return "[记忆应用] 无数据"
    turns = report.get("turns", 0)
    tracked = report.get("memories_tracked", 0)
    sampled = report.get("memories_with_sample", 0)
    util = report.get("utilization", 0.0)
    contradicted = report.get("contradicted_total", 0)
    head = (f"[记忆应用] 轮次 {turns} / 记忆 {tracked}（可加权 {sampled}）/ "
            f"利用率 {util:.0%} / 被矛盾 {contradicted}")
    if not turns:
        return head + "（暂无使用记录）"
    return head


def format_llm_drift(report: dict) -> str:
    """把 LLM 供应商漂移监测状态格式化成 health-check 里的一段摘要。"""
    if not report:
        return "[接口验真] 无数据"
    try:
        import cortexia_llm_drift as _drift
        return _drift.format_status(report)
    except Exception as exc:  # noqa: BLE001
        return f"[接口验真] 读取失败: {exc}"


def format_experience_audit(report: dict) -> str:
    """把经验库体检结果格式化成 health-check 里的一段摘要。"""
    verdict = report.get("verdict", "?")
    scale = report.get("scale", {})
    findings = report.get("findings") or []
    head = (f"[经验库] {verdict}  失败 {scale.get('failures', 0)} / "
            f"签名 {scale.get('signatures', 0)} / 一次性 {scale.get('one_shot', 0)} / "
            f"问题 {len(findings)}")
    if not findings:
        return head + " ok"
    lines = [head]
    for item in findings[:10]:
        lines.append(f"  - [{item.get('level')}] {item.get('kind')} "
                     f"x{item.get('count')}: {item.get('action')}")
    return "\n".join(lines)


def cmd_health_check(
    args,
    vault_dir: Path,
    llm_func=None,
    clog=None,
) -> None:
    """cortexia-ai health-check 子命令入口。

    Args:
        args: argparse.Namespace
        vault_dir: Obsidian vault 根目录
        llm_func: 可选的 LLM 调用函数 (system_prompt, user_prompt) -> str，来自 cortexia-ai.py
        clog: 可选的 Changelog 实例
    """
    hc = HealthCheck(vault_dir, llm_func=llm_func)
    report = hc.run_all()

    # 保存报告
    today = date.today().strftime("%Y-%m-%d")
    out_dir = vault_dir / "元笔记" / "知识库体检"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_file = out_dir / f"health-check-{today}.md"
    out_file.write_text(report, encoding="utf-8")

    print(f"\n{'='*55}")
    print(f"  知识库体检完成")
    print(f"{'='*55}")
    print()
    print(report)
    print(f"\n[报告] 报告保存: {out_file}")

    # 技能静态校验：技能写错模型会照着错的做，顺手报出来
    try:
        from cortexia_skill_check import check_all, format_report
        skill_files, skill_issues = check_all()
        if skill_issues:
            print()
            print(format_report(skill_files, skill_issues))
    except Exception as exc:
        print(f"\n[技能校验] 跳过: {exc}")

    # 工具运行时静态校验（manifest / legacy / 写工具 verify）
    try:
        from cortexia_tool_runtime import check_tool_runtime
        print()
        print(format_tool_check(check_tool_runtime(strict=False)))
    except Exception as exc:
        print(f"\n[工具校验] 跳过: {exc}")

    # 经验库体检：垃圾签名 / 低质规则 / 误报缺口 / 信号扎堆
    try:
        from cortexia_experience import audit as _experience_audit
        print()
        print(format_experience_audit(_experience_audit(vault_dir)))
    except Exception as exc:
        print(f"\n[经验库] 跳过: {exc}")

    # 记忆应用层：利用率 / 被矛盾次数（Phase 0 观测）
    try:
        import cortexia_memory_usage as _mem_usage
        print()
        print(format_memory_usage(_mem_usage.stats()))
    except Exception as exc:
        print(f"\n[记忆应用] 跳过: {exc}")

    # 接口验真：LLM 供应商漂移监测状态（读状态文件，不打网络）
    try:
        import cortexia_llm_drift as _drift
        print()
        print(format_llm_drift(_drift.status(vault_dir)))
    except Exception as exc:
        print(f"\n[接口验真] 跳过: {exc}")

    # 写入 changelog
    try:
        from cortexia_changelog import Changelog
        clog = Changelog(vault_dir)
        total_issues = sum(hc.issues.values())
        clog.append("health-check", f"知识库体检完成，发现 {total_issues} 个问题")
    except Exception:
        pass


# ------------------------------------------------------------------
# fix-links: 自动修复断链
# ------------------------------------------------------------------

_LLM_LINKFIX_SYSTEM = """你是 Obsidian 断链修复器。下面有若干断链目标，每个目标给了一组候选笔记文件名。
为每个断链选出内容最相近的候选；没有合适的选 -1。只输出 JSON：

{"picks": {"断链编号": 候选编号或-1, ...}}

要求：按语义判断（"暂存区" 对应 "Git 暂存区"），不要只看字面；拿不准选 -1。
每个断链编号都要出现。只输出 JSON，不要解释。"""


def _llm_pick_links(items: list[dict]) -> dict[int, str]:
    """批量用 LLM 为断链挑选候选文件。

    items: [{"link": str, "candidates": [(rel_path, stem), ...]}]
    返回 {item 下标: rel_path}。未启用/失败返回空 dict。
    """
    if not items:
        return {}
    try:
        import cortexia_llm_ops as llm_ops

        if not llm_ops.enabled():
            return {}
    except Exception:
        return {}

    result: dict[int, str] = {}
    chunk_size = 20
    for start in range(0, len(items), chunk_size):
        chunk = items[start:start + chunk_size]
        payload = [
            {
                "id": local,
                "link": it["link"],
                "candidates": [
                    {"id": j, "title": cand[1]}
                    for j, cand in enumerate(it["candidates"])
                ],
            }
            for local, it in enumerate(chunk)
        ]
        data = llm_ops.call_operation_json(
            "health.linkfix", _LLM_LINKFIX_SYSTEM,
            json.dumps({"items": payload}, ensure_ascii=False),
        )
        if not isinstance(data, dict):
            continue
        picks = data.get("picks")
        if not isinstance(picks, dict):
            continue
        for raw_i, raw_cid in picks.items():
            try:
                local = int(raw_i)
                cid = int(raw_cid)
            except (TypeError, ValueError):
                continue
            if 0 <= local < len(chunk) and 0 <= cid < len(chunk[local]["candidates"]):
                result[start + local] = chunk[local]["candidates"][cid][0]
    return result


def cmd_fix_links(vault_dir: Path, dry_run: bool = False, clog=None) -> None:
    """自动修复断链 [[wikilink]]。

    三种策略:
    1. 精确匹配 — 目标文件名和链接名完全一致
    2. 模糊匹配 — 用 difflib 找最接近的现有文件（>0.75 相似度）
    3. 存根笔记 — 对高频出现(≥3次)但仍未匹配的概念创建 stub

    Args:
        vault_dir: Obsidian vault 根目录
        dry_run: 仅预览，不实际修改
        clog: 可选的 Changelog 实例
    """
    from difflib import SequenceMatcher as _SeqMatcher
    from collections import Counter

    vault = Path(vault_dir)
    skip_dirs = {"元笔记", "待处理", "已处理", "Cortexia理论", "会话记忆", "第三方会话记录"}

    # 1. 收集所有 .md 文件的规范化名称
    all_md = list(_iter_vault_md(vault))
    file_stems: dict[str, str] = {}       # stem → 相对路径
    for f in all_md:
        if skip_dirs & set(f.parts):
            continue
        if f.name == "index.md":
            continue
        rel = str(f.relative_to(vault))
        stem = f.stem
        file_stems[stem] = rel            # 原始 stem
        # 去空格/下划线的规范形
        norm = re.sub(r'[\s_\-（）()]+', '', stem)
        # 只在没有原始冲突时记录规范形
        key = f"__norm__{norm.lower()}"
        if key not in file_stems:
            file_stems[key] = rel

    # 2. 扫描所有断链
    broken_links: list[tuple[str, str]] = []   # (源文件, 目标链接)
    link_freq: Counter = Counter()              # 目标链接 → 出现次数

    for md_file in all_md:
        if skip_dirs & set(md_file.parts):
            continue
        try:
            text = md_file.read_text(encoding="utf-8", errors="ignore")
        except Exception:
            continue
        rel_path = str(md_file.relative_to(vault))
        links = re.findall(r'\[\[([^\]]+?)(?:\|([^\]]+))?\]\]', text)
        for link, alias in links:
            target = link.strip()
            if not target or target.startswith("tp."):
                continue
            # 检查是否已解析
            target_stem = target.split("/")[-1]
            if target in file_stems or target_stem in file_stems:
                continue
            broken_links.append((rel_path, target))
            link_freq[target] += 1

    if not broken_links:
        print("\n  无断链需要修复 ✓")
        return

    # 3. 构建文件名的"完整概念名"索引（去日期前缀、清空标点）
    #    文件名如 2026-06-19-PN结反向特性.md → 完整概念名 "pn结反向特性"
    #    只匹配完整概念名，不拆分片段（避免 "git" 误配 "git的哈希值"）
    concept_full: list[tuple[str, str, str]] = []  # [(norm, stem, rel_path)]
    for stem, rel_path in file_stems.items():
        if stem.startswith("__norm__"):
            continue
        bare = re.sub(r'^\d{4}-\d{2}-\d{2}-', '', stem)
        norm = re.sub(r'[\s_\-（）()#+.]', '', bare).lower()
        concept_full.append((norm, stem, rel_path))
        # 再补一个去日期 + 去最长关键字的版本（"pn结反向特性" → "pn结"）
        # 规则：如果概念名尾部有 2-4 字修饰，尝试截短
        short = re.sub(r'(特性|原理|定义|详解|方法|用法|区别|比较|机制|关系|结构|性质|规则|方式|基础|概述|概念)$', '', norm)
        if short and short != norm and len(short) >= 2:
            concept_full.append((short, stem, rel_path))

    link_fixes: list[tuple[str, str, str, str]] = []  # (src, old_target, new_target, method)
    no_match: list[tuple[str, int]] = []               # (target, count)
    llm_pending: list[tuple[str, str, list]] = []      # (src, target, [(score, stem, rel_path)...])

    def _ratio(a: str, b: str) -> float:
        return _SeqMatcher(None, a.lower(), b.lower()).ratio()

    for src, target in set((s, t) for s, t in broken_links):
        target_stem = target.split("/")[-1]
        target_norm = re.sub(r'[\s_\-（）()#+.]', '', target_stem).lower()

        # 3a. 精确匹配文件 stem
        if target_stem in file_stems:
            link_fixes.append((src, target, file_stems[target_stem], "exact"))
            continue

        # 3b. 完整概念名精确匹配
        matched = False
        for norm, stem, rel_path in concept_full:
            if target_norm == norm:
                link_fixes.append((src, target, rel_path, "concept"))
                matched = True
                break
        if matched:
            continue

        # 3c. 子串匹配：target 包含在完整概念名中（如 "暂存区" → "gitindex暂存区"）
        sub_matches = []
        for norm, stem, rel_path in concept_full:
            if len(target_norm) >= 2 and target_norm in norm:
                sub_matches.append((len(norm), rel_path))
        if sub_matches:
            # 选最短的完整概念名（最聚焦的匹配）
            sub_matches.sort(key=lambda x: x[0])
            link_fixes.append((src, target, sub_matches[0][1], "substr"))
            continue

        # 3d. 模糊候选：交给 LLM 选（拿不到再按旧阈值兜底）
        cands = []
        for norm, stem, rel_path in concept_full:
            score = _ratio(target_norm, norm)
            if score >= 0.4:
                cands.append((score, stem, rel_path))
        if cands:
            cands.sort(reverse=True)
            llm_pending.append((src, target, cands[:6]))

    # 3e. LLM 批量挑选；失败则按旧的 0.65 阈值兜底
    if llm_pending:
        items = [
            {"link": target, "candidates": [(c[2], c[1]) for c in cands]}
            for _src, target, cands in llm_pending
        ]
        picks = _llm_pick_links(items)
        for i, (src, target, cands) in enumerate(llm_pending):
            chosen = picks.get(i)
            if chosen:
                link_fixes.append((src, target, chosen, "llm"))
            elif cands and cands[0][0] >= 0.65:
                link_fixes.append(
                    (src, target, cands[0][2], f"fuzzy({cands[0][0]:.2f})")
                )

    # 4. 统计未匹配
    fixed_targets = {t for _, t, _, _ in link_fixes}
    for target, count in link_freq.most_common():
        if target not in fixed_targets:
            no_match.append((target, count))

    # 5. 执行修复
    if dry_run:
        print(f"\n  {'='*45}")
        print(f"  断链修复预览 (dry-run)")
        print(f"  {'='*45}")
        print(f"  总计断链: {len(broken_links)} 条")
        print(f"  可自动修复: {len(link_fixes)} 条")
        print(f"  无法匹配: {len(no_match)} 个目标")
        print()
        if link_fixes:
            print(f"  --- 将修复 ({len(link_fixes)} 条) ---")
            for src, old, new, method in sorted(link_fixes, key=lambda x: x[0])[:30]:
                print(f"    {src}")
                print(f"      [[{old}]] → [[{Path(new).stem}]]  ({method})")
            if len(link_fixes) > 30:
                print(f"    ... 以及 {len(link_fixes) - 30} 条")
        if no_match:
            print(f"\n  --- 将创建存根 ({len(no_match)} 个目标) ---")
            for target, count in no_match[:15]:
                print(f"    [[{target}]]  ({count} 次引用)")
            if len(no_match) > 15:
                print(f"    ... 以及 {len(no_match) - 15} 个")
        return

    # 实际修复
    fixed_count = 0
    for src, old_target, new_target, method in link_fixes:
        full_path = vault / src
        if not full_path.exists():
            continue
        try:
            content = full_path.read_text(encoding="utf-8")
            # 替换 [[old_target]] 或 [[old_target|alias]]
            pattern = r'\[\[\s*' + re.escape(old_target) + r'\s*(?:\|([^\]]+))?\]\]'
            def _replace(m):
                # Obsidian 兼容链接：[[文件名]]，不要路径、不要 .md
                link_stem = Path(new_target).stem
                return f"[[{link_stem}]]" if not m.group(1) else f"[[{link_stem}|{m.group(1)}]]"
            new_content = re.sub(pattern, _replace, content)
            if new_content != content:
                full_path.write_text(new_content, encoding="utf-8")
                fixed_count += 1
        except Exception as e:
            print(f"  [ERR] {src} → [[{old_target}]]: {e}")

    # 6. 为高频未匹配创建存根
    STUB_TEMPLATE = """---
type: 知识
status: 存根
confidence: 0.1
source: [待补充]
---

> 🪴 存根笔记 — 此页面由 `fix-links` 自动创建，链接指向此概念但笔记尚未撰写。

**待补充内容：** 定义、关键点、示例、与其他笔记的关联。
"""
    stub_dir = vault / "知识" / "待补充概念"
    stub_dir.mkdir(parents=True, exist_ok=True)

    stub_count = 0
    # 对所有未匹配的概念创建存根（路径式链接跳过）
    for target, count in no_match:
        # 跳过看起来像路径的（含 / ）
        if "/" in target:
            continue
        safe_name = re.sub(r'[<>:"/\\|?*]', '_', target)
        stub_path = stub_dir / f"{safe_name}.md"
        if not stub_path.exists():
            try:
                # 用目标名派生文件名：中文前缀保持可读
                final_stem = re.sub(r'[\s_\-（）()]+', '', target)[:60]
                stub_path = stub_dir / f"{final_stem}.md"
                if not stub_path.exists():
                    stub_path.write_text(STUB_TEMPLATE, encoding="utf-8")
                    stub_count += 1
                    # 再试一次精确匹配
                    file_stems[target] = str(stub_path.relative_to(vault))
            except Exception as e:
                print(f"  [ERR] 创建存根 [[{target}]]: {e}")

    # 报告
    print(f"\n  {'='*45}")
    print(f"  断链修复完成")
    print(f"  {'='*45}")
    print(f"  扫描文件: {len(all_md)} 篇")
    print(f"  发现断链: {len(broken_links)} 条")
    print(f"  已修复:   {fixed_count} 条")
    print(f"  创建存根: {stub_count} 篇 (→ 知识/待补充概念/)")
    print(f"  未处理:   {len(no_match) - stub_count} 个 (低频或路径式链接)")

    # Changelog
    try:
        from cortexia_changelog import Changelog
        _clog = clog or Changelog(vault_dir)
        _clog.append("fix-links", f"自动修复 {fixed_count} 条断链, 创建 {stub_count} 篇存根笔记")
    except Exception:
        pass
