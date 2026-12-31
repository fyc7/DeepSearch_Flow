from __future__ import annotations

import asyncio
from pathlib import Path

from langchain_core.messages import AIMessage

from deepsearch_flow.config import FlowConfig, GuardrailConfig, ModelSpec, RetrievalConfig
from deepsearch_flow.events import TraceEmitter, load_trace_events
from deepsearch_flow.graph import (
    _build_referenced_citations_text,
    apply_ledger_ops,
    rubric_score,
    validate_evidence_chain,
)
from deepsearch_flow.middlewares import BudgetGuard
from deepsearch_flow.runner import execute_run
from deepsearch_flow.schemas import Document, HypothesisItem, ResearchBrief, SearchResult
from deepsearch_flow.skills import SkillRegistry
from deepsearch_flow.subagents import verify_hypothesis_item
from deepsearch_flow.tools.citations import CitationRegistry
from deepsearch_flow.tools.search_tool import MultiSourceSearcher
from deepsearch_flow.workspace import RunWorkspace


class _FakeBoundLead:
    def __init__(self):
        self.calls = 0

    def bind_tools(self, tools):
        return self

    async def ainvoke(self, messages):
        self.calls += 1
        if self.calls == 1:
            return AIMessage(
                content=(
                    '{"core_question":"找冒险手游","answer_format":"游戏名",'
                    '"hard_constraints":["青屿代理冒险手游","武器与角色同名"],'
                    '"hypotheses":['
                    '{"id":"H1","claim":"River FPS 为 SkyHarbor 且 Luma 别名流萤","mapped_constraint":"武器与角色同名","suggested_query":"SkyHarbor Luma 流萤"},'
                    '{"id":"H2","claim":"武器是近战刀/匕首","mapped_constraint":"武器与角色同名","suggested_query":"SkyHarbor melee knife"},'
                    '{"id":"H3","claim":"应被简报阶段截断的第3条猜测","mapped_constraint":"青屿代理冒险手游"}'
                    '],"plan_steps":["2+1 节拍"],"done_criteria":["全链实证"]}'
                )
            )
        if self.calls == 2:
            # 同一轮发 2 个 verify_hypothesis（底层用 verifier，不算 subagent_runs）+ 1 个独立避让 explorer + 超额第4个 task
            return AIMessage(
                content="",
                tool_calls=[
                    {"id": "vh1", "name": "verify_hypothesis", "args": {"hypothesis_id": "H1"}},
                    {"id": "vh2", "name": "verify_hypothesis", "args": {"hypothesis_id": "H2"}},
                    {"id": "tk1", "name": "task", "args": {"agent_type": "explorer", "instruction": "盲区探索独立约束", "context_mode": "isolated"}},
                    {"id": "tk2", "name": "task", "args": {"agent_type": "explorer", "instruction": "slow_branch", "context_mode": "isolated"}},
                    {"id": "tk3", "name": "task", "args": {"agent_type": "verifier", "instruction": "核验星桥纪", "context_mode": "snapshot", "focus_entity": "星桥纪"}},
                    {"id": "tk4", "name": "task", "args": {"agent_type": "explorer", "instruction": "超额第4个任务", "context_mode": "isolated"}},
                ],
            )
        if self.calls == 3:
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "bad_sub",
                        "name": "submit_answer",
                        "args": {
                            "final_answer": "星桥纪",
                            "rationale": "缺一条约束先试试",
                            "citation_ids": ["C1"],
                            "constraint_checklist": [
                                {"constraint": "青屿代理冒险手游", "status": "verified", "evidence": "ok", "citation_id": "C1"},
                                {"constraint": "武器与角色同名", "status": "unverified", "evidence": "缺证", "citation_id": ""},
                            ],
                        },
                    }
                ],
            )
        return AIMessage(
            content="",
            tool_calls=[
                {
                    "id": "good_sub",
                    "name": "submit_answer",
                    "args": {
                        "final_answer": "星桥纪",
                        "rationale": "青屿代理《星桥纪》领航员流萤与 SkyHarbor 武器 Luma/流萤同名 [C1]",
                        "citation_ids": ["C1"],
                        "constraint_checklist": [
                            {"constraint": "青屿代理冒险手游", "status": "verified", "evidence": "青屿代理星桥纪", "citation_id": "C1"},
                            {"constraint": "武器与角色同名", "status": "verified", "evidence": "Luma 早期译名流萤", "citation_id": "C1"},
                        ],
                    },
                }
            ],
        )


class _FakeResumeLead:
    def bind_tools(self, tools):
        return self

    async def ainvoke(self, messages):
        return AIMessage(
            content="",
            tool_calls=[
                {
                    "id": "sub_r",
                    "name": "submit_answer",
                    "args": {
                        "final_answer": "星桥纪",
                        "rationale": "续跑验证通过 [C1]",
                        "citation_ids": ["C1"],
                        "constraint_checklist": [
                            {"constraint": "青屿代理冒险手游", "status": "verified", "evidence": "ok", "citation_id": "C1"},
                            {"constraint": "武器与角色同名", "status": "verified", "evidence": "ok", "citation_id": "C1"},
                        ],
                    },
                }
            ],
        )


class _FakeFlash:
    def bind_tools(self, tools):
        return self

    async def ainvoke(self, messages):
        text = "\n".join(str(getattr(m, "content", "")) for m in messages)
        if "slow_branch" in text:
            await asyncio.sleep(2.0)
            return AIMessage(content='{"summary":"too late"}')
        if "搜索结果重排过滤器" in text:
            return AIMessage(content='[{"index":1,"score":9.5,"reason":"权威条目"}]')
        if "严谨的事实提取专家" in text:
            return AIMessage(
                content='{"relevant":true,"bullets":["SkyHarbor 霰弹枪 Luma 国服称星烛，早期称流萤"],"aliases":["Luma: 星烛 / 流萤"],"quotes":["Luma 在中文语境中称星烛，早期译作流萤。"]}'
            )
        if "轻量猜测核验员" in text:
            if "(H2)" in text:
                return AIMessage(
                    content='{"verdict":"rejected","conflict_confirmed":true,"rejected_pattern":"SkyHarbor melee knife 同名流萤","summary":"原文明确否认近战刀名与目标角色相同","citation_ids":["C1"],"rewrite_queries":[]}'
                )
            return AIMessage(
                content='{"verdict":"supported","conflict_confirmed":false,"summary":"轻量快查通过，Luma 早期译名流萤 [C1]","citation_ids":["C1"],"rewrite_queries":[]}'
            )
        if any(getattr(m, "type", "") == "tool" for m in messages):
            if "verifier" in text:
                return AIMessage(
                    content='{"verdict":"supported","conflict_confirmed":false,"summary":"verifier 核验通过 [C1]","candidates":["星桥纪"],"aliases":{"Luma":["流萤"]},"citation_ids":["C1"],"rewrite_queries":[]}'
                )
            return AIMessage(
                content='{"summary":"探索盲区完成","candidates":["星烛"],"aliases":{"Luma":["星烛","流萤"]},"citation_ids":["C1"]}'
            )
        return AIMessage(
            content="",
            tool_calls=[{"id": "ws1", "name": "web_search", "args": {"query": "SkyHarbor Luma 流萤", "objective": "查别名"}}],
        )


class _FakeSearcher:
    def __init__(self, rows):
        self.name = "fake"
        self._rows = rows

    async def search_with_error(self, query):
        return self._rows, None

    async def search(self, query):
        return self._rows


class _FakeFetcher:
    async def fetch(self, url, query=None):
        return Document(
            url=url,
            title="SkyHarbor 武器条目",
            content="Luma 在中文语境中称星烛，早期译作流萤。青屿代理手游星桥纪角色也叫流萤。",
            fetcher="fake",
        )


def test_evidence_chain_gate():
    reg = CitationRegistry()
    reg.add(url="https://example.com/1", title="T", quote="原文引用", source_agent="verifier:1", verified=True)
    ok_bad, issues_bad, _ = validate_evidence_chain(
        constraint_checklist=[{"constraint": "A", "status": "verified", "evidence": "e", "citation_id": "C99"}],
        citation_ids=["C1"],
        citations=reg,
    )
    assert ok_bad is False and issues_bad

    ok_good, issues_good, _ = validate_evidence_chain(
        constraint_checklist=[{"constraint": "A", "status": "verified", "evidence": "e", "citation_id": "C1"}],
        citation_ids=["C1"],
        citations=reg,
    )
    assert ok_good is True and not issues_good

    # P0: 禁止缩水/改写只读 hard_constraints 清单偷渡过关
    ok_shrunk, issues_shrunk, norm_shrunk = validate_evidence_chain(
        constraint_checklist=[{"constraint": "A", "status": "verified", "evidence": "e", "citation_id": "C1"}],
        citation_ids=["C1"],
        citations=reg,
        required_constraints=["约束A原始完整表述", "约束B必须核验的最终目标"],
    )
    assert ok_shrunk is False
    assert len(issues_shrunk) == 2 and any("遗漏只读硬约束" in x for x in issues_shrunk)
    assert any(x["status"] == "unverified" and x["constraint"] == "约束B必须核验的最终目标" for x in norm_shrunk)


class _FakeMentorOk:
    async def ainvoke(self, messages):
        text = "\n".join(str(getattr(m, "content", "")) for m in messages)
        if "独立终审老师" in text:
            return AIMessage(content='{"aligned":true,"reason":"答问一致","issues":[],"guidance":""}')
        return AIMessage(content='{"on_track":"on_track","reason":"正常推进","guidance":"","ledger_ops":[]}')


async def test_2plus1_verifier_hypotheses_avoid_scope_and_live_snapshot(tmp_path: Path):
    cfg = FlowConfig(
        lead_model=ModelSpec(model="fake-lead", api_key="k", base_url="http://x"),
        flash_model=ModelSpec(model="fake-flash", api_key="k", base_url="http://x"),
        guardrails=GuardrailConfig(max_subagent_concurrency=3, max_explorers_per_round=3, subagent_timeout_s=0.4, max_total_steps=12),
        retrieval=RetrievalConfig(rerank_topk=2),
        runs_dir=tmp_path / "runs",
        skills_dir=Path(__file__).resolve().parents[1] / "skills",
        data_dir=Path(__file__).resolve().parents[1] / "data",
    )
    searcher = MultiSourceSearcher(
        [_FakeSearcher([SearchResult(title="SkyHarbor 武器条目", url="https://example.com/luma", snippet="Luma 星烛 流萤", source="fake")])]
    )

    summary = await execute_run(
        cfg=cfg,
        question="这款冒险手游的名字是什么？",
        question_id="Q4",
        ground_truth="星桥纪",
        run_id="base_run",
        lead_llm=_FakeBoundLead(),
        flash_llm=_FakeFlash(),
        mentor_llm=_FakeMentorOk(),
        searcher=searcher,
        fetcher=_FakeFetcher(),
    )
    assert summary.status == "completed"
    assert summary.final_answer == "星桥纪"
    assert summary.exact_match is True
    assert summary.citation_ok is True
    assert summary.chain_complete is True
    # 简报阶段只留 ≤2 条正交猜测；2 条 verifier 核验不算 subagent_runs；4 条 task 中第 4 条被限流截断
    assert len(summary.hypotheses) == 2
    assert summary.hypothesis_checks == 2
    assert summary.subagent_runs == 3
    assert {h["id"]: h["status"] for h in summary.hypotheses} == {"H1": "verified", "H2": "discarded"}
    assert any("SkyHarbor melee knife" in x.get("pattern", "") for x in summary.rejected_clues)

    ws = RunWorkspace(cfg.runs_dir, "base_run")
    events = load_trace_events(ws.trace_path)
    # 验证运行中实时发出 progress_snapshot（供 UI 边跑边展示约束/猜测绿灯）
    snaps = [e for e in events if e.get("type") == "progress_snapshot"]
    assert len(snaps) >= 2
    # 验证独立 explorer 收到了本轮 2 条猜测作为临时避让范围
    exp_starts = [e for e in events if e.get("type") == "subagent_start" and e.get("data", {}).get("agent_type") == "explorer"]
    assert exp_starts and len(exp_starts[0]["data"]["avoid_scope"]) == 2
    assert ws.load_subagent_artifact("r1_s2_exp")["result"]["status"] == "timed_out"

    resumed = await execute_run(
        cfg=cfg,
        question="这款冒险手游的名字是什么？",
        question_id="Q4",
        ground_truth="星桥纪",
        run_id="resumed_run",
        parent_run_id="base_run",
        resume_checkpoint_step="02_after_lead_r1",
        lead_llm=_FakeResumeLead(),
        flash_llm=_FakeFlash(),
        mentor_llm=_FakeMentorOk(),
        searcher=searcher,
        fetcher=_FakeFetcher(),
    )
    assert resumed.status == "completed"
    assert resumed.chain_complete is True
    assert resumed.hypothesis_checks == 2


async def test_discard_gate_rewrite_and_stale_after_3_attempts(tmp_path: Path):
    """验证：① 无确凿冲突引用时代码拦截 rejected 误杀；② 保留改写查询；③ 尝试满 3 次转 stale 而非 discarded。"""
    class _NoProofRejectFlash:
        def bind_tools(self, tools):
            return self

        async def ainvoke(self, messages):
            text = "\n".join(str(getattr(m, "content", "")) for m in messages)
            if "搜索结果重排过滤器" in text:
                return AIMessage(content='[{"index":1,"score":9.5,"reason":"权威"}]')
            if "严谨的事实提取专家" in text:
                return AIMessage(content='{"relevant":true,"bullets":["Arpad Elo 为国际象棋创建 Elo"],"aliases":[],"quotes":["Arpad Elo created the Elo rating system for chess."]}')
            if "轻量猜测核验员" in text:
                return AIMessage(
                    content='{"verdict":"rejected","conflict_confirmed":false,"summary":"某款游戏里没查到","citation_ids":[],"rewrite_queries":["青屿 冒险手游 角色 流萤","SkyHarbor 译名 流萤"]}'
                )
            if any(getattr(m, "type", "") == "tool" for m in messages):
                return AIMessage(
                    content='{"verdict":"rejected","conflict_confirmed":false,"summary":"某款游戏里没查到","candidates":[],"aliases":{},"citation_ids":[],"rewrite_queries":["青屿 冒险手游 角色 流萤","SkyHarbor 译名 流萤"]}'
                )
            return AIMessage(content="", tool_calls=[{"id": "w1", "name": "web_search", "args": {"query": "q1"}}])

    ws = RunWorkspace(tmp_path / "runs", "gate_test")
    em = TraceEmitter(ws.trace_path, "gate_test")
    # 默认已关闭第 3 次升档深度 verifier（瘦身默认）；本用例显式开启开关以保持回归覆盖
    assert RetrievalConfig().hyp_escalate_to_verifier is False
    cfg = FlowConfig(
        lead_model=ModelSpec(model="fake", api_key="k", base_url="http://x"),
        flash_model=ModelSpec(model="fake", api_key="k", base_url="http://x"),
        retrieval=RetrievalConfig(hyp_escalate_to_verifier=True),
        runs_dir=tmp_path / "runs",
        skills_dir=Path(__file__).resolve().parents[1] / "skills",
        data_dir=Path(__file__).resolve().parents[1] / "data",
    )
    searcher = MultiSourceSearcher(
        [_FakeSearcher([SearchResult(title="T", url="https://example.com/x", snippet="s", source="fake")])]
    )
    cits = CitationRegistry()
    budget = BudgetGuard(cfg.guardrails)
    skills = SkillRegistry(cfg.skills_dir)
    brief = ResearchBrief(hard_constraints=["H"])
    h = HypothesisItem(id="H9", claim="待核猜测", max_attempts=3)

    h1, _, _, rej1, def1 = await verify_hypothesis_item(
        hypothesis=h, query="q1", question="Q", brief=brief, snapshot_summary="", known_aliases={},
        cfg=cfg, flash_llm=_NoProofRejectFlash(), searcher=searcher, fetcher=_FakeFetcher(), skills=skills,
        citations=cits, workspace=ws, emitter=em, budget=budget, token_sink=lambda _: None,
    )
    assert h1.status == "pending" and h1.attempts == 1 and rej1 is None and def1 is None
    assert len(h1.rewrite_queries) == 2

    h2, _, _, rej2, def2 = await verify_hypothesis_item(
        hypothesis=h1, query="q2", question="Q", brief=brief, snapshot_summary="", known_aliases={},
        cfg=cfg, flash_llm=_NoProofRejectFlash(), searcher=searcher, fetcher=_FakeFetcher(), skills=skills,
        citations=cits, workspace=ws, emitter=em, budget=budget, token_sink=lambda _: None,
    )
    assert h2.status == "pending" and h2.attempts == 2 and rej2 is None and def2 is None

    h3, _, _, rej3, def3 = await verify_hypothesis_item(
        hypothesis=h2, query="q3", question="Q", brief=brief, snapshot_summary="", known_aliases={},
        cfg=cfg, flash_llm=_NoProofRejectFlash(), searcher=searcher, fetcher=_FakeFetcher(), skills=skills,
        citations=cits, workspace=ws, emitter=em, budget=budget, token_sink=lambda _: None,
    )
    assert h3.status == "stale" and h3.attempts == 3 and rej3 is None and def3 is None

    # 验证 B 组阶梯升级：前 2 次走 lightweight_fast_check，第 3 次（无源报错）自动升档为 escalated_verifier
    evs = load_trace_events(ws.trace_path)
    hv = [e for e in evs if e.get("type") == "hypothesis_verified"]
    assert [e["data"]["mode"] for e in hv] == [
        "lightweight_fast_check",
        "lightweight_fast_check",
        "escalated_verifier",
    ]
    assert any(e.get("type") == "hypothesis_escalated" for e in evs)

    # 若前序是源报错（retry_priority=True），第 3 次应保持 lightweight_fast_check，不浪费深度 verifier
    h_err = HypothesisItem(id="H10", claim="源报错重试猜测", attempts=2, max_attempts=3, retry_priority=True)
    h_err_out, _, _, _, _ = await verify_hypothesis_item(
        hypothesis=h_err, query="q_err", question="Q", brief=brief, snapshot_summary="", known_aliases={},
        cfg=cfg, flash_llm=_NoProofRejectFlash(), searcher=searcher, fetcher=_FakeFetcher(), skills=skills,
        citations=cits, workspace=ws, emitter=em, budget=budget, token_sink=lambda _: None,
    )
    assert h_err_out.status == "stale"
    hv_h10 = [e for e in load_trace_events(ws.trace_path) if e.get("type") == "hypothesis_verified" and e.get("agent") == "hyp:H10"]
    assert hv_h10[-1]["data"]["mode"] == "lightweight_fast_check"


async def test_partial_commit_splits_deferred_child(tmp_path: Path):
    """验证：复合猜测部分证实时，已证实前半段落口为 verified，未证实后半段拆出为 deferred 暂放。"""
    class _PartialFlash:
        def bind_tools(self, tools):
            return self

        async def ainvoke(self, messages):
            text = "\n".join(str(getattr(m, "content", "")) for m in messages)
            if "搜索结果重排过滤器" in text:
                return AIMessage(content='[{"index":1,"score":9.5,"reason":"权威"}]')
            if "严谨的事实提取专家" in text:
                return AIMessage(content='{"relevant":true,"bullets":["Arpad Elo 为国际象棋创建 Elo"],"aliases":[],"quotes":["Arpad Elo created the Elo rating system for chess."]}')
            if "轻量猜测核验员" in text:
                return AIMessage(
                    content=(
                        '{"verdict":"insufficient","conflict_confirmed":false,'
                        '"confirmed_subclaim":"Arpad Elo 为国际象棋创建 Elo 评分系统",'
                        '"remaining_subclaim":"River Games 英雄联盟使用 Elo 评分系统",'
                        '"summary":"前半句已实证，后半句缺证","citation_ids":["C1"],'
                        '"rewrite_queries":["River League of Legends Elo matchmaking"]}'
                    )
                )
            if any(getattr(m, "type", "") == "tool" for m in messages):
                return AIMessage(
                    content=(
                        '{"verdict":"insufficient","conflict_confirmed":false,'
                        '"confirmed_subclaim":"Arpad Elo 为国际象棋创建 Elo 评分系统",'
                        '"remaining_subclaim":"River Games 英雄联盟使用 Elo 评分系统",'
                        '"summary":"前半句已实证，后半句缺证","candidates":[],"aliases":{},'
                        '"citation_ids":["C1"],"rewrite_queries":["River League of Legends Elo matchmaking"]}'
                    )
                )
            return AIMessage(content="", tool_calls=[{"id": "w1", "name": "web_search", "args": {"query": "Arpad Elo"}}])

    ws = RunWorkspace(tmp_path / "runs", "partial_test")
    em = TraceEmitter(ws.trace_path, "partial_test")
    cfg = FlowConfig(
        lead_model=ModelSpec(model="fake", api_key="k", base_url="http://x"),
        flash_model=ModelSpec(model="fake", api_key="k", base_url="http://x"),
        runs_dir=tmp_path / "runs",
        skills_dir=Path(__file__).resolve().parents[1] / "skills",
        data_dir=Path(__file__).resolve().parents[1] / "data",
    )
    searcher = MultiSourceSearcher(
        [_FakeSearcher([SearchResult(title="Elo", url="https://example.com/elo", snippet="Arpad Elo chess", source="fake")])]
    )
    cits = CitationRegistry()
    budget = BudgetGuard(cfg.guardrails)
    skills = SkillRegistry(cfg.skills_dir)
    h = HypothesisItem(id="H1", claim="Arpad Elo 设计 Elo 且被 River 用于英雄联盟")

    updated, _, _, rej, child = await verify_hypothesis_item(
        hypothesis=h, query="Arpad Elo", question="Q", brief=ResearchBrief(hard_constraints=["C"]),
        snapshot_summary="", known_aliases={}, cfg=cfg, flash_llm=_PartialFlash(),
        searcher=searcher, fetcher=_FakeFetcher(), skills=skills, citations=cits,
        workspace=ws, emitter=em, budget=budget, token_sink=lambda _: None,
    )
    assert updated.status == "verified" and "Arpad Elo" in updated.claim
    assert rej is None
    assert child is not None and child["status"] == "deferred" and "River Games" in child["claim"]


async def test_mentor_watch_drift_streak_align_gate_and_ledger_revisions(tmp_path: Path):
    """验证 v0.7.0：① 动态账本 4 操作（无凭证拒改）；② 连续 2 轮偏离才干预；③ 终审对齐驳回并放行重试。"""
    reg = CitationRegistry()
    reg.add(url="https://example.com/1", title="S1", quote="fact 1", source_agent="verifier:1", verified=True)
    reg.add(url="https://example.com/2", title="S2", quote="fact 2", source_agent="verifier:1", verified=True)

    hyps = [
        {"id": "H1", "claim": "作者甲", "status": "verified", "citation_ids": ["C1"], "attempts": 1, "max_attempts": 3},
        {"id": "H2", "claim": "年代乙", "status": "verified", "citation_ids": ["C2"], "attempts": 1, "max_attempts": 3},
        {"id": "H3", "claim": "可疑结论", "status": "verified", "citation_ids": ["C1"], "attempts": 3, "max_attempts": 3},
    ]
    rej = [{"pattern": "旧误杀方向", "reason": "误判", "citation_ids": ["C1"], "source": "H9"}]

    # 无效凭证必须拦截 replace 与 rehabilitate
    hyps, rej, blocked_ops = apply_ledger_ops(
        ops=[
            {"op": "replace", "target_id": "H3", "new_claim": "新结论", "citation_ids": ["C99"], "reason": "假凭证"},
            {"op": "rehabilitate", "pattern": "旧误杀", "citation_ids": [], "reason": "无凭证"},
        ],
        hypotheses=hyps, rejected_clues=rej, citations=reg, round_no=1,
    )
    assert blocked_ops == [] and len(rej) == 1 and hyps[2]["claim"] == "可疑结论"

    # 合法 4 操作全部生效且保留审计记录
    hyps, rej, ok_ops = apply_ledger_ops(
        ops=[
            {"op": "merge", "target_ids": ["H1", "H2"], "new_claim": "作者甲于年代乙", "reason": "同实体合并"},
            {"op": "demote", "target_id": "H3", "reason": "怀疑实体错位"},
            {"op": "replace", "target_id": "H3", "new_claim": "修正后结论", "citation_ids": ["C2"], "reason": "新原文更直接"},
            {"op": "rehabilitate", "pattern": "旧误杀", "citation_ids": ["C2"], "reason": "新证平反"},
        ],
        hypotheses=hyps, rejected_clues=rej, citations=reg, round_no=2,
    )
    assert [x["op"] for x in ok_ops] == ["merge", "demote", "replace", "rehabilitate"]
    assert rej == []
    h_map = {h["id"]: h for h in hyps}
    assert "H2" not in h_map and set(h_map["H1"]["citation_ids"]) == {"C1", "C2"}
    assert h_map["H3"]["claim"] == "修正后结论" and h_map["H3"]["status"] == "verified"

    # 端到端测试：第 1 轮 drifting 不干预 Lead；第 2 轮 drifting 才注入引导；首次交卷被终审驳回，二次放行
    seen_lead_prompts: list[str] = []

    class _LeadForMentor:
        def __init__(self):
            self.n = 0

        def bind_tools(self, tools):
            return self

        async def ainvoke(self, messages):
            self.n += 1
            # v0.8.12 (PC-1): 动态账本与外侧老师提醒改从末尾临时 HumanMessage 注入，冻结 messages[0] 保 Prefix Cache
            seen_lead_prompts.append(str(messages[-1].content))
            if self.n == 1:
                return AIMessage(content='{"core_question":"测试问题","answer_format":"名词","hard_constraints":["条件A"],"hypotheses":[{"id":"H1","claim":"猜想1","mapped_constraint":"条件A"}],"plan_steps":["p"],"done_criteria":["d"]}')
            if self.n in (2, 3):
                return AIMessage(content="", tool_calls=[{"id": f"vh_{self.n}", "name": "verify_hypothesis", "args": {"hypothesis_id": "H1"}}])
            ans = "错误背景" if self.n == 4 else "目标答案"
            return AIMessage(
                content="",
                tool_calls=[{
                    "id": f"sub_{self.n}", "name": "submit_answer",
                    "args": {
                        "final_answer": ans, "rationale": "ok", "citation_ids": ["C1"],
                        "constraint_checklist": [{"constraint": "条件A", "status": "verified", "evidence": "ok", "citation_id": "C1"}],
                    },
                }],
            )

    class _MentorScripted:
        def __init__(self):
            self.watch_n = 0
            self.align_n = 0

        async def ainvoke(self, messages):
            text = "\n".join(str(getattr(m, "content", "")) for m in messages)
            if "独立终审老师" in text:
                self.align_n += 1
                if self.align_n == 1:
                    return AIMessage(content='{"aligned":false,"reason":"答非所问","issues":["未回答目标名词"],"guidance":"请直接回答目标名词"}')
                return AIMessage(content='{"aligned":true,"reason":"对齐通过","issues":[],"guidance":""}')
            self.watch_n += 1
            return AIMessage(content='{"on_track":"drifting","reason":"偏离主线","guidance":"改查另一端独立约束","ledger_ops":[]}')

    cfg = FlowConfig(
        lead_model=ModelSpec(model="fake", api_key="k", base_url="http://x"),
        flash_model=ModelSpec(model="fake", api_key="k", base_url="http://x"),
        guardrails=GuardrailConfig(max_total_steps=10, max_total_tool_calls=20),
        runs_dir=tmp_path / "runs",
        skills_dir=Path(__file__).resolve().parents[1] / "skills",
        data_dir=Path(__file__).resolve().parents[1] / "data",
    )
    searcher = MultiSourceSearcher([_FakeSearcher([SearchResult(title="T", url="https://example.com/a", snippet="s", source="fake")])])
    summary = await execute_run(
        cfg=cfg, question="测试问题", question_id="QT", ground_truth="目标答案", run_id="mentor_test",
        lead_llm=_LeadForMentor(), flash_llm=_FakeFlash(), mentor_llm=_MentorScripted(),
        searcher=searcher, fetcher=_FakeFetcher(),
    )
    assert summary.status == "completed" and summary.final_answer == "目标答案" and summary.chain_complete is True
    # n=2 (R1) 无干预；n=3 (R2, streak=1) 仍不干预！n=4 (R3, streak=2) 才注入纠偏提醒
    assert "外侧老师纠偏提醒" not in seen_lead_prompts[2]
    assert "外侧老师纠偏提醒" in seen_lead_prompts[3]
    assert "改查另一端独立约束" in seen_lead_prompts[3]
    evs = load_trace_events(RunWorkspace(cfg.runs_dir, "mentor_test").trace_path)
    align_evs = [e for e in evs if e.get("type") == "mentor_review" and e["data"].get("phase") == "final_align"]
    assert [e["data"]["aligned"] for e in align_evs] == [False, True]


async def test_v073_shared_rubric_demote_stale_and_strict_align(tmp_path: Path):
    """验证 v0.7.3：① 几何平均标尺；② demote 两次自动 stale；③ 超 32 条引用仍回取 C1；④ aligned=true 但 issues 非空强制驳回；⑤ recommended_next 同标尺排序注入。"""
    # (a) 标尺几何平均与边界钳位
    assert rubric_score({"confidence": 5, "scope_reduction": 5, "verifiability": 5}) == 5.0
    assert rubric_score({"confidence": 1, "scope_reduction": 1, "verifiability": 1}) == 1.0
    assert rubric_score({"confidence": 9, "scope_reduction": 0, "verifiability": "bad"}) == round((5 * 1 * 3) ** (1.0 / 3.0), 2)
    assert rubric_score(HypothesisItem(id="H1", claim="x", confidence=4, scope_reduction=4, verifiability=2)) == round((4 * 4 * 2) ** (1.0 / 3.0), 2)

    # (b) demote 两次自动搁置 stale，不再反复退回 pending
    reg = CitationRegistry()
    for i in range(1, 41):
        reg.add(url=f"https://example.com/{i}", title=f"Doc {i}", quote=f"quote_{i}_marker", source_agent="verifier:1", verified=True)
    hyps = [{"id": "H1", "claim": "易拉扯候选", "status": "verified", "citation_ids": ["C1"], "attempts": 1, "max_attempts": 3}]
    hyps, _, ops1 = apply_ledger_ops(
        ops=[{"op": "demote", "target_id": "H1", "reason": "第一次疑点"}],
        hypotheses=hyps, rejected_clues=[], citations=reg, round_no=1,
    )
    assert ops1[0]["demote_count"] == 1 and ops1[0]["auto_stale"] is False
    assert hyps[0]["status"] == "pending" and hyps[0]["retry_priority"] is True and hyps[0]["demote_count"] == 1

    # 模拟被重新核验或 replace 回 verified 后，再次触发 demote → 自动搁置 stale
    hyps[0]["status"] = "verified"
    hyps, _, ops2 = apply_ledger_ops(
        ops=[{"op": "demote", "target_id": "H1", "reason": "第二次疑点"}],
        hypotheses=hyps, rejected_clues=[], citations=reg, round_no=2,
    )
    assert ops2[0]["demote_count"] == 2 and ops2[0]["auto_stale"] is True
    assert hyps[0]["status"] == "stale" and hyps[0]["retry_priority"] is False and hyps[0]["demote_count"] == 2

    # (c) 超过 32 条引用时，被核对表/猜测/extra_cids 引用的早期 C1 必须完整回取
    cit_text = _build_referenced_citations_text(
        reg,
        norm_checks=[{"constraint": "A", "citation_id": "C1"}],
        hypotheses=[{"id": "H2", "status": "verified", "citation_ids": ["C3"]}],
        extra_cids=["C2"],
    )
    assert "[C1]" in cit_text and "quote_1_marker" in cit_text
    assert "[C2]" in cit_text and "[C3]" in cit_text
    assert "[C40]" in cit_text  # 最近 10 条对照背景仍保留

    # (d) 端到端验证：final_align 输出 aligned=true 但 issues 非空 → 强制驳回；recommended_next 按标尺降序注入
    seen_mentor_align_prompts: list[str] = []
    seen_lead_prompts: list[str] = []

    class _LeadForV073:
        def __init__(self):
            self.n = 0

        def bind_tools(self, tools):
            return self

        async def ainvoke(self, messages):
            self.n += 1
            # v0.8.12 (PC-1): 动态账本与外侧老师提醒改从末尾临时 HumanMessage 注入，冻结 messages[0] 保 Prefix Cache
            seen_lead_prompts.append(str(messages[-1].content))
            if self.n == 1:
                return AIMessage(
                    content=(
                        '{"core_question":"测试问题","answer_format":"名称","hard_constraints":["条件A"],'
                        '"hypotheses":[{"id":"H1","claim":"低分猜想","mapped_constraint":"条件A","confidence":2,"scope_reduction":2,"verifiability":2},'
                        '{"id":"H2","claim":"高分猜想","mapped_constraint":"条件A","confidence":5,"scope_reduction":4,"verifiability":5}],'
                        '"plan_steps":["p"],"done_criteria":["d"]}'
                    )
                )
            if self.n in (2, 3):
                return AIMessage(content="", tool_calls=[{"id": f"vh_{self.n}", "name": "verify_hypothesis", "args": {"hypothesis_id": "H2"}}])
            return AIMessage(
                content="",
                tool_calls=[{
                    "id": f"sub_{self.n}",
                    "name": "submit_answer",
                    "args": {
                        "final_answer": "目标答案" if self.n >= 5 else "错误答案",
                        "rationale": "ok",
                        "citation_ids": ["C1"],
                        "constraint_checklist": [{"constraint": "条件A", "status": "verified", "evidence": "ok", "citation_id": "C1"}],
                    },
                }],
            )

    class _MentorForV073:
        def __init__(self):
            self.align_n = 0

        async def ainvoke(self, messages):
            text = "\n".join(str(getattr(m, "content", "")) for m in messages)
            if "独立终审老师" in text:
                seen_mentor_align_prompts.append(text)
                self.align_n += 1
                if self.align_n == 1:
                    # 故意输出“嘴上说有问题、手下给通过”
                    return AIMessage(
                        content='{"target_entity":"最终目标刊物","aligned":true,"reason":"大体可以","issues":["实际答成另一份刊物"],"guidance":"改核对目标刊物"}'
                    )
                return AIMessage(content='{"target_entity":"最终目标刊物","aligned":true,"reason":"完全一致","issues":[],"guidance":""}')
            return AIMessage(
                content=(
                    '{"on_track":"drifting","reason":"路线偏离","guidance":"切换高消元端",'
                    '"recommended_next":['
                    '{"claim":"低分建议","anchor_constraint":"条件A","suggested_query":"low q","confidence":2,"scope_reduction":2,"verifiability":2,"score_reason":"弱"},'
                    '{"claim":"高分建议","anchor_constraint":"条件A","suggested_query":"high q","confidence":5,"scope_reduction":4,"verifiability":5,"score_reason":"强"}'
                    '],"ledger_ops":[]}'
                )
            )

    cfg = FlowConfig(
        lead_model=ModelSpec(model="fake", api_key="k", base_url="http://x"),
        flash_model=ModelSpec(model="fake", api_key="k", base_url="http://x"),
        guardrails=GuardrailConfig(max_total_steps=10, max_total_tool_calls=20),
        runs_dir=tmp_path / "runs",
        skills_dir=Path(__file__).resolve().parents[1] / "skills",
        data_dir=Path(__file__).resolve().parents[1] / "data",
    )
    searcher = MultiSourceSearcher([_FakeSearcher([SearchResult(title="T", url="https://example.com/a", snippet="s", source="fake")])])
    summary = await execute_run(
        cfg=cfg, question="测试问题", question_id="QT73", ground_truth="目标答案", run_id="v073_test",
        lead_llm=_LeadForV073(), flash_llm=_FakeFlash(), mentor_llm=_MentorForV073(),
        searcher=searcher, fetcher=_FakeFetcher(),
    )
    assert summary.status == "completed" and summary.final_answer == "目标答案"
    # R2 之后 Lead 提示词里高分猜想应排在低分猜想之前
    assert seen_lead_prompts[1].find("H2") < seen_lead_prompts[1].find("H1")
    # 连续 2 轮偏离后，注入的 recommended_next 必须按分数降序（高分建议在前）
    assert "高分建议" in seen_lead_prompts[3]
    assert seen_lead_prompts[3].find("高分建议") < seen_lead_prompts[3].find("低分建议")
    # 终审第一轮虽输出 aligned=true，但 issues 非空 → 强制驳回
    evs = load_trace_events(RunWorkspace(cfg.runs_dir, "v073_test").trace_path)
    align_evs = [e for e in evs if e.get("type") == "mentor_review" and e["data"].get("phase") == "final_align"]
    assert [e["data"]["aligned"] for e in align_evs] == [False, True]
    assert align_evs[0]["data"]["target_entity"] == "最终目标刊物"
    assert seen_mentor_align_prompts and "[C1]" in seen_mentor_align_prompts[0]


async def test_parallel_tools_respect_last_budget_slot(tmp_path: Path):
    model = ModelSpec(model="fake", api_key="offline", base_url="http://x")
    cfg = FlowConfig(lead_model=model, flash_model=model, runs_dir=tmp_path / "runs",
                     skills_dir=Path(__file__).resolve().parents[1] / "skills")
    summary = await execute_run(
        cfg=cfg, question="游戏名是什么？", question_id="mock", ground_truth="", run_id="last_slot",
        lead_llm=_FakeBoundLead(), flash_llm=_FakeFlash(), mentor_llm=_FakeMentorOk(),
        max_total_tool_calls=1, max_total_steps=36,
        searcher=MultiSourceSearcher([_FakeSearcher([
            SearchResult(title="T", url="https://example.com/1", snippet="s", source="fake")])]),
        fetcher=_FakeFetcher(),
    )
    assert summary.total_tool_calls == 1 and summary.status == "budget_exhausted"
    start = load_trace_events(RunWorkspace(cfg.runs_dir, "last_slot").trace_path)[0]["data"]
    assert start["max_total_tool_calls"] == 1 and start["max_total_steps"] == 36
    assert start["app_version"] == summary.app_version


async def test_mentor_unresolved_issue_survives_rounds_and_blocks_invalid_final_review(tmp_path: Path):
    """真实主图 + 离线模型。终审缺席、口头放行都不得绕过历史证据缺口。"""
    class Mentor:
        def __init__(self):
            self.finals = []

        async def ainvoke(self, messages):
            prompt = messages[0].content
            if "独立终审老师" not in prompt:
                if "先核对同名" not in prompt:
                    return AIMessage(content='{"on_track":"on_track","reason":"继续","open_issues":["先核对同名"]}')
                return AIMessage(content='{"on_track":"on_track","reason":"本轮未提及旧问题"}')
            self.finals.append(prompt)
            if len(self.finals) == 1:
                return AIMessage(content="{}")
            if len(self.finals) == 2:
                return AIMessage(content='{"aligned":true,"issues":[],"reason":"口头同意"}')
            return AIMessage(content='{"aligned":true,"issues":[],"reason":"已补证","target_entity":"游戏名",'
                                     '"resolved_issues":[{"issue":"先核对同名","reason":"原文列出同名","citation_ids":["C1"]}]}')

    cfg = FlowConfig(
        lead_model=ModelSpec(model="fake", api_key="k", base_url="http://x"),
        flash_model=ModelSpec(model="fake", api_key="k", base_url="http://x"),
        guardrails=GuardrailConfig(max_subagent_concurrency=3, max_explorers_per_round=3, subagent_timeout_s=0.4, max_total_steps=12),
        runs_dir=tmp_path / "runs", skills_dir=Path(__file__).resolve().parents[1] / "skills",
        data_dir=Path(__file__).resolve().parents[1] / "data",
    )
    mentor = Mentor()
    summary = await execute_run(
        cfg=cfg, question="游戏名是什么？", question_id="mock", ground_truth="星桥纪", run_id="review_issues",
        lead_llm=_FakeBoundLead(), flash_llm=_FakeFlash(), mentor_llm=mentor,
        searcher=MultiSourceSearcher([_FakeSearcher([
            SearchResult(title="T", url="https://example.com/1", snippet="s", source="fake")])]),
        fetcher=_FakeFetcher(),
    )
    assert summary.chain_complete
    final = [r for r in summary.mentor_reviews if r["phase"] == "final_align"]
    assert [r["aligned"] for r in final] == [False, False, True]
    assert final[0]["issues"] == ["终审未完成"] and "先核对同名" in final[1]["issues"]
    assert final[2]["resolved_issues"][0]["citation_ids"] == ["C1"]
    assert all("先核对同名" in p and "本轮未提及旧问题" not in p for p in mentor.finals)


async def test_content_filter_fails_honestly_without_fake_completed(tmp_path: Path):
    """v0.8.5: 服务端返回 finish_reason=content_filter 时不得静默假标 completed，也不得盲目重试。"""
    class _FilteredBriefLead:
        def __init__(self):
            self.calls = 0

        def bind_tools(self, tools):
            return self

        async def ainvoke(self, messages):
            self.calls += 1
            return AIMessage(
                content="",
                response_metadata={"finish_reason": "content_filter"},
                usage_metadata={"input_tokens": 120, "output_tokens": 1297, "total_tokens": 1417},
            )

    class _FilteredLeadR1:
        def __init__(self):
            self.calls = 0

        def bind_tools(self, tools):
            return self

        async def ainvoke(self, messages):
            self.calls += 1
            if self.calls == 1:
                return AIMessage(
                    content='{"core_question":"测试","answer_format":"短词","hard_constraints":["约束A"],"hypotheses":[]}'
                )
            return AIMessage(
                content="",
                response_metadata={"finish_reason": "content_filter"},
                usage_metadata={"input_tokens": 80, "output_tokens": 500, "total_tokens": 580},
            )

    cfg = FlowConfig(
        lead_model=ModelSpec(model="fake", api_key="k", base_url="http://x"),
        flash_model=ModelSpec(model="fake", api_key="k", base_url="http://x"),
        guardrails=GuardrailConfig(max_total_steps=6, max_total_tool_calls=10),
        runs_dir=tmp_path / "runs",
        skills_dir=Path(__file__).resolve().parents[1] / "skills",
        data_dir=Path(__file__).resolve().parents[1] / "data",
    )
    searcher = MultiSourceSearcher([_FakeSearcher([])])

    brief_lead = _FilteredBriefLead()
    s1 = await execute_run(
        cfg=cfg, question="测试过滤题目", question_id="QF1", ground_truth="", run_id="cf_brief",
        lead_llm=brief_lead, flash_llm=_FakeFlash(), mentor_llm=_FakeMentorOk(),
        searcher=searcher, fetcher=_FakeFetcher(),
    )
    assert brief_lead.calls == 1
    assert s1.status == "failed" and s1.failure_category == "content_filter"
    assert "content_filter" in s1.error and s1.tokens.output_tokens == 1297
    evs1 = load_trace_events(RunWorkspace(cfg.runs_dir, "cf_brief").trace_path)
    assert any(e["type"] == "node_end" and e["status"] == "error" and e["data"].get("finish_reason") == "content_filter" for e in evs1)

    r1_lead = _FilteredLeadR1()
    s2 = await execute_run(
        cfg=cfg, question="测试过滤题目2", question_id="QF2", ground_truth="", run_id="cf_lead",
        lead_llm=r1_lead, flash_llm=_FakeFlash(), mentor_llm=_FakeMentorOk(),
        searcher=searcher, fetcher=_FakeFetcher(),
    )
    assert s2.status == "failed" and s2.failure_category == "content_filter"
    assert s2.lead_steps == 1 and s2.tokens.output_tokens == 500
    evs2 = load_trace_events(RunWorkspace(cfg.runs_dir, "cf_lead").trace_path)
    assert any(e["type"] == "lead_turn" and e["status"] == "error" and e["data"].get("finish_reason") == "content_filter" for e in evs2)


async def test_task_verifier_partial_claim_splits_into_verified_and_deferred(tmp_path: Path):
    """v0.8.5: task(agent_type='verifier') 返回 insufficient + 双子句 + 有效 [C#] 时自动拆分 verified + deferred。"""
    class _SplitLead:
        def __init__(self):
            self.calls = 0

        def bind_tools(self, tools):
            return self

        async def ainvoke(self, messages):
            self.calls += 1
            if self.calls == 1:
                return AIMessage(
                    content=(
                        '{"core_question":"测试拆分","answer_format":"短词","hard_constraints":["约束甲","约束乙"],'
                        '"hypotheses":[{"id":"H1","claim":"前半段已证实事实","mapped_constraint":"约束甲","suggested_query":"alpha fact"}]}'
                    )
                )
            if self.calls == 2:
                return AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "id": "tk_ver",
                            "name": "task",
                            "args": {
                                "agent_type": "verifier",
                                "instruction": "独立核验复合猜测",
                                "context_mode": "isolated",
                            },
                        }
                    ],
                )
            return AIMessage(content="", tool_calls=[])

    class _PartialSplitFlash:
        def __init__(self):
            self.sub_calls = 0

        def bind_tools(self, tools):
            return self

        async def ainvoke(self, messages):
            txt = "\n".join(str(getattr(m, "content", "")) for m in messages)
            if "搜索结果重排过滤器" in txt:
                return AIMessage(content='[{"index":1,"page_type":"article","coverage":"both","score":8,"reason":"ok"}]')
            if "严谨的事实提取专家" in txt:
                return AIMessage(content='{"bullets":["前半段已证实事实"],"aliases":[],"quotes":["alpha fact confirmed"],"relevant":true}')
            if "独立核验子代理" in txt:
                self.sub_calls += 1
                if self.sub_calls == 1:
                    return AIMessage(
                        content="",
                        tool_calls=[{"id": "ws1", "name": "web_search", "args": {"query": "alpha beta", "objective": "查证复合猜测"}}],
                    )
                return AIMessage(
                    content=(
                        '{"verdict":"insufficient","conflict_confirmed":false,'
                        '"confirmed_subclaim":"前半段已证实事实",'
                        '"remaining_subclaim":"后半段待唤起事实",'
                        '"summary":"前半段已证实 [C1]，后半段暂缺证据",'
                        '"candidates":[],"aliases":{},"citation_ids":["C1"],'
                        '"rewrite_queries":["后半段 别名 检索"]}'
                    )
                )
            return AIMessage(content='{"final_answer":"","rationale":"收口","citation_ids":[],"constraint_checklist":[]}')

    cfg = FlowConfig(
        lead_model=ModelSpec(model="fake", api_key="k", base_url="http://x"),
        flash_model=ModelSpec(model="fake", api_key="k", base_url="http://x"),
        guardrails=GuardrailConfig(max_total_steps=6, max_total_tool_calls=12),
        runs_dir=tmp_path / "runs",
        skills_dir=Path(__file__).resolve().parents[1] / "skills",
        data_dir=Path(__file__).resolve().parents[1] / "data",
    )
    searcher = MultiSourceSearcher([_FakeSearcher([SearchResult(title="Doc", url="https://example.com/p", snippet="alpha fact confirmed", source="fake")])])
    summary = await execute_run(
        cfg=cfg, question="测试拆分问题", question_id="QSPLIT", ground_truth="", run_id="task_split",
        lead_llm=_SplitLead(), flash_llm=_PartialSplitFlash(), mentor_llm=_FakeMentorOk(),
        searcher=searcher, fetcher=_FakeFetcher(),
    )
    by_claim = {h["claim"]: h for h in summary.hypotheses}
    assert "前半段已证实事实" in by_claim and by_claim["前半段已证实事实"]["status"] == "verified"
    assert by_claim["前半段已证实事实"]["id"] == "H1"  # 复用既有 pending H1，不制造重复条目
    assert "后半段待唤起事实" in by_claim
    child = by_claim["后半段待唤起事实"]
    assert child["status"] == "deferred" and child["parent_id"] == "H1"
    assert child["rewrite_queries"] == ["后半段 别名 检索"] and child["citation_ids"] == []
    evs = load_trace_events(RunWorkspace(cfg.runs_dir, "task_split").trace_path)
    assert any(e["type"] == "hypothesis_split" and e["data"].get("parent_id") == "H1" for e in evs)


async def test_subagent_content_filter_reports_explicit_error(tmp_path: Path):
    """v0.8.5: 子代理触发 content_filter 时返回 status='error', error='CONTENT_FILTERED'。"""
    from deepsearch_flow.subagents import run_subagent

    class _FilteredSubFlash:
        def bind_tools(self, tools):
            return self

        async def ainvoke(self, messages):
            return AIMessage(
                content="",
                response_metadata={"finish_reason": "content_filter"},
                usage_metadata={"input_tokens": 50, "output_tokens": 100, "total_tokens": 150},
            )

    cfg = FlowConfig(
        lead_model=ModelSpec(model="fake", api_key="k", base_url="http://x"),
        flash_model=ModelSpec(model="fake", api_key="k", base_url="http://x"),
        runs_dir=tmp_path / "runs",
        skills_dir=Path(__file__).resolve().parents[1] / "skills",
    )
    ws = RunWorkspace(cfg.runs_dir, "sub_cf")
    em = TraceEmitter(ws.trace_path, "sub_cf")
    res, _ = await run_subagent(
        task_id="t1", agent_type="verifier", instruction="核验某事", context_mode="isolated", focus_entity="",
        question="测试题", brief=ResearchBrief(hard_constraints=["约束A"]), snapshot_summary="",
        known_aliases={}, cfg=cfg, flash_llm=_FilteredSubFlash(), searcher=MultiSourceSearcher([_FakeSearcher([])]),
        fetcher=_FakeFetcher(), skills=SkillRegistry(cfg.skills_dir), citations=CitationRegistry(),
        workspace=ws, emitter=em, budget=BudgetGuard(cfg.guardrails), token_sink=lambda _: None,
    )
    assert res.status == "error" and res.error == "CONTENT_FILTERED"
    assert "content_filter" in res.source_errors
    assert res.tokens == 150


def test_submit_answer_schema_and_gate_alias_compat():
    """v0.8.8: submit_answer 工具导出 ConstraintCheck 强类型字段；门禁兼容 satisfied/citation_ids/detail 别名，但仍拒收假引用。"""
    from deepsearch_flow.graph import submit_answer_schema_tool
    from deepsearch_flow.mentor import dedupe_issues

    schema = submit_answer_schema_tool.args_schema.model_json_schema()
    defs = schema.get("$defs") or {}
    cc_props = (defs.get("ConstraintCheck") or {}).get("properties") or {}
    assert {"constraint", "status", "evidence", "citation_id"} <= set(cc_props.keys())

    reg = CitationRegistry()
    reg.add(url="https://example.com/ok", title="T", quote="真实原文依据", source_agent="explorer:1", verified=True)
    ok, issues, norm = validate_evidence_chain(
        constraint_checklist=[
            {"constraint": "条件A", "status": "satisfied", "detail": "依据A", "citation_ids": ["C99", "C1"]},
            {"constraint": "条件B", "satisfied": True, "note": "依据B", "citation_ids": ["C1"]},
        ],
        citation_ids=["C1"],
        citations=reg,
        required_constraints=["条件A", "条件B"],
    )
    assert ok and not issues
    assert [r["status"] for r in norm] == ["verified", "verified"]
    assert [r["citation_id"] for r in norm] == ["C1", "C1"]
    assert [r["evidence"] for r in norm] == ["依据A", "依据B"]

    # 假引用仍必须拦截
    ok_bad, issues_bad, _ = validate_evidence_chain(
        constraint_checklist=[{"constraint": "条件A", "satisfied": True, "citation_ids": ["C99"]}],
        citation_ids=["C1"],
        citations=reg,
        required_constraints=["条件A"],
    )
    assert not ok_bad and any("C99" in i for i in issues_bad)

    # 同义缺口去重（如 Q8 重复语句）
    deduped = dedupe_issues([
        "需确认是否存在以美洲岛屿为据点、1720年代俘获贵金属船只并被处决的私掠船长",
        "确认是否存在一位以美洲岛屿为据点、1720年代俘获满载贵金属船只并被处决的私掠船长",
    ])
    assert len(deduped) == 1


def test_v089_explorer_limit_and_superseded_by_issues():
    """v0.8.9 选项A: 单轮默认限 1 个 explorer（保留 verifier）；open_issues 支持 superseded_by 且不可凭空消掉缺口。"""
    from deepsearch_flow.mentor import update_issues
    from deepsearch_flow.middlewares import enforce_subagent_limit

    lim = enforce_subagent_limit(
        [
            {"id": "e1", "name": "task", "args": {"agent_type": "explorer", "instruction": "a"}},
            {"id": "e2", "name": "task", "args": {"agent_type": "explorer", "instruction": "b"}},
            {"id": "v1", "name": "task", "args": {"agent_type": "verifier", "instruction": "c"}},
        ],
        max_concurrency=3,
        max_explorers=1,
    )
    assert [tc["id"] for tc in lim.kept_task_calls] == ["e1", "v1"]
    assert [tc["id"] for tc in lim.dropped_task_calls] == ["e2"]

    reg = CitationRegistry()
    # 合法 superseded_by（新表述在 open_issues 中）→ 替换旧表述且保留替换项
    rem, closed = update_issues(
        ["某学者在 2007 年之前是否还有更早的发表记录尚未证实"],
        {
            "open_issues": ["某学者在 2001 年之前是否还有更早的发表记录尚未证实"],
            "resolved_issues": [
                {
                    "issue": "某学者在 2007 年之前是否还有更早的发表记录尚未证实",
                    "superseded_by": "某学者在 2001 年之前是否还有更早的发表记录尚未证实",
                    "reason": "已推进到 2001 年论文，旧年份措辞过期",
                }
            ],
        },
        reg,
    )
    assert len(closed) == 1 and closed[0]["superseded_by"].startswith("某学者在 2001")
    assert rem == ["某学者在 2001 年之前是否还有更早的发表记录尚未证实"]

    # 企图用不存在于 open_issues/active 的 superseded_by 凭空删除 → 拦截！
    rem2, closed2 = update_issues(
        ["某学者在 2007 年之前是否还有更早的发表记录尚未证实"],
        {
            "open_issues": [],
            "resolved_issues": [
                {
                    "issue": "某学者在 2007 年之前是否还有更早的发表记录尚未证实",
                    "superseded_by": "凭空捏造不存在的替换项",
                    "reason": "想偷删",
                }
            ],
        },
        reg,
    )
    assert not closed2 and rem2 == ["某学者在 2007 年之前是否还有更早的发表记录尚未证实"]


async def test_v0810_url_cache_empty_shell_and_query_dedup(tmp_path: Path):
    """v0.8.10: ① Run 级 url_cache（正文 0ms 复用、付费墙跳过重复）；② empty_body 不送 Flash + Top-1≥4.0；③ 查询查重与回执瘦身。"""
    import json
    from deepsearch_flow.subagents import _query_semantic_key, execute_search_pipeline, run_subagent
    from deepsearch_flow.tools.rerank import rerank_search_results

    # ③ 查询查重键：去引号/标点/AND/OR/词序，保留实义词 paper
    assert _query_semantic_key('"Alpha Beta" Gamma') == _query_semantic_key("Gamma AND alpha beta")
    assert _query_semantic_key('"Alpha Beta" Gamma') != _query_semantic_key("Gamma alpha beta paper")

    # ② rerank Top-1 仅 ≥4.0 才保底
    class _LowRerankLLM:
        def __init__(self, score: float):
            self.score = score

        async def ainvoke(self, messages):
            return AIMessage(content=f'[{{"index":1,"page_type":"article","coverage":"single","score":{self.score},"reason":"weak"}}]')

    r_low = await rerank_search_results(
        _LowRerankLLM(2.0), question="q", objective="o", query="q",
        results=[SearchResult(title="Noise", url="https://example.com/n", snippet="x", source="fake")],
    )
    assert not r_low[0].kept
    r_four = await rerank_search_results(
        _LowRerankLLM(4.0), question="q", objective="o", query="q",
        results=[SearchResult(title="Border", url="https://example.com/b", snippet="x", source="fake")],
    )
    assert r_four[0].kept

    # ① + ② 端到端流水线验证
    fetch_calls = []
    compress_calls = []

    class _CountingFetcher:
        async def fetch(self, url, query=None):
            fetch_calls.append(url)
            if "paywall" in url:
                raise RuntimeError("403 forbidden")
            if "empty" in url:
                return Document(url=url, title="SPA Shell", content="", fetcher="simple", quality="empty_body")
            return Document(url=url, title="Full Doc", content="Real body content about alpha beta.", fetcher="simple", quality="ok")

    class _CountingFlash:
        def bind_tools(self, tools):
            return self

        async def ainvoke(self, messages):
            txt = "\n".join(str(getattr(m, "content", "")) for m in messages)
            if "搜索结果重排过滤器" in txt:
                return AIMessage(content='[{"index":1,"page_type":"article","coverage":"both","score":8.5,"reason":"ok"}]')
            if "严谨的事实提取专家" in txt:
                compress_calls.append(txt[:80])
                return AIMessage(content='{"relevant":true,"bullets":["alpha fact"],"aliases":[],"quotes":["Real body content"]}')
            return AIMessage(content='{"summary":"done","candidates":[],"aliases":{},"citation_ids":["C1"]}')

    cfg = FlowConfig(
        lead_model=ModelSpec(model="fake", api_key="k", base_url="http://x"),
        flash_model=ModelSpec(model="fake", api_key="k", base_url="http://x"),
        runs_dir=tmp_path / "runs",
        skills_dir=Path(__file__).resolve().parents[1] / "skills",
    )
    ws = RunWorkspace(cfg.runs_dir, "v0810_test")
    em = TraceEmitter(ws.trace_path, "v0810_test")
    url_cache: dict[str, Document] = {}
    cits = CitationRegistry()
    budget = BudgetGuard(cfg.guardrails)

    # Full doc: 第 1 次抓取并压缩；第 2 次换 objective 时 0ms 复用缓存正文（fetch 仅 1 次，compress 2 次）
    srch_ok = MultiSourceSearcher([_FakeSearcher([SearchResult(title="Full Doc", url="https://example.com/ok", snippet="good snip", source="fake")])])
    out_json, _, _ = await execute_search_pipeline(
        query="alpha q1", objective="obj1", question="q", agent_label="explorer:1", parent_span_id="s1",
        cfg=cfg, searcher=srch_ok, fetcher=_CountingFetcher(), flash_llm=_CountingFlash(),
        citations=cits, workspace=ws, emitter=em, token_sink=lambda _: None, budget=budget,
        seen_urls=set(), source_errors_acc={}, url_cache=url_cache,
    )
    # ③ 回执瘦身：正常 ok 时不含 elapsed_ms / source_counts
    parsed = json.loads(out_json)
    assert "elapsed_ms" not in parsed and "source_counts" not in parsed and "evidence" in parsed
    await execute_search_pipeline(
        query="alpha q2", objective="obj2", question="q", agent_label="explorer:2", parent_span_id="s2",
        cfg=cfg, searcher=srch_ok, fetcher=_CountingFetcher(), flash_llm=_CountingFlash(),
        citations=cits, workspace=ws, emitter=em, token_sink=lambda _: None, budget=budget,
        seen_urls=set(), source_errors_acc={}, url_cache=url_cache,
    )
    assert fetch_calls.count("https://example.com/ok") == 1
    assert len(compress_calls) == 2

    # Paywall snippet_only: 第 2 次相同短摘要跳过 HTTP 也跳过 Flash 压缩
    c_before = len(compress_calls)
    srch_pw = MultiSourceSearcher([_FakeSearcher([SearchResult(title="PW", url="https://example.com/paywall", snippet="long enough preview snippet text here", source="fake")])])
    for i in (1, 2):
        await execute_search_pipeline(
            query=f"pw q{i}", objective=f"obj{i}", question="q", agent_label=f"explorer:pw{i}", parent_span_id=f"pw{i}",
            cfg=cfg, searcher=srch_pw, fetcher=_CountingFetcher(), flash_llm=_CountingFlash(),
            citations=cits, workspace=ws, emitter=em, token_sink=lambda _: None, budget=budget,
            seen_urls=set(), source_errors_acc={}, url_cache=url_cache,
        )
    assert fetch_calls.count("https://example.com/paywall") == 1
    assert len(compress_calls) - c_before == 1

    # empty_body 且无摘要：绝不调用 Flash compress_document！
    c_before_e = len(compress_calls)
    srch_em = MultiSourceSearcher([_FakeSearcher([SearchResult(title="Empty", url="https://example.com/empty", snippet="", source="fake")])])
    await execute_search_pipeline(
        query="empty q", objective="o", question="q", agent_label="explorer:e", parent_span_id="e1",
        cfg=cfg, searcher=srch_em, fetcher=_CountingFetcher(), flash_llm=_CountingFlash(),
        citations=cits, workspace=ws, emitter=em, token_sink=lambda _: None, budget=budget,
        seen_urls=set(), source_errors_acc={}, url_cache=url_cache,
    )
    assert len(compress_calls) == c_before_e

    # ③ run_subagent 查询查重拦截：同义重复词不扣 budget、不重复调 searcher
    s_calls = 0

    class _CountSearcher:
        name = "fake"

        async def search_with_error(self, q):
            nonlocal s_calls
            s_calls += 1
            return [SearchResult(title="T", url="https://example.com/ok", snippet="s", source="fake")], None

    class _DupQueryFlash:
        def __init__(self):
            self.n = 0

        def bind_tools(self, tools):
            return self

        async def ainvoke(self, messages):
            txt = "\n".join(str(getattr(m, "content", "")) for m in messages)
            if "搜索结果重排过滤器" in txt:
                return AIMessage(content='[{"index":1,"page_type":"article","coverage":"both","score":8,"reason":"ok"}]')
            if "严谨的事实提取专家" in txt:
                return AIMessage(content='{"relevant":true,"bullets":["b"],"aliases":[],"quotes":["q"]}')
            self.n += 1
            if self.n == 1:
                return AIMessage(content="", tool_calls=[{"id": "q1", "name": "web_search", "args": {"query": '"Alpha Beta" Gamma'}}])
            if self.n == 2:
                return AIMessage(content="", tool_calls=[{"id": "q2", "name": "web_search", "args": {"query": "Gamma AND alpha beta"}}])
            return AIMessage(content='{"summary":"done","candidates":[],"aliases":{},"citation_ids":["C1"]}')

    b2 = BudgetGuard(cfg.guardrails)
    sq: set[str] = set()
    res, _ = await run_subagent(
        task_id="dup_t", agent_type="explorer", instruction="test", context_mode="isolated", focus_entity="",
        question="q", brief=ResearchBrief(hard_constraints=["c"]), snapshot_summary="", known_aliases={},
        cfg=cfg, flash_llm=_DupQueryFlash(), searcher=MultiSourceSearcher([_CountSearcher()]),
        fetcher=_CountingFetcher(), skills=SkillRegistry(cfg.skills_dir), citations=cits,
        workspace=ws, emitter=em, budget=b2, token_sink=lambda _: None, url_cache=url_cache, seen_queries=sq,
    )
    assert s_calls == 1 and b2.tool_calls == 1 and res.tool_calls == 1
