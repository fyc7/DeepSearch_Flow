# -*- coding: utf-8 -*-
"""DeepSearch_Flow 核心 LangGraph 主图（v0.4.0）：
- 硬约束（hard_constraints）与待验猜测（hypotheses）彻底分离（方案 B）：
  * hard_constraints 只忠实摘自原题字面表述，始终只读，严禁篡改或窄化
  * hypotheses 允许模型先给少量猜测加速破局，但默认全部标为 pending；核验前严禁作为下游前提
- 去掉“质疑/临时简报副本”机制，改为轻量 `verify_hypothesis` 核验工具：
  * 核验调用**不计入 subagent_runs，也不占 SubagentLimit 并发配额**，可与 task() 并行执行
  * 核验结果：verified（升格事实，附 [C#]）/ discarded（作废换方向）/ pending（缺证或源报错）
- 保留：解耦未证实前提（双向独立枚举再对撞）与代码级「证据链完备性门禁」
"""
from __future__ import annotations

import asyncio
import json
import re
import time
from typing import Any, Literal, Optional, TypedDict

from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
    messages_from_dict,
    messages_to_dict,
)
from langchain_core.tools import tool
from langgraph.graph import END, START, StateGraph

from .config import FlowConfig, extract_token_usage
from .events import TraceEmitter
from .middlewares import (
    BudgetGuard,
    enforce_subagent_limit,
    maybe_summarize_messages,
    repair_dangling_tool_calls,
)
from .schemas import ConstraintCheck, HypothesisItem, ResearchBrief, SubagentResult, TokenTotals
from .skills import SkillRegistry
from .subagents import run_subagent, verify_hypothesis_item
from .tools.citations import CitationRegistry
from .workspace import RunWorkspace


class FlowState(TypedDict, total=False):
    question: str
    brief: dict[str, Any]
    hypotheses: list[dict[str, Any]]
    rejected_clues: list[dict[str, Any]]
    messages: list[BaseMessage]
    summary_text: str
    known_aliases: dict[str, list[str]]
    subagent_results: list[dict[str, Any]]
    final_answer: str
    rationale: str
    citation_ids: list[str]
    constraint_checklist: list[dict[str, Any]]
    chain_complete: bool
    done: bool
    budget_reason: str
    lead_round: int
    revision_log: list[dict[str, Any]]
    mentor_reviews: list[dict[str, Any]]
    mentor_guidance: str
    mentor_drift_streak: int
    mentor_last_status: str


SHARED_RUBRIC_RULES = """统一选猜与方向决策标尺（Shared Rubric · 几何平均得分 = (confidence × scope_reduction × verifiability)^(1/3)）：
- `mapped_constraint` / `anchor_constraint`：锚定哪条尚未证实、最具区分度的只读硬约束；
- `confidence`（1~5）：把握度——有没有原文线索或强依据（绝不凭空瞎猜）；
- `scope_reduction`（1~5）：消元力——验证这一次能排除多大范围（候选最小/最易枚举端优先）；
- `verifiability`（1~5）：可验证性——有没有明确可搜锚点（年份、专名、否定反查词）；
- 正交与原子性：每次只推进 **1 个最小原子事实**，且与已选/已降级/已排除方向尽量不重合。"""

BRIEF_PROMPT = """你是资深多跳信息检索架构师。请在开查前把原题拆成两部分，**严禁把自己的猜测混进硬约束里**：

1. `hard_constraints`：**只读铁律**，必须忠实保留原题字面表述，绝不私自窄化或替换成某个特例名词。
2. `hypotheses`：**必须渐进式、原子化！** 严禁一次性把整条多跳链或多个约束全打包进一条猜想里。严格按下列统一标尺挑选 **最多 2 条得分最高且互不重合** 的待验猜测，默认标 `pending`：
""" + SHARED_RUBRIC_RULES + """

问题：{question}

严格只输出 JSON 对象（不要 markdown 代码块）：
{{
  "core_question": "一句话重述最终要找什么",
  "answer_format": "短客观答案格式要求",
  "hard_constraints": ["忠实于原题的硬约束1", "硬约束2"],
  "hypotheses": [
    {{"id": "H1", "claim": "高分原子方向1", "mapped_constraint": "对应硬约束", "suggested_query": "建议核验查询词", "confidence": 4, "scope_reduction": 4, "verifiability": 5, "score_reason": "简短打分依据"}},
    {{"id": "H2", "claim": "与H1正交不重合的高分原子方向2", "mapped_constraint": "对应硬约束", "suggested_query": "建议核验查询词", "confidence": 4, "scope_reduction": 4, "verifiability": 4, "score_reason": "简短打分依据"}}
  ],
  "plan_steps": ["2 条互补猜测核验 + 1 条避让猜测的盲区探索", "根据返回结果按同一标尺重新梳理下一轮 2+1"],
  "done_criteria": ["全部硬约束均有原文引用实证闭合"]
}}"""

LEAD_SYSTEM = """你是 DeepSearch_Flow 的 **Lead Agent（研究总控）**。
你的目标是用可核验的完整证据链找到**唯一短客观答案**。

核心工作原则（**2 + 1 信息增益节拍**）：
1. **始终忠实于 `hard_constraints`（只读铁律）**：`hypotheses` 只是**待验猜测**。在变成 `verified` 之前，严禁当成下游前提。
2. **每轮「最多 2 条渐进式原子猜测（轻量快查 `verify_hypothesis`）+ 1 条盲区探索（`explorer`）」**：
   - **猜想必须渐进式且高消元**：每条 `add_hypothesis` 只推进 **1 个最小原子事实**（例如先验“作品 A 的作者是甲”，绝不把“作者 + 所属机构 + 获奖年份 + 后续影响”全塞进同一句！），并按与外侧老师**同一把 3 维标尺**填写 `confidence / scope_reduction / verifiability`（1~5）与 `score_reason`：
     - 先梳理当前已知信息，优先挑几何平均分最高（`把握 × 消元 × 可验证`）且互不重合的最多 2 条待验猜测，调用 `verify_hypothesis(hypothesis_id, query="")`（**前 2 次轻量快查，无源报错仍未决时第 3 次自动升档为深度 `verifier`；不计入 `subagent` 并发上限；单轮代码上限 2 条**）；
   - 若有标注 `retry_priority=true` 或含 `rewrite_queries` 的 `pending` 猜测，优先纳入本轮核验；
   - **同时必派 1 个 `explorer` 子代理**（代码会自动把本轮正在核验的 2 条猜测作为「临时避让范围」传给它），优先从**最容易枚举的另一端独立硬约束**或剩余盲区反向突破，实现双向会师；
   - 等这一轮“2 验 + 1 探”全部返回后，根据新证据与 `rejected_clues` 重新梳理，按需 `add_hypothesis` 补充下一轮最多 2 条新猜测。
3. **两类专职子代理（调用 `task`，单轮最多并发 {max_conc} 个）**：
   - `explorer`：宽搜、枚举候选、收集跨语种/跨地区实证别名（解耦未证实前提，只传本端已证实的硬约束）。
   - `verifier`：也可直接派 `verifier` 独立核验强候选是否满足全部硬约束。
   - `context_mode`：默认 `"isolated"`；前序背景较复杂时用 `"snapshot"`。
4. **证据链完备性门禁（硬约束）**：
   - 注意 `source_errors`：若是搜索源报错导致 0 条，换词重试，不当作“不存在”。
   - 绝不再向子代理派发已出现在「已证伪死胡同清单」里的方向/关键词组合。
   - 调用 `submit_answer` 时**必须提供 `constraint_checklist`**，**1:1 原样完整列出下方只读 `hard_constraints` 的每一条**（严禁删减、合并或自行改写成更短的清单），逐条标明 `status="verified"` 及真实存在的 `citation_id`。
   - 任何约束未拿到直接原文实证（或引用 ID 无效）都会被代码硬拦截退回，严禁把不匹配的实体硬凑在一起！

{skill_index}

=== 只读硬约束（hard_constraints）===
{constraints_json}

=== 待验猜测表（hypotheses：仅 verified 可作事实前提；pending 可用 rewrite_queries 重试）===
{hypotheses_json}

=== 已证伪死胡同清单（rejected_clues：均已确凿冲突，禁止重复搜索）===
{rejected_json}

=== 阶段摘要（summary_text）===
{summary_text}

=== 已知实证别名 ===
{aliases_json}

=== 已登记引用索引 ===
{citation_index}{mentor_block}"""

MENTOR_WATCH_PROMPT = """你是站在系统外侧、冷静客观的**独立旁观老师（Mentor）**。你不亲自搜索网页，也不与执行者共享试错对话历史；你只依据下面这份干净的状态板做高维监控与动态账本修订。

原题：{question}
只读硬约束清单：
{constraints_json}

当前动态账本（待验 / 已确认 / 已搁置）：
{hypotheses_json}

已排除死胡同清单（rejected_clues）：
{rejected_json}

阶段压缩摘要：
{summary_text}

最近一轮工具/预算状态：第 {round_no} 轮，工具 {tool_calls}/{max_tools}
最近登记引用（含标题与短引句）：
{recent_citations}

你的 3 项职责：
1. **全局状态判断（`on_track`）**：
   - `"on_track"`：正在稳步推进未证实硬约束，有正常探索空间；
   - `"drifting"`：明显偏离原题主旨、陷入无关方向或错把弱证据当主链；
   - `"stalled"`：原地打转，连续搜相似方向但无实质新增实证；
   - `"ready_to_finish"`：全部核心硬约束基本已有直接原文支撑，可以准备收口。
2. **用与执行者「完全相同的决策标尺」给出下一轮高分切入点（`recommended_next`）**：
   因为你握有更全的历史失败、降级与死胡同信息，请按同一把尺子评估并给出最多 1～2 条结构化建议方向（没有需调整时可输出 `[]`）：
""" + SHARED_RUBRIC_RULES + """
   每条格式：`{{"claim": "单一最小原子方向", "anchor_constraint": "对应硬约束", "suggested_query": "具体检索词", "confidence": 4, "scope_reduction": 4, "verifiability": 5, "score_reason": "结合已有失败/排除史为何优于原路线"}}`；同时在 `guidance` 里用一句话浓缩方向建议。
3. **动态证据账本修订（`ledger_ops`，没有就输出 `[]`）**，严禁拍脑袋乱改，每项必须严格符合：
   - `{{"op": "merge", "target_ids": ["H1","H2"], "new_claim": "合并后简洁陈述", "reason": "为何合并"}}`（仅合并已 confirmed/verified 且实体一致的碎片）
   - `{{"op": "demote", "target_id": "H1", "reason": "怀疑推理跳步/主体错位/漏查否定条件的具体原因"}}`（把可疑伪确认退回待复核）
   - `{{"op": "replace", "target_id": "H1", "new_claim": "更准确的新陈述", "citation_ids": ["C2"], "reason": "新原文更直接推翻旧表述"}}`（**必须附真实 `citation_ids`**）
   - `{{"op": "rehabilitate", "pattern": "死胡同片段原词", "citation_ids": ["C3"], "reason": "新证据推翻了早先的误杀"}}`（**必须附真实 `citation_ids`**）

严格只输出 JSON（不要 markdown 代码块）：
{{"on_track": "on_track", "reason": "简短全局判断（≤100字）", "guidance": "", "recommended_next": [], "ledger_ops": []}}"""

MENTOR_ALIGN_PROMPT = """你是站在系统外侧的**独立终审老师**。请在不参考执行者试错辩解的情况下，冷静审查下面这份「待交卷答案」是否**真正回答了原题**、是否存在“伪确认”或推理跳步。

原题：{question}
期望答案格式：{answer_format}
只读硬约束清单：
{constraints_json}

待交卷答案：{final_answer}
待交卷推理：{rationale}
提交的逐条核对表：
{checklist_json}

可用真实引用原文（已按被引用 ID 精确全量回取）：
{citations_text}

严审 4 条（**只要发现任何一条缺口就放进 `issues` 并把 `aligned` 设为 `false`，绝不“嘴上说有问题、手下给通过”！**）：
1. **指代消解复述（必填 `target_entity`）**：先明确写出原题最后一句里的疑问词/代词（如“该/这/that/it”）究竟回指前文哪一个实体（不要混淆多个同名类别，例如两篇不同文章或两本不同刊物）！
2. **答问类型与目标对齐**：最终答案是否严格对应 `target_entity`？若答成背景事实、过程年份、错位实体或错误类别，必须判 `aligned: false`。
3. **伪确认与实体错位抽查**：有没有某条标 `verified` 的结论，实际上引用原文并没直接推出它（例如偷换主语、只证了一半、算错年代差）？
4. **否定/排除条件检查**：若原题包含“不与/排除/非/除……外”等限定，提交证据是否真实核查了排除条件，而不是把“没提到”当成“不存在”？

严格只输出 JSON（不要 markdown 代码块）：
{{"target_entity": "原题最终提问代词精确回指的实体说明", "aligned": true, "reason": "简短结论（≤120字）", "issues": [], "guidance": ""}}"""

FINALIZE_PROMPT = """当前搜索已收口（可能因预算熔断）。请严格基于已有真实证据给出总结，**严禁猜测编造或强行把不匹配的实体/约束凑成因果关系**！

问题：{question}
答案格式：{answer_format}
原题硬约束清单：{constraints_json}
猜测核验状态：{hypotheses_json}
阶段摘要：{summary_text}
子代理结果汇总：{subagent_summary}
可用引用清单：
{citations_text}

规则：
1) **原样逐条**填写 `constraint_checklist`，必须 1:1 完整覆盖上方「原题硬约束清单」的每一条（严禁删减、合并或改写）！只有能在上方引用清单中找到直接原文支撑的硬约束才能标 `"verified"` 并填入真实 `citation_id`；缺少直接证据的一律老实标 `"unverified"`，严禁硬凑！
2) `final_answer` 给出当前最符合已证实约束的极简短答案（若证据严重不足可留空）。
3) `rationale` 明确分开说明“已证实的部分”与“尚未闭环的缺口”。
严格只输出 JSON：
{{
  "final_answer": "...",
  "rationale": "...",
  "citation_ids": ["C1"],
  "constraint_checklist": [
    {{"constraint": "硬约束1", "status": "verified", "evidence": "依据", "citation_id": "C1"}},
    {{"constraint": "硬约束2", "status": "unverified", "evidence": "缺少直接原文证据", "citation_id": ""}}
  ]
}}"""


def _parse_json_dict(raw: str) -> Optional[dict]:
    cleaned = (raw or "").strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        obj = json.loads(cleaned)
        return obj if isinstance(obj, dict) else None
    except Exception:
        pass
    m = re.search(r"\{.*\}", cleaned, flags=re.DOTALL)
    if not m:
        return None
    try:
        obj = json.loads(m.group(0))
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def _norm_constraint_key(text: str) -> str:
    return re.sub(r"[\s\W_]+", "", (text or "").lower())


def validate_evidence_chain(
    *,
    constraint_checklist: list[dict[str, Any]],
    citation_ids: list[str],
    citations: CitationRegistry,
    min_constraints: int = 1,
    required_constraints: Optional[list[str]] = None,
) -> tuple[bool, list[str], list[dict[str, Any]]]:
    """代码级证据链完备性门禁：不信口头声明，逐条校验状态、真实引用 ID 与只读 hard_constraints 1:1 覆盖。"""
    normalized: list[dict[str, Any]] = []
    issues: list[str] = []
    valid_ids = {r.id.upper() for r in citations.all_records() if r.url.startswith(("http://", "https://")) and r.quote}

    for raw in constraint_checklist or []:
        if not isinstance(raw, dict):
            continue
        item = ConstraintCheck(
            constraint=str(raw.get("constraint") or "").strip(),
            status="verified" if str(raw.get("status") or "").lower() == "verified" else "unverified",
            evidence=str(raw.get("evidence") or "").strip()[:240],
            citation_id=str(raw.get("citation_id") or "").strip().upper(),
        )
        if item.status == "verified":
            if not item.citation_id or item.citation_id not in valid_ids:
                item.status = "unverified"
                issues.append(f"约束「{item.constraint[:30]}」缺少有效引用ID（提供的 `{item.citation_id}` 不存在）")
        else:
            issues.append(f"约束「{item.constraint[:30]}」尚未证实（unverified）")
        normalized.append(item.model_dump())

    # P0：强制 1:1 覆盖只读 hard_constraints（禁止模型缩水/改写/偷换清单绕过门禁）
    req_list = [str(x).strip() for x in (required_constraints or []) if str(x).strip()]
    if req_list:
        used_idx: set[int] = set()
        for rc in req_list:
            rc_key = _norm_constraint_key(rc)
            if not rc_key:
                continue
            hit_idx: Optional[int] = None
            for i, item in enumerate(normalized):
                if i in used_idx:
                    continue
                it_key = _norm_constraint_key(item["constraint"])
                if not it_key:
                    continue
                if it_key == rc_key:
                    hit_idx = i
                    break
                # 兼容极小标点/前缀微差（覆盖率 ≥ 0.85），但绝不允许删减/改写成另一条短句
                if (rc_key in it_key or it_key in rc_key) and (min(len(rc_key), len(it_key)) / max(len(rc_key), len(it_key))) >= 0.85:
                    hit_idx = i
                    break
            if hit_idx is None:
                issues.append(f"遗漏只读硬约束未原样核对：「{rc[:36]}」")
                normalized.append(
                    ConstraintCheck(
                        constraint=rc,
                        status="unverified",
                        evidence="提交清单遗漏该只读硬约束（门禁拦截）",
                        citation_id="",
                    ).model_dump()
                )
            else:
                used_idx.add(hit_idx)
    elif len(normalized) < max(1, min_constraints):
        issues.append(f"constraint_checklist 条数不足（当前 {len(normalized)}，至少需覆盖 {min_constraints} 条硬约束）")

    if not citations.has_valid_citations(citation_ids):
        issues.append("顶层 citation_ids 中缺少已登记的有效引用")

    return (len(issues) == 0), issues, normalized


def _build_live_checklist(
    hard_constraints: list[str],
    hypotheses: list[dict[str, Any]],
    existing: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """生成运行中实时展示的硬约束核对条（优先使用终审结果，运行中由已核实猜测实时点亮）。"""
    if existing:
        return existing
    out: list[dict[str, Any]] = []
    for hc in hard_constraints:
        matched = next(
            (
                h
                for h in hypotheses
                if h.get("status") == "verified"
                and h.get("citation_ids")
                and (
                    (h.get("mapped_constraint") or "").strip() == hc.strip()
                    or (h.get("mapped_constraint") and h.get("mapped_constraint") in hc)
                    or (hc[:10] and hc[:10] in (h.get("mapped_constraint") or ""))
                )
            ),
            None,
        )
        if matched:
            out.append(
                {
                    "constraint": hc,
                    "status": "verified",
                    "evidence": str(matched.get("evidence") or "")[:160],
                    "citation_id": str((matched.get("citation_ids") or [""])[0]),
                }
            )
        else:
            out.append({"constraint": hc, "status": "unverified", "evidence": "核验中 / 待闭环", "citation_id": ""})
    return out


def _clamp_rubric(val: Any, default: int = 3) -> int:
    try:
        n = int(round(float(val)))
    except Exception:
        return default
    return max(1, min(5, n))


def rubric_score(h: dict[str, Any] | HypothesisItem) -> float:
    """统一 3 维标尺几何平均分：(confidence × scope_reduction × verifiability)^(1/3)。"""
    if isinstance(h, HypothesisItem):
        c, s, v = h.confidence, h.scope_reduction, h.verifiability
    else:
        c = _clamp_rubric(h.get("confidence"), 3)
        s = _clamp_rubric(h.get("scope_reduction"), 3)
        v = _clamp_rubric(h.get("verifiability"), 3)
    return round((max(1, c) * max(1, s) * max(1, v)) ** (1.0 / 3.0), 2)


def _build_referenced_citations_text(
    citations: CitationRegistry,
    norm_checks: list[dict[str, Any]],
    hypotheses: Optional[list[dict[str, Any]]] = None,
    extra_cids: Optional[list[str]] = None,
) -> str:
    """精确回取全部被核对表/猜测/顶层答案引用的 [C#] 原文（绝不因 [-32:] 截断让老师盲审）。"""
    all_recs = citations.all_records()
    by_id = {r.id.upper(): r for r in all_recs}
    wanted: list[str] = []
    for c in (extra_cids or []):
        cu = str(c).strip().upper()
        if cu and cu in by_id and cu not in wanted:
            wanted.append(cu)
    for row in (norm_checks or []):
        cu = str(row.get("citation_id") or "").strip().upper()
        if cu and cu in by_id and cu not in wanted:
            wanted.append(cu)
    for h in (hypotheses or []):
        if h.get("status") == "verified":
            for c in (h.get("citation_ids") or []):
                cu = str(c).strip().upper()
                if cu and cu in by_id and cu not in wanted:
                    wanted.append(cu)
    # 再补充最近 10 条引用作为对照背景
    for r in all_recs[-10:]:
        cu = r.id.upper()
        if cu not in wanted:
            wanted.append(cu)
    lines = [
        f"[{by_id[k].id}] {'✓' if by_id[k].verified else '·'} {by_id[k].title} | {by_id[k].quote[:200]}"
        for k in wanted
    ]
    return "\n".join(lines) or "（无引用）"


def apply_ledger_ops(
    *,
    ops: list[dict[str, Any]],
    hypotheses: list[dict[str, Any]],
    rejected_clues: list[dict[str, Any]],
    citations: CitationRegistry,
    round_no: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """受控执行动态证据账本的 4 类修订（merge / demote / replace / rehabilitate），无凭证严禁推翻或平反。"""
    applied: list[dict[str, Any]] = []
    if not ops:
        return hypotheses, rejected_clues, applied

    for raw in ops[:6]:
        if not isinstance(raw, dict):
            continue
        op = str(raw.get("op") or "").strip().lower()
        reason = str(raw.get("reason") or "").strip()[:200]
        cids = [str(c).strip().upper() for c in (raw.get("citation_ids") or []) if str(c).strip()]

        if op == "merge":
            tids = [str(x).strip() for x in (raw.get("target_ids") or []) if str(x).strip()]
            new_claim = str(raw.get("new_claim") or "").strip()[:260]
            if len(tids) < 2 or not new_claim:
                continue
            targets = [h for h in hypotheses if h.get("id") in tids and h.get("status") == "verified"]
            if len(targets) < 2:
                continue
            union_cids: list[str] = []
            for h in targets:
                for c in (h.get("citation_ids") or []):
                    cu = str(c).strip().upper()
                    if cu and cu not in union_cids:
                        union_cids.append(cu)
            keep_id = targets[0]["id"]
            drop_ids = {h["id"] for h in targets[1:]}
            targets[0]["claim"] = new_claim
            targets[0]["citation_ids"] = union_cids
            targets[0]["evidence"] = f"已合并 {', '.join(h['id'] for h in targets)}：{reason or new_claim}"[:240]
            hypotheses = [h for h in hypotheses if h.get("id") not in drop_ids]
            applied.append(
                {
                    "round": round_no,
                    "op": "merge",
                    "target_ids": [h["id"] for h in targets],
                    "kept_id": keep_id,
                    "new_claim": new_claim,
                    "citation_ids": union_cids,
                    "reason": reason,
                }
            )

        elif op == "demote":
            tid = str(raw.get("target_id") or "").strip()
            target = next((h for h in hypotheses if h.get("id") == tid and h.get("status") == "verified"), None)
            if target is None or not reason:
                continue
            old_claim = str(target.get("claim") or "")
            dc = int(target.get("demote_count") or 0) + 1
            target["demote_count"] = dc
            if dc >= 2:
                target["status"] = "stale"
                target["retry_priority"] = False
                target["evidence"] = f"[老师第 {dc} 次标疑，自动搁置 stale 强制换候选] {reason}"[:240]
            else:
                target["status"] = "pending"
                target["retry_priority"] = True
                target["attempts"] = min(int(target.get("attempts") or 0), max(0, int(target.get("max_attempts") or 3) - 1))
                target["evidence"] = f"[老师标疑退回待复核] {reason}"[:240]
            applied.append(
                {
                    "round": round_no,
                    "op": "demote",
                    "target_id": tid,
                    "demote_count": dc,
                    "auto_stale": dc >= 2,
                    "old_claim": old_claim,
                    "citation_ids": list(target.get("citation_ids") or []),
                    "reason": reason,
                }
            )

        elif op == "replace":
            tid = str(raw.get("target_id") or "").strip()
            new_claim = str(raw.get("new_claim") or "").strip()[:260]
            if not tid or not new_claim or not citations.has_valid_citations(cids):
                continue
            target = next((h for h in hypotheses if h.get("id") == tid), None)
            if target is None:
                continue
            old_claim = str(target.get("claim") or "")
            target["claim"] = new_claim
            target["status"] = "verified"
            target["citation_ids"] = list(dict.fromkeys(cids))
            target["retry_priority"] = False
            target["evidence"] = f"[老师凭新证替换] {reason or new_claim}"[:240]
            citations.mark_verified(cids)
            applied.append(
                {
                    "round": round_no,
                    "op": "replace",
                    "target_id": tid,
                    "old_claim": old_claim,
                    "new_claim": new_claim,
                    "citation_ids": list(dict.fromkeys(cids)),
                    "reason": reason,
                }
            )

        elif op == "rehabilitate":
            pat = str(raw.get("pattern") or "").strip()
            if not pat or not citations.has_valid_citations(cids):
                continue
            idx = next(
                (i for i, rc in enumerate(rejected_clues) if pat.lower() in str(rc.get("pattern") or "").lower() or str(rc.get("pattern") or "").lower() in pat.lower()),
                None,
            )
            if idx is None:
                continue
            removed = rejected_clues.pop(idx)
            applied.append(
                {
                    "round": round_no,
                    "op": "rehabilitate",
                    "pattern": str(removed.get("pattern") or pat),
                    "citation_ids": list(dict.fromkeys(cids)),
                    "reason": reason,
                }
            )

    return hypotheses, rejected_clues, applied


def _emit_progress_snapshot(
    *,
    emitter: TraceEmitter,
    brief_dict: dict[str, Any],
    hypotheses: list[dict[str, Any]],
    rejected_clues: list[dict[str, Any]],
    existing_checklist: list[dict[str, Any]],
    budget: BudgetGuard,
    tokens: TokenTotals,
    metrics: dict[str, int],
    revision_log: Optional[list[dict[str, Any]]] = None,
    mentor_reviews: Optional[list[dict[str, Any]]] = None,
) -> None:
    hard_constraints = brief_dict.get("hard_constraints") or []
    checklist = _build_live_checklist(hard_constraints, hypotheses, existing_checklist)
    emitter.emit(
        "progress_snapshot",
        parent_id="lead",
        agent="system",
        title="进度快照",
        status="muted",
        data={
            "constraint_checklist": checklist,
            "hypotheses": hypotheses,
            "rejected_clues": rejected_clues,
            "revision_log": revision_log or [],
            "mentor_reviews": mentor_reviews or [],
            "lead_steps": budget.lead_steps,
            "total_tool_calls": budget.tool_calls,
            "subagent_runs": metrics["subagent_runs"],
            "hypothesis_checks": metrics["hypothesis_checks"],
            "source_error_events": metrics["source_error_events"],
            "tokens": tokens.model_dump(),
            "elapsed_ms": int(budget.elapsed_s * 1000),
        },
    )


@tool("task")
def task_schema_tool(
    agent_type: Literal["explorer", "verifier"],
    instruction: str,
    context_mode: Literal["isolated", "snapshot"] = "isolated",
    focus_entity: str = "",
) -> str:
    """派生隔离上下文的子代理执行宽搜（explorer）或独立核验（verifier）。受单轮并发上限控制。"""
    return ""


@tool("verify_hypothesis")
def verify_hypothesis_schema_tool(hypothesis_id: str, query: str = "") -> str:
    """轻量核验某条待验猜测（H1/H2...），不计入 subagent 并发数量限制。可传自定义 query 覆盖建议查询。"""
    return ""


@tool("add_hypothesis")
def add_hypothesis_schema_tool(
    claim: str,
    mapped_constraint: str = "",
    suggested_query: str = "",
    confidence: int = 3,
    scope_reduction: int = 3,
    verifiability: int = 3,
    score_reason: str = "",
) -> str:
    """登记一条渐进式、单一原子事实的待验猜测（严禁打包多个约束！按 1~5 标尺填把握度/消元力/可验证性）。"""
    return ""


@tool("load_skill")
def load_skill_schema_tool(name: str) -> str:
    """按需加载 SKILL.md 详细策略（可选：deep_search / verify_entity）。"""
    return ""


@tool("submit_answer")
def submit_answer_schema_tool(
    final_answer: str,
    rationale: str,
    citation_ids: list[str],
    constraint_checklist: list[dict[str, Any]],
) -> str:
    """全部硬约束均已拿到真实引用实证闭合后，提交最终极简短答案与逐条约束核对表（缺链将被代码退回）。"""
    return ""


def serialize_checkpoint_state(
    state: FlowState,
    *,
    citations: CitationRegistry,
    budget: BudgetGuard,
    tokens: TokenTotals,
    dangling_repairs: int,
    source_error_events: int,
    hypothesis_checks: int,
    next_node: str,
) -> dict[str, Any]:
    return {
        "next_node": next_node,
        "question": state.get("question", ""),
        "brief": state.get("brief") or {},
        "hypotheses": state.get("hypotheses") or [],
        "rejected_clues": state.get("rejected_clues") or [],
        "messages": messages_to_dict(state.get("messages") or []),
        "summary_text": state.get("summary_text", ""),
        "known_aliases": state.get("known_aliases") or {},
        "subagent_results": state.get("subagent_results") or [],
        "final_answer": state.get("final_answer", ""),
        "rationale": state.get("rationale", ""),
        "citation_ids": state.get("citation_ids") or [],
        "constraint_checklist": state.get("constraint_checklist") or [],
        "chain_complete": bool(state.get("chain_complete", False)),
        "done": bool(state.get("done", False)),
        "budget_reason": state.get("budget_reason", ""),
        "lead_round": int(state.get("lead_round", 0)),
        "citations": citations.dump(),
        "budget": budget.snapshot(),
        "tokens": tokens.model_dump(),
        "dangling_repairs": dangling_repairs,
        "source_error_events": source_error_events,
        "hypothesis_checks": hypothesis_checks,
        "revision_log": state.get("revision_log") or [],
        "mentor_reviews": state.get("mentor_reviews") or [],
        "mentor_guidance": state.get("mentor_guidance", ""),
        "mentor_drift_streak": int(state.get("mentor_drift_streak", 0)),
        "mentor_last_status": state.get("mentor_last_status", ""),
    }


def build_flow_runtime(
    *,
    cfg: FlowConfig,
    lead_llm: Any,
    flash_llm: Any,
    mentor_llm: Optional[Any] = None,
    searcher: Any,
    fetcher: Any,
    skills: SkillRegistry,
    citations: CitationRegistry,
    workspace: RunWorkspace,
    emitter: TraceEmitter,
    budget: BudgetGuard,
    tokens: TokenTotals,
    cancel_event: Optional[asyncio.Event] = None,
    resume_from_node: str = "brief_plan",
    initial_hypothesis_checks: int = 0,
):
    """组装 LangGraph 主图，并返回 (compiled_graph, metrics_dict)。"""
    metrics: dict[str, int] = {
        "dangling_repairs": 0,
        "source_error_events": 0,
        "subagent_runs": 0,
        "hypothesis_checks": initial_hypothesis_checks,
    }
    lead_tools_schema = [
        task_schema_tool,
        verify_hypothesis_schema_tool,
        add_hypothesis_schema_tool,
        load_skill_schema_tool,
        submit_answer_schema_tool,
    ]
    lead_with_tools = lead_llm.bind_tools(lead_tools_schema)
    mentor_model = mentor_llm if mentor_llm is not None else lead_llm

    def _add_tokens(usage: dict[str, int]) -> None:
        tokens.add(usage)

    async def _run_mentor_align(
        *,
        question: str,
        brief_dict: dict[str, Any],
        final_answer: str,
        rationale: str,
        norm_checks: list[dict[str, Any]],
        round_no: int,
        hypotheses: Optional[list[dict[str, Any]]] = None,
        extra_cids: Optional[list[str]] = None,
    ) -> tuple[bool, list[str], str, str]:
        tm = time.perf_counter()
        cit_text = _build_referenced_citations_text(citations, norm_checks, hypotheses=hypotheses, extra_cids=extra_cids)
        prompt = MENTOR_ALIGN_PROMPT.format(
            question=question,
            answer_format=brief_dict.get("answer_format") or "短客观答案",
            constraints_json=json.dumps(brief_dict.get("hard_constraints") or [], ensure_ascii=False, indent=2),
            final_answer=final_answer,
            rationale=rationale,
            checklist_json=json.dumps(norm_checks, ensure_ascii=False, indent=2),
            citations_text=cit_text,
        )
        try:
            resp = await mentor_model.ainvoke([HumanMessage(content=prompt)])
            _add_tokens(extract_token_usage(resp))
            obj = _parse_json_dict(str(getattr(resp, "content", "") or ""))
            if not isinstance(obj, dict):
                raise ValueError("non-json mentor align output")
            target_entity = str(obj.get("target_entity") or "").strip()[:180]
            m_reason = str(obj.get("reason") or "").strip()[:200]
            m_issues = [str(x).strip() for x in (obj.get("issues") or []) if str(x).strip()][:5]
            m_guidance = str(obj.get("guidance") or "").strip()[:200]
            # 硬铁律：只要老师自己列出了未解决 issues，代码强制驳回，不准“嘴上挑刺手下放行”！
            aligned = bool(obj.get("aligned", True)) and (len(m_issues) == 0)
        except Exception as exc:
            emitter.emit(
                "mentor_review",
                span_id=f"mentor_align_r{round_no}",
                parent_id="lead",
                agent="mentor",
                title=f"终审老师跳过（解析/调用异常: {type(exc).__name__}）",
                status="warn",
                elapsed_ms=int((time.perf_counter() - tm) * 1000),
                data={"phase": "final_align", "aligned": True, "reason": str(exc)[:160], "guidance": ""},
            )
            return True, [], "", ""
        emitter.emit(
            "mentor_review",
            span_id=f"mentor_align_r{round_no}",
            parent_id="lead",
            agent="mentor",
            title=f"老师终审 · {'答问对齐通过 ✓' if aligned else '拦截驳回 ✗'}",
            status="ok" if aligned else "warn",
            elapsed_ms=int((time.perf_counter() - tm) * 1000),
            data={
                "phase": "final_align",
                "round": round_no,
                "target_entity": target_entity,
                "aligned": aligned,
                "reason": m_reason,
                "issues": m_issues,
                "guidance": m_guidance,
            },
        )
        return aligned, m_issues, m_guidance, m_reason

    async def _run_mentor_watch(
        *,
        question: str,
        brief_dict: dict[str, Any],
        hypotheses: list[dict[str, Any]],
        rejected_clues: list[dict[str, Any]],
        summary_text: str,
        round_no: int,
        prev_streak: int,
    ) -> tuple[str, str, int, list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
        tm = time.perf_counter()
        recent_cits = "\n".join(
            f"- [{c.id}] {'✓' if c.verified else '·'} {c.title or c.url[:40]} | {c.quote[:140]}"
            for c in citations.all_records()[-16:]
        ) or "（暂无新引用）"
        prompt = MENTOR_WATCH_PROMPT.format(
            question=question,
            constraints_json=json.dumps(brief_dict.get("hard_constraints") or [], ensure_ascii=False, indent=2),
            hypotheses_json=json.dumps(hypotheses, ensure_ascii=False, indent=2),
            rejected_json=json.dumps(rejected_clues, ensure_ascii=False, indent=2),
            summary_text=summary_text or "（暂无）",
            round_no=round_no,
            tool_calls=budget.tool_calls,
            max_tools=cfg.guardrails.max_total_tool_calls,
            recent_citations=recent_cits,
        )
        try:
            resp = await mentor_model.ainvoke([HumanMessage(content=prompt)])
            _add_tokens(extract_token_usage(resp))
            obj = _parse_json_dict(str(getattr(resp, "content", "") or ""))
            if not isinstance(obj, dict):
                raise ValueError("non-json mentor watch output")
        except Exception as exc:
            rec = {
                "round": round_no,
                "phase": "watch",
                "on_track": "on_track",
                "streak": 0,
                "intervened": False,
                "reason": f"旁观解析跳过: {type(exc).__name__}",
                "guidance": "",
                "applied_ops": [],
            }
            return "on_track", "", 0, hypotheses, rejected_clues, [], rec

        raw_status = str(obj.get("on_track") or "on_track").strip().lower()
        on_track = raw_status if raw_status in ("on_track", "drifting", "stalled", "ready_to_finish") else "on_track"
        m_reason = str(obj.get("reason") or "").strip()[:200]
        raw_guidance = str(obj.get("guidance") or "").strip()[:220]
        raw_ops = obj.get("ledger_ops") or []
        rec_next: list[dict[str, Any]] = []
        for rn in (obj.get("recommended_next") or [])[:2]:
            if not isinstance(rn, dict) or not str(rn.get("claim") or "").strip():
                continue
            item_rn = {
                "claim": str(rn.get("claim") or "").strip()[:200],
                "anchor_constraint": str(rn.get("anchor_constraint") or "").strip()[:120],
                "suggested_query": str(rn.get("suggested_query") or "").strip()[:140],
                "confidence": _clamp_rubric(rn.get("confidence"), 3),
                "scope_reduction": _clamp_rubric(rn.get("scope_reduction"), 3),
                "verifiability": _clamp_rubric(rn.get("verifiability"), 3),
                "score_reason": str(rn.get("score_reason") or "").strip()[:140],
            }
            item_rn["rubric_score"] = rubric_score(item_rn)
            rec_next.append(item_rn)
        rec_next.sort(key=lambda x: -x["rubric_score"])

        hypotheses, rejected_clues, applied = apply_ledger_ops(
            ops=raw_ops if isinstance(raw_ops, list) else [],
            hypotheses=hypotheses,
            rejected_clues=rejected_clues,
            citations=citations,
            round_no=round_no,
        )
        for op_rec in applied:
            op_map = {"merge": "合并简化", "demote": "标疑降级", "replace": "替换修正", "rehabilitate": "平反解封"}
            tgt = op_rec.get("target_id") or "+".join(op_rec.get("target_ids") or []) or op_rec.get("pattern") or ""
            emitter.emit(
                "ledger_revised",
                span_id=f"rev_r{round_no}_{op_rec['op']}_{abs(hash(tgt)) % 9999}",
                parent_id=f"mentor_r{round_no}",
                agent="mentor",
                title=f"账本修订 · {op_map.get(op_rec['op'], op_rec['op'])} {tgt}",
                status="warn" if op_rec["op"] in ("demote", "replace") else "ok",
                data=op_rec,
            )

        # 留足探索空间：只在连续 2 轮偏离/停滞（streak >= 2）时才真正向 Lead 注入同标尺指导
        new_streak = (prev_streak + 1) if on_track in ("drifting", "stalled") else 0
        intervened = new_streak >= 2
        if intervened:
            rn_lines = [
                f"  - [★{r['rubric_score']}] {r['claim']}（查询：{r['suggested_query'] or '按锚点拟定'}；理由：{r['score_reason']}）"
                for r in rec_next
            ]
            effective_guidance = (raw_guidance + ("\n同标尺推荐高分原子方向：\n" + "\n".join(rn_lines) if rn_lines else "")).strip()
        else:
            effective_guidance = ""
        if on_track == "on_track":
            title_lbl = f"老师旁观 R{round_no} · 在轨 ✓"
            ev_status = "ok"
        elif on_track == "ready_to_finish":
            title_lbl = f"老师旁观 R{round_no} · 可准备收口 ✓"
            ev_status = "ok"
        elif intervened:
            title_lbl = f"老师旁观 R{round_no} · 介入纠偏 ({new_streak}/2) ⚠"
            ev_status = "warn"
        else:
            title_lbl = f"老师旁观 R{round_no} · 观察中 ({new_streak}/2) 暂不干预"
            ev_status = "muted"

        rec = {
            "round": round_no,
            "phase": "watch",
            "on_track": on_track,
            "streak": new_streak,
            "intervened": intervened,
            "reason": m_reason,
            "guidance": effective_guidance,
            "observed_guidance": raw_guidance if not intervened else "",
            "recommended_next": rec_next,
            "applied_ops": applied,
        }
        emitter.emit(
            "mentor_review",
            span_id=f"mentor_r{round_no}",
            parent_id="lead",
            agent="mentor",
            title=title_lbl + (f" · 修订{len(applied)}笔" if applied else ""),
            status=ev_status,
            elapsed_ms=int((time.perf_counter() - tm) * 1000),
            data=rec,
        )
        return on_track, effective_guidance, new_streak, hypotheses, rejected_clues, applied, rec

    def _checkpoint(step_name: str, state: FlowState, next_node: str) -> None:
        payload = serialize_checkpoint_state(
            state,
            citations=citations,
            budget=budget,
            tokens=tokens,
            dangling_repairs=metrics["dangling_repairs"],
            source_error_events=metrics["source_error_events"],
            hypothesis_checks=metrics["hypothesis_checks"],
            next_node=next_node,
        )
        workspace.save_checkpoint(step_name, payload)
        emitter.emit(
            "checkpoint",
            parent_id="lead",
            agent="system",
            title=f"已落盘断点: {step_name}",
            status="muted",
            data={"step": step_name, "next_node": next_node},
        )

    def _check_cancel() -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise asyncio.CancelledError("user_stopped")

    async def brief_plan_node(state: FlowState) -> dict[str, Any]:
        _check_cancel()
        t0 = time.perf_counter()
        question = state["question"]
        emitter.emit("node_start", span_id="brief_plan", agent="lead", title="拆解只读硬约束与待验猜测清单", status="running")
        resp = await lead_llm.ainvoke([HumanMessage(content=BRIEF_PROMPT.format(question=question))])
        _add_tokens(extract_token_usage(resp))
        raw = str(getattr(resp, "content", "") or "")
        parsed = _parse_json_dict(raw) or {}

        hyps: list[HypothesisItem] = []
        for idx, item in enumerate((parsed.get("hypotheses") or [])[:2], start=1):
            if not isinstance(item, dict):
                continue
            claim = str(item.get("claim") or "").strip()
            if not claim:
                continue
            hyps.append(
                HypothesisItem(
                    id=f"H{idx}",
                    claim=claim,
                    mapped_constraint=str(item.get("mapped_constraint") or "").strip(),
                    suggested_query=str(item.get("suggested_query") or "").strip(),
                    confidence=_clamp_rubric(item.get("confidence"), 3),
                    scope_reduction=_clamp_rubric(item.get("scope_reduction"), 3),
                    verifiability=_clamp_rubric(item.get("verifiability"), 3),
                    score_reason=str(item.get("score_reason") or "").strip()[:140],
                    status="pending",
                )
            )

        brief = ResearchBrief(
            core_question=str(parsed.get("core_question") or question),
            answer_format=str(parsed.get("answer_format") or "短客观答案"),
            hard_constraints=[str(x).strip() for x in (parsed.get("hard_constraints") or []) if str(x).strip()],
            hypotheses=hyps,
            plan_steps=[str(x).strip() for x in (parsed.get("plan_steps") or []) if str(x).strip()],
            done_criteria=[str(x).strip() for x in (parsed.get("done_criteria") or []) if str(x).strip()],
        )
        msgs: list[BaseMessage] = [HumanMessage(content=f"请研究并给出以下问题的唯一短客观答案（始终忠实硬约束，猜测须先核验）：\n{question}")]
        out: dict[str, Any] = {
            "brief": brief.model_dump(),
            "hypotheses": [h.model_dump() for h in hyps],
            "rejected_clues": [],
            "messages": msgs,
            "summary_text": "",
            "known_aliases": {},
            "subagent_results": [],
            "constraint_checklist": [],
            "chain_complete": False,
            "lead_round": 0,
            "done": False,
        }
        emitter.emit(
            "node_end",
            span_id="brief_plan",
            agent="lead",
            title=f"简报完成 · {len(brief.hard_constraints)} 条铁律 / {len(hyps)} 条待验猜测",
            status="ok",
            elapsed_ms=int((time.perf_counter() - t0) * 1000),
            data=brief.model_dump(),
        )
        _checkpoint("01_after_brief", {**state, **out}, next_node="lead_agent")
        _emit_progress_snapshot(
            emitter=emitter,
            brief_dict=out["brief"],
            hypotheses=out["hypotheses"],
            rejected_clues=out["rejected_clues"],
            existing_checklist=[],
            budget=budget,
            tokens=tokens,
            metrics=metrics,
        )
        return out

    async def lead_agent_node(state: FlowState) -> dict[str, Any]:
        _check_cancel()
        ok, reason = budget.check()
        if not ok:
            emitter.emit(
                "middleware_block",
                parent_id="lead",
                agent="lead",
                title=f"BudgetGuard 触发熔断：{reason}",
                status="warn",
                data=budget.snapshot(),
            )
            return {"done": True, "budget_reason": reason}

        budget.consume_step()
        round_no = int(state.get("lead_round", 0)) + 1
        span_id = f"lead_r{round_no}"
        t0 = time.perf_counter()

        messages = list(state.get("messages") or [])
        summary_text = state.get("summary_text") or ""

        messages, summary_text, _ = await maybe_summarize_messages(
            messages,
            existing_summary=summary_text,
            cfg=cfg.guardrails,
            flash_llm=flash_llm,
            token_sink=_add_tokens,
            emitter=emitter,
            agent="lead",
            parent_id=span_id,
        )
        messages, repaired = repair_dangling_tool_calls(
            messages, emitter=emitter, agent="lead", parent_id=span_id
        )
        metrics["dangling_repairs"] += repaired

        brief_dict = state.get("brief") or {}
        hyps_list = state.get("hypotheses") or []
        rejected_list = state.get("rejected_clues") or []
        # 统一标尺排序：优先重试源报错项，同组内严格按 3 维几何平均分降序排布
        ordered_hyps = sorted(
            hyps_list,
            key=lambda h: (
                0 if (h.get("status") == "pending" and h.get("retry_priority")) else (1 if h.get("status") == "pending" else 2),
                -rubric_score(h),
            ),
        )
        cit_lines = [f"- [{c.id}] {'✓' if c.verified else '·'} {c.title or c.url[:48]}" for c in citations.all_records()[-28:]]
        mg = (state.get("mentor_guidance") or "").strip()
        mentor_block = f"\n\n=== 外侧老师纠偏提醒（连续偏离触发）===\n{mg}\n请优先评估并回应上述方向建议（或用新证据说明为何坚持原方向）。" if mg else ""
        sys_msg = SystemMessage(
            content=LEAD_SYSTEM.format(
                max_conc=cfg.guardrails.max_subagent_concurrency,
                skill_index=skills.render_index_prompt(),
                constraints_json=json.dumps(brief_dict.get("hard_constraints") or [], ensure_ascii=False, indent=2),
                hypotheses_json=json.dumps(ordered_hyps, ensure_ascii=False, indent=2),
                rejected_json=json.dumps(rejected_list, ensure_ascii=False, indent=2),
                summary_text=summary_text or "（暂无）",
                aliases_json=json.dumps(state.get("known_aliases") or {}, ensure_ascii=False),
                citation_index="\n".join(cit_lines) or "（暂无引用）",
                mentor_block=mentor_block,
            )
        )
        resp = await lead_with_tools.ainvoke([sys_msg] + messages)
        _add_tokens(extract_token_usage(resp))
        messages.append(resp)

        tcs = getattr(resp, "tool_calls", None) or []
        tc_names = [str(tc.get("name") or "") for tc in tcs]
        emitter.emit(
            "lead_turn",
            span_id=span_id,
            parent_id="lead",
            agent="lead",
            title=f"Lead 第 {round_no} 轮" + (f" · {', '.join(tc_names)}" if tc_names else " · 结束循环"),
            status="ok",
            elapsed_ms=int((time.perf_counter() - t0) * 1000),
            data={
                "round": round_no,
                "content": str(getattr(resp, "content", "") or "")[:1000],
                "tool_calls": [{"name": tc.get("name"), "args": tc.get("args")} for tc in tcs],
                "budget": budget.snapshot(),
            },
        )
        return {
            "messages": messages,
            "summary_text": summary_text,
            "lead_round": round_no,
            "done": not bool(tcs),
        }

    async def lead_tools_node(state: FlowState) -> dict[str, Any]:
        _check_cancel()
        messages = list(state.get("messages") or [])
        if not messages or not isinstance(messages[-1], AIMessage):
            return {"done": True}
        last_ai: AIMessage = messages[-1]
        tcs = list(last_ai.tool_calls or [])
        if not tcs:
            return {"done": True}

        round_no = int(state.get("lead_round", 1))
        span_id = f"lead_r{round_no}"
        # 只有 task() 受 SubagentLimit 并发数量限制；verify_hypothesis 不算 subagent 数量！
        limited = enforce_subagent_limit(
            tcs,
            max_concurrency=cfg.guardrails.max_subagent_concurrency,
            allow_task_tool=True,
            emitter=emitter,
            agent="lead",
            parent_id=span_id,
        )

        new_tool_msgs: list[ToolMessage] = []
        done_flag = False
        final_answer = state.get("final_answer", "")
        rationale = state.get("rationale", "")
        citation_ids = list(state.get("citation_ids") or [])
        constraint_checklist = list(state.get("constraint_checklist") or [])
        chain_complete = bool(state.get("chain_complete", False))
        known_aliases = {k: list(v) for k, v in (state.get("known_aliases") or {}).items()}
        sub_results = list(state.get("subagent_results") or [])
        brief_dict = dict(state.get("brief") or {})
        hypotheses = [dict(h) for h in (state.get("hypotheses") or [])]
        rejected_clues = [dict(rc) for rc in (state.get("rejected_clues") or [])]
        revision_log = list(state.get("revision_log") or [])
        mentor_reviews = list(state.get("mentor_reviews") or [])
        mentor_guidance = str(state.get("mentor_guidance") or "")
        mentor_drift_streak = int(state.get("mentor_drift_streak") or 0)
        mentor_last_status = str(state.get("mentor_last_status") or "")

        def _record_rejected(entry: Optional[dict[str, Any]]) -> None:
            if not entry:
                return
            pat = str(entry.get("pattern") or "").strip()
            cids_r = list(entry.get("citation_ids") or [])
            if not pat or not citations.has_valid_citations(cids_r):
                return
            if any(str(x.get("pattern") or "").strip().lower() == pat.lower() for x in rejected_clues):
                return
            rejected_clues.append(entry)
            emitter.emit(
                "rejected_clue_added",
                parent_id=span_id,
                agent="system",
                title=f"记录已证伪死胡同（后续禁止重搜）: {pat[:38]}",
                status="warn",
                data=entry,
            )

        verify_calls: list[dict[str, Any]] = []
        for tc in limited.other_calls:
            name = str(tc.get("name") or "")
            tc_id = str(tc.get("id") or f"tc_{name}")
            args = tc.get("args") or {}

            if name == "verify_hypothesis":
                verify_calls.append(tc)

            elif name == "add_hypothesis":
                claim = str(args.get("claim") or "").strip()
                if not claim:
                    new_tool_msgs.append(ToolMessage(tool_call_id=tc_id, name=name, content=json.dumps({"added": False, "reason": "claim 不能为空"}, ensure_ascii=False)))
                else:
                    hid = f"H{len(hypotheses) + 1}"
                    item = HypothesisItem(
                        id=hid,
                        claim=claim,
                        mapped_constraint=str(args.get("mapped_constraint") or "").strip(),
                        suggested_query=str(args.get("suggested_query") or "").strip(),
                        confidence=_clamp_rubric(args.get("confidence"), 3),
                        scope_reduction=_clamp_rubric(args.get("scope_reduction"), 3),
                        verifiability=_clamp_rubric(args.get("verifiability"), 3),
                        score_reason=str(args.get("score_reason") or "").strip()[:140],
                        status="pending",
                    )
                    hypotheses.append(item.model_dump())
                    emitter.emit(
                        "hypothesis_added",
                        span_id=f"{span_id}_{hid}",
                        parent_id=span_id,
                        agent="lead",
                        title=f"新增待验猜测 {hid}: {claim[:40]}",
                        status="muted",
                        data=item.model_dump(),
                    )
                    new_tool_msgs.append(ToolMessage(tool_call_id=tc_id, name=name, content=json.dumps({"added": True, "hypothesis_id": hid, "status": "pending"}, ensure_ascii=False)))

            elif name == "load_skill":
                skill_name = str(args.get("name") or "")
                content = skills.load_skill(skill_name)
                emitter.emit(
                    "skill_load",
                    span_id=f"{span_id}_skill_{skill_name}",
                    parent_id=span_id,
                    agent="lead",
                    title=f"Lead 按需加载 SKILL: {skill_name}",
                    status="ok" if content else "warn",
                    data={"skill": skill_name, "loaded": bool(content)},
                )
                new_tool_msgs.append(ToolMessage(tool_call_id=tc_id, name=name, content=content or f"未找到技能: {skill_name}"))

            elif name == "submit_answer":
                cand_answer = str(args.get("final_answer") or "").strip()
                cand_rat = str(args.get("rationale") or "").strip()
                cand_cids = [str(c).strip() for c in (args.get("citation_ids") or []) if str(c).strip()]
                cand_checks = args.get("constraint_checklist") or []
                hard_c = brief_dict.get("hard_constraints") or []
                min_c = min(len(hard_c), 2) or 1
                is_complete, issues, norm_checks = validate_evidence_chain(
                    constraint_checklist=cand_checks,
                    citation_ids=cand_cids,
                    citations=citations,
                    min_constraints=min_c,
                    required_constraints=hard_c,
                )
                has_budget, _ = budget.check()
                # P0 过关后，再由外侧独立老师做“答问对齐 + 伪确认/否定条件”硬终审
                if is_complete and has_budget:
                    aligned, m_issues, m_guidance, m_reason = await _run_mentor_align(
                        question=state["question"],
                        brief_dict=brief_dict,
                        final_answer=cand_answer,
                        rationale=cand_rat,
                        norm_checks=norm_checks,
                        round_no=round_no,
                        hypotheses=hypotheses,
                        extra_cids=cand_cids,
                    )
                    mentor_reviews.append(
                        {"round": round_no, "phase": "final_align", "aligned": aligned, "reason": m_reason, "issues": m_issues, "guidance": m_guidance}
                    )
                    if not aligned:
                        is_complete = False
                        issues.extend(m_issues or [f"外侧老师终审驳回：{m_reason or '答案与原题要求未严格对齐'}"])
                        if m_guidance:
                            mentor_guidance = m_guidance
                if not is_complete and has_budget:
                    emitter.emit(
                        "middleware_block",
                        span_id=f"{span_id}_gate_reject",
                        parent_id=span_id,
                        agent="lead",
                        title=f"证据链门禁拦截交卷：{len(issues)} 处未闭合",
                        status="warn",
                        data={"candidate_answer": cand_answer, "issues": issues, "checklist": norm_checks},
                    )
                    new_tool_msgs.append(
                        ToolMessage(
                            tool_call_id=tc_id,
                            name=name,
                            content=json.dumps(
                                {
                                    "accepted": False,
                                    "reason": "证据链尚不完整，代码门禁拒绝提前交卷！请针对下列缺口核验相关猜测或派 verifier 独立核验。",
                                    "issues": issues,
                                },
                                ensure_ascii=False,
                            ),
                        )
                    )
                else:
                    final_answer = cand_answer
                    rationale = cand_rat
                    citation_ids = cand_cids
                    constraint_checklist = norm_checks
                    chain_complete = is_complete
                    done_flag = True
                    new_tool_msgs.append(
                        ToolMessage(
                            tool_call_id=tc_id,
                            name=name,
                            content=json.dumps(
                                {"accepted": True, "final_answer": final_answer, "chain_complete": chain_complete},
                                ensure_ascii=False,
                            ),
                        )
                    )
            else:
                new_tool_msgs.append(ToolMessage(tool_call_id=tc_id, name=name, content=f"未知工具: {name}"))

        for tc in limited.dropped_task_calls:
            tc_id = str(tc.get("id") or "dropped_task")
            new_tool_msgs.append(
                ToolMessage(
                    tool_call_id=tc_id,
                    name="task",
                    content=(
                        f"[middleware:SubagentLimit] 单轮最多并发 {cfg.guardrails.max_subagent_concurrency} 个子代理，"
                        "本条调用已暂缓。请先吸收本轮返回结果，如有需要下一轮再派。"
                    ),
                )
            )

        # 2+1 信息增益节拍：单轮 verify_hypothesis 硬上限 2 条（底层用深度 verifier 子代理，不占 SubagentLimit 配额）
        kept_verify_calls = verify_calls[:2]
        dropped_verify_calls = verify_calls[2:]
        if dropped_verify_calls:
            emitter.emit(
                "middleware_block",
                parent_id=span_id,
                agent="lead",
                title=f"猜测核验单轮限流：保留信息增益最高的 2 条，暂缓 {len(dropped_verify_calls)} 条",
                status="warn",
                data={"kept": len(kept_verify_calls), "dropped": len(dropped_verify_calls)},
            )
            for tc in dropped_verify_calls:
                new_tool_msgs.append(
                    ToolMessage(
                        tool_call_id=str(tc.get("id") or "dropped_hyp"),
                        name="verify_hypothesis",
                        content=json.dumps(
                            {"ok": False, "reason": "按 2+1 节拍每轮最多并发核验 2 条最正交的高增益猜测，本条留待下轮重新梳理。"},
                            ensure_ascii=False,
                        ),
                    )
                )

        # 提取本轮正在核验的 2 条猜测作为临时避让范围，传给同批独立 explorer 专攻盲区
        hyp_by_id = {h["id"]: HypothesisItem.model_validate(h) for h in hypotheses if h.get("id")}
        avoid_scope: list[str] = []
        for tc in kept_verify_calls:
            hid = str((tc.get("args") or {}).get("hypothesis_id") or "").strip().upper()
            item = hyp_by_id.get(hid)
            if item is not None:
                avoid_scope.append(f"[{item.id}] {item.claim}")

        # 并发执行：≤2 条 verifier 猜测核验（不计 subagent_runs、不占 SubagentLimit）+ 独立 explorer/verifier 子代理
        brief_obj = ResearchBrief.model_validate({**brief_dict, "hypotheses": hypotheses})

        async def _run_verify(tc: dict[str, Any]):
            tc_id = str(tc.get("id") or "verify_hyp")
            args = tc.get("args") or {}
            hid = str(args.get("hypothesis_id") or "").strip().upper()
            q_hint = str(args.get("query") or "").strip()
            item = hyp_by_id.get(hid)
            if item is None:
                return ("hyp_missing", tc_id, hid)
            updated, errs, als, rej, def_child = await verify_hypothesis_item(
                hypothesis=item,
                query=q_hint,
                question=state["question"],
                brief=brief_obj,
                snapshot_summary=state.get("summary_text") or "",
                known_aliases=known_aliases,
                cfg=cfg,
                flash_llm=flash_llm,
                searcher=searcher,
                fetcher=fetcher,
                skills=skills,
                citations=citations,
                workspace=workspace,
                emitter=emitter,
                budget=budget,
                token_sink=_add_tokens,
                rejected_clues=rejected_clues,
                cancel_event=cancel_event,
            )
            return ("hyp", tc_id, updated, errs, als, rej, def_child)

        async def _spawn_task(idx: int, tc: dict[str, Any]):
            tc_id = str(tc.get("id") or f"task_{round_no}_{idx}")
            args = tc.get("args") or {}
            atype = args.get("agent_type")
            if atype not in ("explorer", "verifier"):
                atype = "explorer"
            cmode = args.get("context_mode")
            if cmode not in ("isolated", "snapshot"):
                cmode = "isolated"
            budget.consume_tools(1)
            res, _extra = await run_subagent(
                task_id=f"r{round_no}_s{idx}_{atype[:3]}",
                agent_type=atype,
                instruction=str(args.get("instruction") or ""),
                context_mode=cmode,
                focus_entity=str(args.get("focus_entity") or ""),
                question=state["question"],
                brief=brief_obj,
                snapshot_summary=state.get("summary_text") or "",
                known_aliases=known_aliases,
                cfg=cfg,
                flash_llm=flash_llm,
                searcher=searcher,
                fetcher=fetcher,
                skills=skills,
                citations=citations,
                workspace=workspace,
                emitter=emitter,
                budget=budget,
                token_sink=_add_tokens,
                rejected_clues=rejected_clues,
                avoid_scope=avoid_scope if atype == "explorer" else None,
                cancel_event=cancel_event,
            )
            return ("task", tc_id, res)

        coros = [_run_verify(tc) for tc in kept_verify_calls] + [
            _spawn_task(i, tc) for i, tc in enumerate(limited.kept_task_calls, start=1)
        ]
        if coros:
            outcomes = await asyncio.gather(*coros, return_exceptions=True)
            for item in outcomes:
                if isinstance(item, Exception):
                    continue
                kind = item[0]
                if kind == "hyp_missing":
                    _, tc_id, hid = item
                    new_tool_msgs.append(
                        ToolMessage(
                            tool_call_id=tc_id,
                            name="verify_hypothesis",
                            content=json.dumps({"ok": False, "reason": f"未找到猜测 ID: {hid}"}, ensure_ascii=False),
                        )
                    )
                elif kind == "hyp":
                    _, tc_id, updated, errs, als, rej, def_child = item
                    metrics["hypothesis_checks"] += 1
                    if errs:
                        metrics["source_error_events"] += len(errs)
                    if rej:
                        _record_rejected(rej)
                    for k, vals in als.items():
                        dst = known_aliases.setdefault(k, [])
                        for v in vals:
                            if v not in dst:
                                dst.append(v)
                    for idx_h, h in enumerate(hypotheses):
                        if h.get("id") == updated.id:
                            hypotheses[idx_h] = updated.model_dump()
                            break
                    split_note = ""
                    if def_child is not None:
                        child_id = f"H{len(hypotheses) + 1}"
                        child_item = HypothesisItem(id=child_id, **def_child)
                        hypotheses.append(child_item.model_dump())
                        split_note = child_id
                        emitter.emit(
                            "hypothesis_split",
                            parent_id=span_id,
                            agent="system",
                            title=f"部分落口 {updated.id} ✓ → 剩余部分暂放为 {child_id} [deferred]",
                            status="muted",
                            data={"parent_id": updated.id, "child": child_item.model_dump()},
                        )
                    payload_out = updated.model_dump()
                    if split_note:
                        payload_out["deferred_child_id"] = split_note
                    new_tool_msgs.append(
                        ToolMessage(
                            tool_call_id=tc_id,
                            name="verify_hypothesis",
                            content=json.dumps(payload_out, ensure_ascii=False),
                        )
                    )
                elif kind == "task":
                    _, tc_id, res = item
                    metrics["subagent_runs"] += 1
                    if res.source_errors:
                        metrics["source_error_events"] += len(res.source_errors)
                    if res.agent_type == "verifier" and res.verdict == "rejected" and citations.has_valid_citations(res.citation_ids):
                        _record_rejected(
                            {
                                "pattern": res.instruction[:80],
                                "reason": res.summary[:180],
                                "citation_ids": res.citation_ids,
                                "source": res.task_id,
                            }
                        )
                    for k, vals in res.aliases.items():
                        dst = known_aliases.setdefault(k, [])
                        for v in vals:
                            if v not in dst:
                                dst.append(v)
                    sub_results.append(res.model_dump())
                    new_tool_msgs.append(
                        ToolMessage(
                            tool_call_id=tc_id,
                            name="task",
                            content=res.model_dump_json(ensure_ascii=False),
                        )
                    )

        brief_dict["hypotheses"] = hypotheses
        # 自动唤起机制：本轮若有新线索/候选命中了 deferred（暂放）猜测中的关键词，则唤醒回 pending（优先重试）
        new_blob = " ".join(
            [str(r.get("summary") or "") for r in sub_results[-3:]]
            + [c for r in sub_results[-3:] for c in (r.get("candidates") or [])]
            + [v for vals in known_aliases.values() for v in vals]
        ).lower()
        if new_blob.strip():
            for h in hypotheses:
                if h.get("status") != "deferred":
                    continue
                tokens_h = [
                    tok for tok in re.findall(r"[a-zA-Z0-9]{3,}|[\u4e00-\u9fff]{2,}", str(h.get("claim") or ""))
                ]
                hits = [t for t in set(tokens_h) if t.lower() in new_blob]
                if len(hits) >= 2:
                    h["status"] = "pending"
                    h["retry_priority"] = True
                    emitter.emit(
                        "hypothesis_awoken",
                        parent_id=span_id,
                        agent="system",
                        title=f"唤起暂放猜测 {h['id']}（命中新线索: {', '.join(hits[:3])}）",
                        status="ok",
                        data={"hypothesis_id": h["id"], "hits": hits[:5]},
                    )
        brief_dict["hypotheses"] = hypotheses
        # 全程旁观老师：每轮 Lead 结束安静看一眼（上下文隔离），仅连续 2 轮偏离/停滞才注入方向干预
        if not done_flag:
            (
                mentor_last_status,
                mentor_guidance,
                mentor_drift_streak,
                hypotheses,
                rejected_clues,
                applied_ops,
                watch_rec,
            ) = await _run_mentor_watch(
                question=state["question"],
                brief_dict=brief_dict,
                hypotheses=hypotheses,
                rejected_clues=rejected_clues,
                summary_text=state.get("summary_text") or "",
                round_no=round_no,
                prev_streak=mentor_drift_streak,
            )
            brief_dict["hypotheses"] = hypotheses
            revision_log.extend(applied_ops)
            mentor_reviews.append(watch_rec)
        messages.extend(new_tool_msgs)
        out: dict[str, Any] = {
            "brief": brief_dict,
            "hypotheses": hypotheses,
            "rejected_clues": rejected_clues,
            "revision_log": revision_log,
            "mentor_reviews": mentor_reviews,
            "mentor_guidance": mentor_guidance,
            "mentor_drift_streak": mentor_drift_streak,
            "mentor_last_status": mentor_last_status,
            "messages": messages,
            "known_aliases": known_aliases,
            "subagent_results": sub_results,
            "done": done_flag,
            "final_answer": final_answer,
            "rationale": rationale,
            "citation_ids": citation_ids,
            "constraint_checklist": constraint_checklist,
            "chain_complete": chain_complete,
        }
        _checkpoint(
            f"{round_no + 1:02d}_after_lead_r{round_no}",
            {**state, **out},
            next_node="finalize_answer" if done_flag else "lead_agent",
        )
        _emit_progress_snapshot(
            emitter=emitter,
            brief_dict=brief_dict,
            hypotheses=hypotheses,
            rejected_clues=rejected_clues,
            existing_checklist=constraint_checklist,
            budget=budget,
            tokens=tokens,
            metrics=metrics,
            revision_log=revision_log,
            mentor_reviews=mentor_reviews,
        )
        return out

    async def finalize_answer_node(state: FlowState) -> dict[str, Any]:
        _check_cancel()
        if state.get("final_answer") and state.get("chain_complete"):
            return {
                "final_answer": state["final_answer"],
                "rationale": state.get("rationale", ""),
                "citation_ids": state.get("citation_ids") or [],
                "constraint_checklist": state.get("constraint_checklist") or [],
                "chain_complete": True,
            }
        t0 = time.perf_counter()
        emitter.emit("node_start", span_id="finalize", agent="lead", title="证据链终审与诚实收口", status="running")
        brief_dict = state.get("brief") or {}
        hard_constraints = brief_dict.get("hard_constraints") or []
        sub_digest = [
            {
                "task_id": r.get("task_id"),
                "agent_type": r.get("agent_type"),
                "status": r.get("status"),
                "verdict": r.get("verdict"),
                "candidates": r.get("candidates"),
                "summary": str(r.get("summary") or "")[:300],
                "citation_ids": r.get("citation_ids"),
            }
            for r in (state.get("subagent_results") or [])[-12:]
        ]
        cit_text = "\n".join(
            f"[{c.id}] {'✓' if c.verified else '·'} {c.title} | {c.url} | {c.quote[:160]}"
            for c in citations.all_records()
        ) or "（无引用）"
        prompt = FINALIZE_PROMPT.format(
            question=state["question"],
            answer_format=brief_dict.get("answer_format") or "短客观答案",
            constraints_json=json.dumps(hard_constraints, ensure_ascii=False),
            hypotheses_json=json.dumps(state.get("hypotheses") or [], ensure_ascii=False),
            summary_text=state.get("summary_text") or "（无）",
            subagent_summary=json.dumps(sub_digest, ensure_ascii=False, indent=2),
            citations_text=cit_text,
        )
        resp = await lead_llm.ainvoke([HumanMessage(content=prompt)])
        _add_tokens(extract_token_usage(resp))
        obj = _parse_json_dict(str(getattr(resp, "content", "") or "")) or {}
        ans = str(obj.get("final_answer") or "").strip()
        rat = str(obj.get("rationale") or "").strip()
        cids = [str(c).strip() for c in (obj.get("citation_ids") or []) if str(c).strip()]
        checks_raw = obj.get("constraint_checklist") or []
        min_c = min(len(hard_constraints), 2) or 1
        is_complete, issues, norm_checks = validate_evidence_chain(
            constraint_checklist=checks_raw,
            citation_ids=cids,
            citations=citations,
            min_constraints=min_c,
            required_constraints=hard_constraints,
        )
        mentor_reviews_fin = list(state.get("mentor_reviews") or [])
        if ans:
            aligned, m_issues, m_guidance, m_reason = await _run_mentor_align(
                question=state["question"],
                brief_dict=brief_dict,
                final_answer=ans,
                rationale=rat,
                norm_checks=norm_checks,
                round_no=int(state.get("lead_round", 0)),
                hypotheses=state.get("hypotheses") or [],
                extra_cids=cids,
            )
            mentor_reviews_fin.append(
                {"round": int(state.get("lead_round", 0)), "phase": "final_align", "aligned": aligned, "reason": m_reason, "issues": m_issues, "guidance": m_guidance}
            )
            if not aligned:
                is_complete = False
                issues.extend(m_issues or [f"外侧老师终审未通过：{m_reason}"])
                rat = (rat + f"\n[外侧老师终审提示] {m_reason}").strip()
        emitter.emit(
            "node_end",
            span_id="finalize",
            agent="lead",
            title=f"最终结论: {ans[:32] or '（空）'} · {'证据链完整 ✓' if is_complete else '存在断链 ⚠'}",
            status="ok" if is_complete else "warn",
            elapsed_ms=int((time.perf_counter() - t0) * 1000),
            data={
                "final_answer": ans,
                "rationale": rat,
                "citation_ids": cids,
                "chain_complete": is_complete,
                "gate_issues": issues,
                "constraint_checklist": norm_checks,
            },
        )
        return {
            "final_answer": ans,
            "rationale": rat,
            "citation_ids": cids,
            "constraint_checklist": norm_checks,
            "chain_complete": is_complete,
            "mentor_reviews": mentor_reviews_fin,
        }

    def _route_after_lead(state: FlowState) -> str:
        if state.get("done"):
            return "finalize_answer"
        msgs = state.get("messages") or []
        if msgs and isinstance(msgs[-1], AIMessage) and msgs[-1].tool_calls:
            return "lead_tools"
        return "finalize_answer"

    def _route_after_tools(state: FlowState) -> str:
        return "finalize_answer" if state.get("done") else "lead_agent"

    g = StateGraph(FlowState)
    g.add_node("brief_plan", brief_plan_node)
    g.add_node("lead_agent", lead_agent_node)
    g.add_node("lead_tools", lead_tools_node)
    g.add_node("finalize_answer", finalize_answer_node)

    entry = resume_from_node if resume_from_node in ("brief_plan", "lead_agent", "lead_tools", "finalize_answer") else "brief_plan"
    g.add_edge(START, entry)
    g.add_edge("brief_plan", "lead_agent")
    g.add_conditional_edges("lead_agent", _route_after_lead, {"lead_tools": "lead_tools", "finalize_answer": "finalize_answer"})
    g.add_conditional_edges("lead_tools", _route_after_tools, {"lead_agent": "lead_agent", "finalize_answer": "finalize_answer"})
    g.add_edge("finalize_answer", END)
    return g.compile(), metrics


def restore_state_from_checkpoint(cp: dict[str, Any]) -> FlowState:
    return FlowState(
        question=cp.get("question", ""),
        brief=cp.get("brief") or {},
        hypotheses=cp.get("hypotheses") or [],
        rejected_clues=cp.get("rejected_clues") or [],
        messages=messages_from_dict(cp.get("messages") or []),
        summary_text=cp.get("summary_text", ""),
        known_aliases=cp.get("known_aliases") or {},
        subagent_results=cp.get("subagent_results") or [],
        final_answer=cp.get("final_answer", ""),
        rationale=cp.get("rationale", ""),
        citation_ids=cp.get("citation_ids") or [],
        constraint_checklist=cp.get("constraint_checklist") or [],
        chain_complete=bool(cp.get("chain_complete", False)),
        done=bool(cp.get("done", False)),
        budget_reason=cp.get("budget_reason", ""),
        lead_round=int(cp.get("lead_round", 0)),
        revision_log=cp.get("revision_log") or [],
        mentor_reviews=cp.get("mentor_reviews") or [],
        mentor_guidance=cp.get("mentor_guidance", ""),
        mentor_drift_streak=int(cp.get("mentor_drift_streak", 0)),
        mentor_last_status=cp.get("mentor_last_status", ""),
    )
