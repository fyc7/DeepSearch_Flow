"""动态证据账本。只执行可核对的结构规则，语义判决来自 Mentor。"""
from __future__ import annotations

import re
from copy import deepcopy
from graphlib import CycleError, TopologicalSorter
from typing import Any

from .schemas import HypothesisItem
from .tools.citations import CitationRegistry

_CLAIM_NOISE_RE = re.compile(r"[\s“”‘’\"'`「」『』()（）\[\]【】、，。；：！？.,;:!?—–\-]+")


def _claim_key(value: str) -> str:
    return _CLAIM_NOISE_RE.sub("", str(value or "").casefold())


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


def clean(value: Any, limit: int = 240) -> str:
    return value.strip()[:limit] if isinstance(value, str) else ""


def rows(value: Any) -> list[dict]:
    return [x for x in value if isinstance(x, dict)] if isinstance(value, list) else []


def ids(value: Any) -> list[str] | None:
    if not isinstance(value, list) or not all(isinstance(x, str) and x.strip() for x in value):
        return None
    return list(dict.fromkeys(x.strip().upper() for x in value))


def valid_refs(citations: CitationRegistry, refs: list[str]) -> bool:
    records = citations.get_by_ids(refs)
    return bool(refs) and len(records) == len(set(refs)) and all(
        r.url.startswith(("http://", "https://")) and r.quote.strip() for r in records
    )


def next_id(hypotheses: list[dict], history: list[dict]) -> str:
    used = [h["id"] for h in hypotheses]
    for op in history:
        used.extend(op.get("target_ids", []))  # 合并后也不复用被收起的编号
    return "H" + str(1 + max((int(i[1:]) for i in used if i.startswith("H") and i[1:].isdigit()), default=0))


def dependencies(value: Any, hypotheses: list[dict]) -> list[str] | None:
    refs = ids(value)
    allowed = {h["id"] for h in hypotheses if h["status"] == "verified" and not h.get("needs_relevance_check")}
    return refs if refs is not None and set(refs) <= allowed else None


def _acyclic(items: list[dict]) -> bool:
    graph = {h["id"]: h.get("depends_on", []) for h in items}
    try:
        TopologicalSorter(graph).prepare()
    except CycleError:
        return False
    return all(set(parents) <= graph.keys() for parents in graph.values())


def _retry(h: dict) -> None:
    h.update(status="pending", retry_priority=True,
             attempts=min(h.get("attempts", 0), max(0, h.get("max_attempts", 3) - 1)))


def apply_ledger_ops(*, ops: list[dict], hypotheses: list[dict], rejected_clues: list[dict],
                     citations: CitationRegistry, round_no: int) -> tuple[list[dict], list[dict], list[dict]]:
    """只提交通过校验的修订，逐笔保存差异快照。"""
    applied = []
    rejected_clues = list(rejected_clues)
    for raw in rows(ops)[:6]:
        op = clean(raw.get("op")).lower()
        reason = clean(raw.get("reason"))
        refs = ids(raw.get("citation_ids", []))
        if not reason or refs is None or (refs and not valid_refs(citations, refs)):
            continue
        rec = dict(round=round_no, op=op, reason=reason, citation_ids=refs)
        if op == "rehabilitate":
            pattern = clean(raw.get("pattern")).casefold()
            if not pattern or not refs:
                continue
            exact = [r for r in rejected_clues if clean(r.get("pattern")).casefold() == pattern]
            matches = exact or [r for r in rejected_clues if pattern in clean(r.get("pattern")).casefold()]
            if len(matches) != 1:
                continue
            rejected_clues.remove(matches[0])
            applied.append(dict(rec, pattern=matches[0]["pattern"], before=matches, after=[]))
            continue

        items = deepcopy(hypotheses)
        index = {h["id"]: h for h in items}
        tid = clean(raw.get("target_id")).upper()
        target = index.get(tid)
        claim = clean(raw.get("new_claim"), 260)
        if op == "merge":
            targets = ids(raw.get("target_ids")) or []
            if len(targets) < 2 or not claim or any(index.get(t, {}).get("status") != "verified" for t in targets):
                continue
            keep = targets[0]
            merged = index[keep]
            union = list(dict.fromkeys(c for t in targets for c in index[t].get("citation_ids", [])))
            if not valid_refs(citations, union):
                continue
            parents = [p for t in targets for p in index[t].get("depends_on", []) if p not in targets]
            merged.update(claim=claim, citation_ids=union, evidence=reason, depends_on=list(dict.fromkeys(parents)),
                          needs_relevance_check=any(index[t].get("needs_relevance_check") for t in targets),
                          demote_count=max(index[t].get("demote_count", 0) for t in targets))
            items = [h for h in items if h["id"] not in targets[1:]]
            for h in items:
                if h.get("depends_on"):
                    h["depends_on"] = list(dict.fromkeys(keep if p in targets else p for p in h["depends_on"]))
                if h.get("parent_id") in targets:
                    h["parent_id"] = keep if h["id"] != keep else ""
            rec.update(target_ids=targets, kept_id=keep, new_claim=claim, citation_ids=union)
        elif op == "demote" and target and target["status"] == "verified":
            count = target.get("demote_count", 0) + 1
            target.update(demote_count=count, evidence=f"[老师标疑] {reason}", review_required=False)
            if count >= 2:
                target.update(status="stale", retry_priority=False)
            else:
                _retry(target)
            rec.update(target_id=tid, old_claim=target["claim"], demote_count=count,
                       auto_stale=count >= 2, evidence_missing=not refs)
        elif op == "replace" and target and claim and refs:
            parents = dependencies(raw.get("depends_on", target.get("depends_on", [])), items)
            if parents is None or tid in parents:
                continue
            rec.update(target_id=tid, old_claim=target["claim"], new_claim=claim)
            target.update(claim=claim, status="verified", citation_ids=refs, retry_priority=False,
                          evidence=f"[老师凭新证替换] {reason}", depends_on=parents, review_required=False,
                          needs_relevance_check=raw.get("relevant", True) is not True)
        else:
            continue
        if not _acyclic(items):
            continue
        before = {h["id"]: h for h in hypotheses}
        after = {h["id"]: h for h in items}
        rec["before"] = [deepcopy(h) for key, h in before.items() if after.get(key) != h]
        rec["after"] = [deepcopy(h) for key, h in after.items() if before.get(key) != h]
        if not rec["before"]:
            continue
        if op == "replace":
            citations.mark_verified(refs)
        hypotheses = items
        applied.append(rec)
    return hypotheses, rejected_clues, applied


def affected_ids(hypotheses: list[dict], roots: set[str]) -> set[str]:
    """只按声明的依赖找关联项。共用一篇文章或同属一个拆分任务都不能推出逻辑依赖。"""
    reached = set(roots)
    graph = {h["id"]: h.get("depends_on", []) for h in hypotheses}
    # 旧前提已失效后，下游可能在后续轮次才首次被核验。
    usable = {h["id"] for h in hypotheses if h["status"] == "verified" and not h.get("needs_relevance_check")}
    reached.update(p for parents in graph.values() for p in parents if p not in usable)
    for hid in TopologicalSorter(graph).static_order():
        if any(p in reached for p in graph.get(hid, [])):
            reached.add(hid)
    return {h["id"] for h in hypotheses if h.get("review_required") or
            (h["status"] == "verified" and any(p in reached for p in graph[h["id"]]))}


def review_dependents(items: list[dict], roots: set[str], verdicts: list[dict],
                      citations: CitationRegistry, round_no: int) -> list[dict]:
    affected = affected_ids(items, roots)
    decisions = {clean(v.get("target_id")).upper(): v for v in rows(verdicts)}
    log = []
    for h in items:
        key = h["id"]
        if key not in affected:
            continue
        prev = deepcopy(h)
        v = decisions.get(key, {})
        reason = clean(v.get("reason"))
        refs = ids(v.get("citation_ids")) or []
        if (v.get("decision") == "independent" and reason and valid_refs(citations, refs)
                and set(refs) <= set(h.get("citation_ids", []))):
            # 独立原文只证明事实。与当前问题的关联须另行确认。
            h.update(status="verified", citation_ids=refs, depends_on=[], retry_priority=False,
                     review_required=False, needs_relevance_check=v.get("relevant") is not True, evidence=reason)
            decision = "independent"
        else:
            if h["status"] == "verified":
                _retry(h)
            if v.get("decision") == "dependent" and reason:
                decision = "dependent"
                h["review_required"] = False
            else:
                decision, reason = "unresolved", "未得到有效的独立证据判定，暂缓作为前提，保留原证据"
                h["review_required"] = True
        if prev != h:
            log.append(dict(round=round_no, op="recheck", target_id=key, decision=decision, reason=reason,
                            citation_ids=h.get("citation_ids", []), before=[prev], after=[deepcopy(h)]))
    return log


def register_hypothesis(
    *,
    items: list[dict],
    rejected: list[dict],
    history: list[dict],
    claim: str,
    mapped_constraint: str = "",
    suggested_query: str = "",
    depends_on: Any = None,
    confidence: Any = 3,
    scope_reduction: Any = 3,
    verifiability: Any = 3,
    score_reason: str = "",
    proposed_by: str = "lead",
) -> tuple[dict | None, str]:
    """Lead 与 Mentor 共用的新增猜测唯一入口：统一做归一化去重、死胡同拦截、依赖校验与 ID 分配。"""
    clean_claim = clean(claim, 260)
    if not clean_claim:
        return None, "claim 不能为空"
    ck = _claim_key(clean_claim)
    for existing in items:
        if _claim_key(existing.get("claim", "")) == ck:
            return None, f"与已有猜测 {existing.get('id')} 重复，跳过新增"
    # v0.8.2: 拦截已经被老师 replace / merge 改写掉的历史旧表述，避免换皮绕过去重白验一轮
    for rec in history or []:
        op_name = str(rec.get("op") or "").lower()
        if op_name not in ("replace", "merge"):
            continue
        target_lbl = str(rec.get("kept_id") or rec.get("target_id") or ("/".join(rec.get("target_ids") or []))).strip()
        old_claims: list[str] = []
        if rec.get("old_claim"):
            old_claims.append(str(rec["old_claim"]))
        for b in (rec.get("before") or []):
            if isinstance(b, dict) and b.get("claim"):
                old_claims.append(str(b["claim"]))
        if any(_claim_key(oc) == ck for oc in old_claims if oc):
            verb = "合并" if op_name == "merge" else "改写"
            return None, f"该表述此前已被{verb}为 {target_lbl or '新条目'}，请勿重复提交"
    clean_query = clean(suggested_query, 180)
    qk = _claim_key(clean_query)
    for r in rejected:
        pat = _claim_key(r.get("pattern", ""))
        if pat and (pat in ck or (qk and pat in qk)):
            return None, f"命中已证伪死胡同：{r.get('pattern')}"
    parents = dependencies([] if depends_on is None else depends_on, items)
    if parents is None:
        return None, "depends_on 必须指向已核实且与本题相关的前提"
    item = HypothesisItem(
        id=next_id(items, history),
        claim=clean_claim,
        mapped_constraint=clean(mapped_constraint, 200),
        suggested_query=clean_query,
        depends_on=parents,
        proposed_by=proposed_by,
        confidence=_clamp_rubric(confidence, 3),
        scope_reduction=_clamp_rubric(scope_reduction, 3),
        verifiability=_clamp_rubric(verifiability, 3),
        score_reason=clean(score_reason, 140),
        status="pending",
    ).model_dump()
    items.append(item)
    return item, ""


def add_proposals(items: list[dict], rejected: list[dict], suggestions: list[dict],
                  history: list[dict], round_no: int, constraints: list[str]) -> list[dict]:
    """新方向永远从 pending 开始。每轮至多两项，复用 register_hypothesis 与 Lead 同权去重。"""
    added = []
    for raw in sorted(rows(suggestions), key=rubric_score, reverse=True):
        claim, query = clean(raw.get("claim")), clean(raw.get("suggested_query"))
        anchor, reason = clean(raw.get("anchor_constraint")), clean(raw.get("score_reason"))
        if (not all((claim, anchor, query, reason)) or anchor not in constraints
                or any(type(raw.get(k)) is not int for k in ("confidence", "scope_reduction", "verifiability"))):
            continue
        new, _ = register_hypothesis(
            items=items,
            rejected=rejected,
            history=history + added,
            claim=claim,
            mapped_constraint=anchor,
            suggested_query=query,
            depends_on=raw.get("depends_on", []),
            confidence=raw.get("confidence"),
            scope_reduction=raw.get("scope_reduction"),
            verifiability=raw.get("verifiability"),
            score_reason=reason,
            proposed_by="mentor",
        )
        if new is None:
            continue
        added.append(dict(round=round_no, op="propose", target_id=new["id"], reason=reason,
                          before=[], after=[deepcopy(new)], rubric_score=rubric_score(new)))
        if len(added) == 2:
            break
    return added
