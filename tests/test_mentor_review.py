"""离线验证老师分级审查、跨轮缺口和选择性修订，不依赖真实搜索或模型。"""
from copy import deepcopy

import pytest

from deepsearch_flow.graph import _build_live_checklist
from deepsearch_flow.ledger import apply_ledger_ops, dependencies, next_id, register_hypothesis
from deepsearch_flow.mentor import dedupe_issues, review_round, update_issues
from deepsearch_flow.schemas import HypothesisItem
from deepsearch_flow.tools.citations import CitationRegistry


def fact(i, *parents):
    return HypothesisItem(id=f"H{i}", claim=f"结论{i}", mapped_constraint="条件", status="verified",
                          depends_on=list(parents), citation_ids=[f"C{i}"], evidence=f"旧证据{i}").model_dump()


def registry():
    c = CitationRegistry()
    for i in range(1, 9):
        c.add(url=f"https://example.org/{i}", quote=f"摘录-{i}", verified=True)
    return c


OK = dict(on_track="on_track", cause="progress", reason="解决了一项新约束")
DOUBT = dict(op="demote", target_id="H1", reason="文章中两个同名实体被混用")
CONFLICT = dict(on_track="drifting", cause="entity_mismatch", reason="主体不同", ledger_ops=[DOUBT])


async def run(*responses, items=None, previous=None, before=None, budget=True, rejected=None):
    prompts = []
    answers = iter(responses)
    previous = previous or {}

    async def ask(prompt):
        prompts.append(prompt)
        value = next(answers)
        if isinstance(value, Exception):
            raise value
        return value

    h, r, review = await review_round(
        ask=ask, can_diagnose=lambda: budget, constraints=["条件"], question="问题",
        summary="", previous_items=(items or []) if before is None else before, hypotheses=items or [],
        rejected_clues=rejected or [], citations=registry(), history=[], reviews=[previous],
        facts=dict(new_citation_ids=["C8"], source_errors=[{"source": "timeout"}], tool_calls=10),
        round_no=previous.get("round", 0) + 1, prev_streak=previous.get("streak", 0))
    assert len(prompts) == len(responses)
    return h, r, review, prompts


async def test_light_pass_revises_even_without_intervention_and_adds_ranked_pending():
    suggestion = dict(claim="候选甲", anchor_constraint="条件", suggested_query="搜甲", confidence=2,
                      scope_reduction=4, verifiability=5, score_reason="能排除多数候选")
    high = dict(suggestion, claim="候选乙", confidence=5)
    news = dict(OK, ledger_ops=[dict(op="replace", target_id="H1", reason="原文有更正",
                                   citation_ids=["C8"], new_claim="新结论")],
                recommended_next=[dict(high, claim="死路"), dict(high, claim="新结论"), high, high, suggestion])
    h, rejected, rec, _ = await run(news, items=[fact(1)], rejected=[dict(pattern="死路")])
    assert not rec["diagnosed"] and not rec["intervened"] and not rec["guidance"]
    assert [x["claim"] for x in h] == ["新结论", "候选乙", "候选甲"]
    assert all(x["status"] == "pending" and x["proposed_by"] == "mentor" for x in h[1:])
    first = rec["applied_ops"][0]
    assert first["before"][0]["citation_ids"] == ["C1"] and first["after"][0]["citation_ids"] == ["C8"]
    h, _, again, _ = await run(news, items=h, rejected=rejected, previous=rec)
    assert not again["applied_ops"] and len(h) == 3


async def test_lack_of_evidence_then_repeated_no_progress_despite_new_citations():
    first = dict(on_track="stalled", cause="missing_evidence", reason="没有证据", open_issues=["同名未核实"])
    _, _, r1, _ = await run(first)
    assert r1["streak"] == 1 and not r1["intervened"]
    _, _, r2, prompts = await run(dict(first, cause="stagnation", open_issues=[]),
                                   dict(reason="反复验证相同事实", guidance="改查别名"), previous=r1)
    assert "同名未核实" in prompts[0] and "摘录-8" in prompts[0]
    assert r2["diagnosed"] and r2["intervened"] and r2["guidance"] == "改查别名"
    assert r2["open_issues"] == ["同名未核实"]
    resolved = dict(issue="同名未核实", reason="同一条原文明确列出两种名字", citation_ids=["C8"])
    _, _, r3, _ = await run(dict(OK, resolved_issues=[dict(resolved, citation_ids=["C8", "C99"])]), previous=r2)
    # v0.8.0 A4: 伪引用无法关闭 open_issues 且无新定论假设时，不得将停滞计数 streak 假清零
    assert r3["streak"] == 2 and r3["open_issues"]
    _, _, r4, _ = await run(dict(OK, resolved_issues=[resolved]), previous=r3)
    assert r4["streak"] == 0 and not r4["open_issues"] and r4["resolved_issues"] == [resolved]


async def test_method_failure_is_not_counterevidence():
    h, r, rec, _ = await run(dict(on_track="stalled", cause="method_failure", reason="源超时"),
                              dict(reason="来源不可达", guidance="换来源"), items=[fact(1)])
    assert rec["diagnosed"] and not rec["intervened"] and not rec["guidance"]
    assert "换来源" in rec["method_advice"]
    assert h == [fact(1)] and not r


async def test_immediate_correction_independent_evidence_and_transitive_recheck():
    items = [fact(1), fact(2, "H1"), fact(3, "H2"), dict(fact(4), parent_id="H1")]
    original = deepcopy(items)
    answer = dict(reason="同名错位", guidance="回查原题的主体", dependent_reviews=[
        dict(target_id="H2", decision="independent", citation_ids=["C2"], relevant=False, reason="原文独立成立"),
        dict(target_id="H3", decision="dependent", reason="仍依赖原来的主体"),
        dict(target_id="H4", decision="dependent", reason="无关误操作")])
    h, _, rec, prompts = await run(CONFLICT, answer, items=items)
    assert rec["intervened"] and rec["streak"] == 1 and rec["affected"] == ["H2", "H3"]
    assert "摘录-2" in prompts[1] and "摘录-3" in prompts[1] and "摘录-2" not in prompts[0]
    assert items == original and [x["status"] for x in h] == ["pending", "verified", "pending", "verified"]
    assert h[1]["needs_relevance_check"] and not h[1]["depends_on"] and h[3] == original[3]
    assert dependencies(["H2"], h) is None and dependencies(["H4"], h) == ["H4"]
    assert _build_live_checklist(["条件"], [h[1]], [])[0]["status"] == "unverified"
    assert h[2]["citation_ids"] == ["C3"] and h[2]["demote_count"] == 0
    assert [op["op"] for op in rec["applied_ops"]] == ["demote", "recheck", "recheck"]


@pytest.mark.parametrize("budget", [False, True])
async def test_deep_failure_keeps_edits_retries_unresolved_and_preserves_old_evidence(budget):
    responses = [CONFLICT] + ([TimeoutError()] if budget else [])
    h, _, rec, _ = await run(*responses, budget=budget, items=[fact(1), fact(2, "H1")])
    assert rec["errors"] and not rec["diagnosed"] and rec["intervened"]
    assert h[0]["status"] == "pending" and h[1]["review_required"] and h[1]["evidence"] == "旧证据2"
    keep = dict(target_id="H2", decision="independent", citation_ids=["C2"], relevant=True, reason="原文直接证明")
    h, _, _, _ = await run(OK, dict(reason="确认", dependent_reviews=[keep]), items=h, previous=rec)
    assert h[1]["status"] == "verified" and not h[1]["review_required"] and not h[1]["depends_on"]


async def test_missing_light_verdict_preserves_issues_streak_and_does_not_claim_success():
    prev = {"phase": "watch", "open_issues": ["时间待查"], "streak": 1}
    h, _, rec, _ = await run({"ledger_ops": [DOUBT]}, items=[fact(1)], previous=prev)
    assert rec["errors"] and rec["on_track"] == "unavailable" and h == [fact(1)]
    assert rec["open_issues"] == ["时间待查"] and rec["streak"] == 1


async def test_reverification_cannot_bypass_invalid_parent_or_use_unrelated_citation():
    items = [dict(fact(1), status="pending"), fact(2, "H1")]
    invalid = dict(target_id="H2", decision="independent", citation_ids=["C1"], relevant=True, reason="误用上游")
    h, _, rec, _ = await run(OK, dict(reason="复核", dependent_reviews=[invalid]), items=items)
    assert rec["affected"] == ["H2"] and h[1]["review_required"] and h[1]["status"] == "pending"


async def test_parent_correction_in_diagnosis_keeps_newly_affected_items_for_next_round():
    items = [fact(1), fact(2, "H1")]
    change = dict(op="replace", target_id="H1", new_claim="更正主体", reason="原文纠错", citation_ids=["C8"])
    h, _, rec, _ = await run(dict(OK, diagnose=True), dict(reason="更正", ledger_ops=[change]), items=items)
    assert h[0]["claim"] == "更正主体" and h[1]["status"] == "pending" and h[1]["review_required"]
    assert rec["affected"] == ["H2"] and rec["applied_ops"][-1]["decision"] == "unresolved"


async def test_direct_upstream_change_can_trigger_review_even_when_light_review_is_normal():
    old = [fact(1), fact(2, "H1")]
    items = [dict(fact(1), status="discarded"), fact(2, "H1")]
    h, _, rec, _ = await run(OK, dict(reason="前提失效", dependent_reviews=[
        dict(target_id="H2", decision="dependent", reason="没有独立证据")]), items=items, before=old)
    assert rec["diagnosed"] and rec["affected"] == ["H2"] and not rec["intervened"]
    assert h[1]["status"] == "pending" and not h[1]["review_required"]


def test_merge_preserves_edges_and_ids_and_rejects_invalid_mutations():
    items = [fact(1), fact(2, "H1"), fact(3, "H2"), fact(4), fact(5, "H4")]
    combine = dict(op="merge", target_ids=["H1", "H3"], new_claim="合并", reason="合并理由")
    replace = dict(op="replace", target_id="H1", new_claim="新", citation_ids=["C1"], reason="更正")
    h, _, log = apply_ledger_ops(
        hypotheses=items, rejected_clues=[], citations=registry(), round_no=3,
        ops=[combine, dict(replace, depends_on=["H3"]), dict(replace, citation_ids=["C1", "C99"]),
             dict(replace, reason=""), dict(combine, target_ids=["H4", "H99"]), dict(combine, target_ids=["H1", "H4"])])
    assert len(log) == 1 and log[0]["target_ids"] == ["H1", "H4"]
    assert h[-1]["depends_on"] == ["H1"] and next_id(h[:-1], log) == "H5"
    assert {x["id"] for x in log[0]["before"]} == {"H1", "H4", "H5"}
    assert items[4]["depends_on"] == ["H4"] and dependencies(["H99"], items) is None


def test_update_issues_dedupes_paraphrased_repeats_and_closes_normalized():
    reg = registry()
    prev = [
        "事件发生年份尚未由“大型计算机在多所大学实验室应用”独立锁定；PDP-10 部署年份未证实",
        "航天器命名年份与宇航员新类别年份不一致（1976 vs 1978）",
    ]
    # 换用「」引号、去空格与微调尾词后，不应重复累加；用标准化引号匹配应成功关闭
    obj = {
        "open_issues": [
            "事件发生年份尚未由「大型计算机在多所大学实验室应用」独立锁定；PDP-10部署年份未证实",
            "事件发生年份尚未由“大型计算机在多所大学实验室应用”这一线索独立锁定；PDP-10在多所大学实验室的部署年份未证实",
            "完全不同的另一条新缺口：机构成立于哪一年尚无官方出处",
        ],
        "resolved_issues": [
            {
                "issue": "航天器命名年份与宇航员新类别年份不一致(1976 vs 1978)",
                "citation_ids": ["C1"],
                "reason": "已确认两个独立时间锚点",
            }
        ],
    }
    active, closed = update_issues(prev, obj, reg)
    assert len(closed) == 1
    assert len(active) == 2
    assert any("PDP-10" in x for x in active)
    assert any("机构成立于哪一年" in x for x in active)
    assert len(dedupe_issues(active + [active[0].replace("“", "「").replace("”", "」")])) == 2


def test_register_hypothesis_dedupes_lead_and_blocks_rejected():
    items = []
    rejected = [{"pattern": "旧错误方向A", "reason": "已证伪"}]
    h1, err1 = register_hypothesis(
        items=items, rejected=rejected, history=[],
        claim="某蛋白与目标因子存在直接物理互作（而非遗传拮抗）",
        mapped_constraint="条件1", suggested_query="protein interaction", proposed_by="mentor",
    )
    assert h1 is not None and err1 == "" and h1["id"] == "H1"
    h_dup, err_dup = register_hypothesis(
        items=items, rejected=rejected, history=[],
        claim="某蛋白与目标因子存在直接物理互作(而非 遗传拮抗)",
        mapped_constraint="条件1", suggested_query="protein interaction", proposed_by="lead",
    )
    assert h_dup is None and "重复" in err_dup and len(items) == 1
    h_rej, err_rej = register_hypothesis(
        items=items, rejected=rejected, history=[],
        claim="验证旧错误方向A是否成立",
        mapped_constraint="条件1", suggested_query="test", proposed_by="lead",
    )
    assert h_rej is None and "死胡同" in err_rej and len(items) == 1


def test_dedupe_issues_merges_parenthetical_paraphrases():
    a = "互作集合存在两套不一致来源（来源甲6条 vs 文献2条），二者未交叉核对，差集判定可能受影响"
    b = "互作集合两套来源存在不一致，二者未交叉核对，差集判定可能受影响"
    assert len(dedupe_issues([a, b])) == 1


async def test_mentor_progress_guard_catches_zero_gain_round():
    # 有未决缺口且本轮零新引用、零账本变化、零关闭缺口时，即使模型自评 progress 也必须纠正为 stagnation
    prev = {"phase": "watch", "round": 1, "open_issues": ["核心桥接缺口未闭合"], "streak": 1}

    async def ask(_prompt):
        return {"on_track": "on_track", "cause": "progress", "reason": "空转但模型误判为进展"}

    _, _, rec = await review_round(
        ask=ask, can_diagnose=lambda: False, constraints=["条件"], question="问题",
        summary="", previous_items=[fact(1)], hypotheses=[fact(1)],
        rejected_clues=[], citations=registry(), history=[], reviews=[prev],
        facts=dict(new_citation_ids=[], source_errors=[], tool_calls=0),
        round_no=2, prev_streak=1,
    )
    assert rec["cause"] == "stagnation" and rec["on_track"] == "stalled"
    assert rec["streak"] == 2 and rec["intervened"] is True


async def test_v080_streak_hold_when_open_issues_do_not_shrink():
    # 有新引用且模型自评 progress，但 open_issues 未关闭且无新假设定论 → streak 保留不假清零
    prev = {"phase": "watch", "round": 1, "open_issues": ["核心缺口A"], "streak": 1}

    async def ask(_prompt):
        return {"on_track": "on_track", "cause": "progress", "reason": "仅补充了旧候选侧面细节",
                "open_issues": ["核心缺口A", "新发现缺口B"]}

    _, _, rec = await review_round(
        ask=ask, can_diagnose=lambda: False, constraints=["条件"], question="问题",
        summary="", previous_items=[fact(1)], hypotheses=[fact(1)],
        rejected_clues=[], citations=registry(), history=[], reviews=[prev],
        facts=dict(new_citation_ids=["C8"], source_errors=[], tool_calls=4, query_lang_counts={"zh": 1, "en": 3}),
        round_no=2, prev_streak=1,
    )
    assert rec["streak"] == 1 and len(rec["open_issues"]) == 2
    assert rec["facts"]["query_lang_counts"] == {"zh": 1, "en": 3}


def test_v082_register_hypothesis_blocks_replaced_old_claim():
    items = [dict(fact(1), claim="更正后的部分满足陈述")]
    history = [
        {
            "round": 5,
            "op": "replace",
            "target_id": "H1",
            "old_claim": "容易误导的原旧表述 X",
            "before": [{"id": "H1", "claim": "容易误导的原旧表述 X"}],
        }
    ]
    item, err = register_hypothesis(
        items=items, rejected=[], history=history,
        claim="容易误导的原旧表述 X", mapped_constraint="条件", suggested_query="q", proposed_by="lead",
    )
    assert item is None and "改写" in err and len(items) == 1
