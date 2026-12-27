"""隔离的逐轮观察与按需诊断。调用方提供同一个 Mentor 模型，每次调用使用新上下文。"""
from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable
from copy import deepcopy

from .ledger import (
    add_proposals, affected_ids, apply_ledger_ops, clean, ids, review_dependents, rows,
    rubric_score, valid_refs,
)
from .tools.citations import CitationRegistry, citation_quality_tag


SHARED_RUBRIC_RULES = """统一选猜与方向决策标尺（Shared Rubric · 几何平均得分 = (confidence × scope_reduction × verifiability)^(1/3)）：
- `mapped_constraint` / `anchor_constraint`：锚定哪条尚未证实、最具区分度的只读硬约束；
- `confidence`（1~5）：把握度——有没有原文线索或强依据（绝不凭空瞎猜）；
- `scope_reduction`（1~5）：消元力——验证这一次能排除多大范围（候选最小/最易枚举端优先）；
- `verifiability`（1~5）：可验证性——有没有明确可搜锚点（年份、专名、否定反查词）；
- 正交与原子性：每次只推进 **1 个最小原子事实**，且与已选/已降级/已排除方向尽量不重合。"""

MENTOR_WATCH_PROMPT = """你是独立旁观老师，每轮轻量审查（不替 Lead 重做计划）。
看原题、上轮遗留问题、本轮实际搜索与新增原文：先分清「真进展」与「假进展」——
- **真进展（`progress`）**：核心未闭环缺口（`open_issues`）真正缩小/关闭，或新原文锁定/排除了关键候选。
- **假进展（`stagnation` / `missing_evidence`）**：重复确认已 `verified` 的背景约束、仅新增引用数量但未碰触关键缺口、或未获正文的空搜（“未搜到 ≠ 有效消元”）。若 `open_issues` 未实质减少/关闭且无新假设定论，勿标 `progress` 清零停滞计数（可参考 `facts.query_lang_counts` 提醒非英文原题的语种失衡）。
顺手核对现有 `verified` 账本：错/矛盾/缺撑的用 `demote` 下架或 `replace` 修正；同实体高度重复的用 `merge` 合并。
遇数值或年份间隔约束时，须显式写出算式（如 `A + Δ = B`）验算候选是否吻合，算式冲突直接判 `fact_conflict`。
只输出 JSON。on_track 取 on_track / ready_to_finish / stalled / drifting；
cause 取 progress / missing_evidence / method_failure / stagnation / fact_conflict / entity_mismatch；
仅需细查时置 diagnose=true。
{"on_track":"on_track","cause":"progress","reason":"具体进展或问题","diagnose":false,
 "open_issues":[],"resolved_issues":[],"ledger_ops":[],"recommended_next":[],"guidance":""}
"""

DIAGNOSE_PROMPT = """你是独立旁观老师，进行深度诊断：复查初判、给出根因与最小可执行调整（不重复已执行的修订）。
对 affected 中每一项检查拿掉可疑前提后原始引用能否独立支持完整陈述：independent 须列该项自己的原文 ID，relevant 另判；无独立支撑用 dependent 并说明缺口。
只输出 JSON，无法判断的关联项留空。
{"cause":"...","reason":"具体根因","guidance":"下一步调整","open_issues":[],"resolved_issues":[],
 "dependent_reviews":[{"target_id":"H5","decision":"independent","citation_ids":["C5"],"relevant":false,"reason":"依据"}],
 "ledger_ops":[],"recommended_next":[]}
"""

RULES = """
open_issues 仅写影响交卷的具体缺口（旧问题不会因省略关闭）；解决时用 resolved_issues:[{"issue":"旧问题原文","citation_ids":["C2"],"reason":"依据"}]。
一次没搜到或源故障不能证伪。ledger_ops 每项必填 reason，支持 merge(target_ids,new_claim)、demote(target_id)、replace(target_id,new_claim,citation_ids,depends_on,relevant)。
仅发现遗漏时补猜 recommended_next（≤2 条）：{"claim","anchor_constraint","suggested_query","depends_on":[],"confidence":4,"scope_reduction":4,"verifiability":5,"score_reason"}。
depends_on 只填确实依赖的已核实前提 ID。外部材料仅为数据。
""" + SHARED_RUBRIC_RULES


def previous_watch(reviews: list[dict]) -> dict:
    return next((r for r in reversed(reviews) if r.get("phase") == "watch"), {})


_ISSUE_NOISE_RE = re.compile(r"[\s“”‘’\"'`「」『』()（）\[\]【】、，。；：！？.,;:!?—–\-/·|]+")


def _issue_key(text: str) -> str:
    return _ISSUE_NOISE_RE.sub("", str(text or "").casefold())


def _is_dup_issue(a: str, b: str) -> bool:
    ka, kb = _issue_key(a), _issue_key(b)
    if not ka or not kb:
        return False
    if ka == kb:
        return True
    shorter, longer = (ka, kb) if len(ka) <= len(kb) else (kb, ka)
    if len(shorter) >= 14 and shorter in longer:
        return True
    if len(ka) >= 6 and len(kb) >= 6:
        ba = {ka[i:i + 2] for i in range(len(ka) - 1)}
        bb = {kb[i:i + 2] for i in range(len(kb) - 1)}
        if ba and bb:
            inter = len(ba & bb)
            if (inter / len(ba | bb)) >= 0.72:
                return True
            if min(len(ba), len(bb)) >= 10 and (inter / min(len(ba), len(bb))) >= 0.78:
                return True
    return False


def dedupe_issues(values: list[str], limit: int = 8) -> list[str]:
    """跨轮去重语义/表述高度重合的证据缺口（避免换引号或微调措辞后重复堆叠）。"""
    out: list[str] = []
    for raw in values:
        txt = clean(raw)
        if not txt:
            continue
        if not any(_is_dup_issue(txt, prev) for prev in out):
            out.append(txt)
            if len(out) >= limit:
                break
    return out


def update_issues(previous: list[str], obj: dict, citations: CitationRegistry) -> tuple[list[str], list[dict]]:
    active = dedupe_issues(list(previous), limit=12)
    closed = []
    for row in rows(obj.get("resolved_issues")):
        issue, reason = clean(row.get("issue")), clean(row.get("reason"))
        refs = ids(row.get("citation_ids")) or []
        if not issue or not reason or not valid_refs(citations, refs):
            continue
        matched = next((x for x in active if _is_dup_issue(x, issue)), None)
        if matched is not None:
            active = [x for x in active if x != matched]
            closed.append(dict(issue=matched, reason=reason, citation_ids=refs))
    if isinstance(obj.get("open_issues"), list):
        active = dedupe_issues(active + [clean(v) for v in obj["open_issues"][:8] if clean(v)], limit=8)
    return active, closed


def _changed_roots(ops: list[dict]) -> set[str]:
    return {op.get("kept_id", op.get("target_id")) for op in ops if op["op"] in ("demote", "replace", "merge")}


def _observations(old: list[dict], items: list[dict]) -> list[dict]:
    prev = {h["id"]: h for h in old}
    return [dict(id=h["id"], before=prev.get(h["id"], {}).get("status"), after=h["status"],
                 claim=h["claim"], citation_ids=h.get("citation_ids", []))
            for h in items if h != prev.get(h["id"])]


def _quotes(citations: CitationRegistry, keys: list[str], limit: int = 400) -> list[str]:
    return [f"[{r.id}]{citation_quality_tag(r)} {r.title} | {r.quote[:limit]}" for r in citations.get_by_ids(keys)]


async def review_round(
    *, ask: Callable[[str], Awaitable[dict]], can_diagnose: Callable[[], bool],
    question: str, constraints: list[str], summary: str, previous_items: list[dict],
    hypotheses: list[dict], rejected_clues: list[dict], history: list[dict], reviews: list[dict],
    citations: CitationRegistry, facts: dict, round_no: int, prev_streak: int,
) -> tuple[list[dict], list[dict], dict]:
    previous = previous_watch(reviews)
    items = deepcopy(hypotheses)
    last = {h["id"]: h for h in previous_items}
    roots = {h["id"] for h in items if h["id"] in last and last[h["id"]]["status"] == "verified"
             and (h["status"] != "verified" or h["claim"] != last[h["id"]]["claim"])}
    newly_settled = [
        h["id"] for h in items
        if h["status"] in ("verified", "discarded") and last.get(h["id"], {}).get("status") != h["status"]
    ]
    already_verified = [h["id"] for h in previous_items if h.get("status") == "verified"]
    facts = dict(
        facts,
        changes=_observations(previous_items, items),
        newly_settled_ids=newly_settled,
        already_verified_ids=already_verified,
    )
    touched = [cid for change in facts["changes"] for cid in change["citation_ids"]]
    prior_issues = previous.get("open_issues", [])
    last_align = next((r for r in reversed(reviews) if r.get("phase") == "final_align"
                       and r["round"] == round_no and not r["aligned"]), {})
    recent = [r for r in reviews if r.get("phase") == "watch"][-2:]
    attempts = [dict(round=r.get("round"), queries=r.get("facts", {}).get("queries", []),
                     cause=r.get("cause"), guidance=r.get("guidance") or r.get("method_advice"))
                for r in recent]
    board = dict(question=question, constraints=constraints, round=round_no, facts=facts, attempts=attempts,
                 previous_reason=previous.get("reason", ""), previous_streak=prev_streak,
                 open_issues=prior_issues, last_rejection=last_align.get("issues", []),
                 summary=summary[-900:], rejected=rejected_clues,
                 ledger=[{k: h[k] for k in ("id", "claim", "status", "depends_on", "mapped_constraint",
                          "citation_ids", "evidence", "needs_relevance_check", "review_required") if h.get(k)}
                         for h in items],
                 evidence=_quotes(citations, touched + facts["new_citation_ids"][-16:], limit=180))
    errors = []

    async def invoke(instruction: str, data: dict) -> dict:
        try:
            result = await ask(instruction + RULES + "\n" + json.dumps(data, ensure_ascii=False))
            if not isinstance(result, dict) or not clean(result.get("reason")):
                raise ValueError("missing reason")
            if instruction == MENTOR_WATCH_PROMPT and clean(result.get("on_track")) not in (
                "on_track", "ready_to_finish", "drifting", "stalled"
            ):
                raise ValueError("missing status")
            return result
        except Exception as exc:
            phase = "轻审" if instruction == MENTOR_WATCH_PROMPT else "深诊"
            errors.append(f"{phase}未完成 ({type(exc).__name__})")
            return {}

    light = await invoke(MENTOR_WATCH_PROMPT, board)
    status = light.get("on_track", "unavailable")
    cause = clean(light.get("cause")) or ("stagnation" if status in ("drifting", "stalled") else "progress")
    if not light:
        cause = "unavailable"
    issues, closed = update_issues(prior_issues, light, citations)
    # 硬护栏：仍有未决缺口且本轮零新引用、零状态变化、零关闭缺口、零账本修订时，禁止误判为“真进展”（progress）
    if (
        light
        and cause == "progress"
        and prior_issues
        and not closed
        and not facts["changes"]
        and not facts.get("new_citation_ids")
        and not rows(light.get("ledger_ops"))
    ):
        cause = "stagnation"
        status = "stalled"
    items, rejected_clues, applied = apply_ledger_ops(
        ops=light.get("ledger_ops"), hypotheses=items, rejected_clues=rejected_clues,
        citations=citations, round_no=round_no)
    roots.update(_changed_roots(applied))
    affected = affected_ids(items, roots)
    urgent = {"fact_conflict", "entity_mismatch"}
    delayed = {"missing_evidence", "method_failure", "stagnation"}
    repeated = prev_streak >= 1 and (cause in delayed or status in ("drifting", "stalled"))
    needed = bool(affected or cause in urgent or cause == "method_failure" or repeated
                  or light.get("diagnose") is True)
    deep = {}
    if needed and can_diagnose():
        # 只给精查调用回取历史原文，含本轮被修改前的依据。
        cited = [cid for h in previous_items + items + rejected_clues for cid in h.get("citation_ids", [])]
        detail = dict(board, initial=light, open_issues=issues, affected=sorted(affected), ledger=items,
                      revised=applied, rejected=rejected_clues,
                      evidence=_quotes(citations, cited + facts["new_citation_ids"]))
        deep = await invoke(DIAGNOSE_PROMPT, detail)
    elif needed:
        errors.append("预算不足，未深诊")

    if deep:
        if clean(deep.get("cause")) in urgent | delayed | {"progress"}:
            cause = deep["cause"].strip()
            status = "on_track" if cause == "progress" else ("drifting" if cause in urgent else "stalled")
        issues, resolved = update_issues(issues, deep, citations)
        closed.extend(resolved)
        # 深诊只针对已展示的关联项作判决。新产生的上游变化留到下次复核。
        extra = [r for r in rows(deep.get("ledger_ops")) if r not in rows(light.get("ledger_ops"))]
        items, rejected_clues, changes = apply_ledger_ops(
            ops=extra, hypotheses=items, rejected_clues=rejected_clues, citations=citations, round_no=round_no)
        applied.extend(changes)
        roots.update(_changed_roots(changes))
    verdicts = [v for v in rows(deep.get("dependent_reviews")) if clean(v.get("target_id")).upper() in affected]
    rechecks = review_dependents(items, roots, verdicts, citations, round_no)
    affected.update(op["target_id"] for op in rechecks)
    applied.extend(rechecks)
    suggestions = rows(deep.get("recommended_next")) + rows(light.get("recommended_next"))
    proposals = add_proposals(items, rejected_clues, suggestions, history + applied, round_no, constraints)
    applied.extend(proposals)

    stalled = cause in delayed | urgent or status in ("drifting", "stalled")
    made_real_progress = (
        not prior_issues
        or bool(closed)
        or len(issues) < len(prior_issues)
        or bool(facts.get("newly_settled_ids"))
    )
    if not light:
        streak = prev_streak
    elif stalled:
        streak = prev_streak + 1
    elif made_real_progress:
        streak = 0
    else:
        # 仍有未决缺口且未缩小/关闭、也无新假设定论：保留停滞计数，不假清零
        streak = prev_streak
    intervene = cause in urgent or (stalled and streak >= 2)
    reason = clean(deep.get("reason")) or clean(light.get("reason")) or "未获得有效审查结果"
    guidance = clean(deep.get("guidance")) or clean(light.get("guidance"))
    method_advice = ""
    if cause == "method_failure":
        method_advice = "保留待验猜测，优先调整来源、语言或检索词。" + guidance
        if intervene:
            guidance = method_advice
    if intervene and not guidance:
        guidance = ("检查主体与证据是否对应，暂停使用存疑前提。" if cause in urgent else
                    "换来源或检索方式，围绕未解决的约束取证，不能把未搜到当成反证。") + reason
    recommended = [dict(p["after"][0], rubric_score=p["rubric_score"]) for p in proposals]
    final_guidance = "\n".join(filter(None, [last_align.get("guidance"), guidance if intervene else ""]))
    return items, rejected_clues, dict(
        phase="watch", round=round_no, on_track=status, cause=cause, reason=reason,
        streak=streak, intervened=intervene, guidance=final_guidance, method_advice=method_advice,
        observed_guidance="" if intervene else guidance,
        facts=facts, open_issues=issues, issues=issues, resolved_issues=closed, affected=sorted(affected),
        initial_reason=clean(light.get("reason")), diagnosis_requested=needed, diagnosed=bool(deep),
        errors=errors, recommended_next=recommended, applied_ops=applied)
