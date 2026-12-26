from __future__ import annotations

import asyncio
from pathlib import Path

from langchain_core.messages import AIMessage

from deepsearch_flow.config import FlowConfig, GuardrailConfig, ModelSpec, RetrievalConfig
from deepsearch_flow.events import TraceEmitter, load_trace_events
from deepsearch_flow.graph import validate_evidence_chain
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
                    '{"core_question":"找格斗手游","answer_format":"游戏名",'
                    '"hard_constraints":["腾讯代理格斗手游","武器与角色同名"],'
                    '"hypotheses":['
                    '{"id":"H1","claim":"Riot FPS 为 Valorant 且 Bucky 别名重炮","mapped_constraint":"武器与角色同名","suggested_query":"Valorant Bucky 重炮"},'
                    '{"id":"H2","claim":"武器是近战刀/匕首","mapped_constraint":"武器与角色同名","suggested_query":"Valorant melee knife"},'
                    '{"id":"H3","claim":"应被简报阶段截断的第3条猜测","mapped_constraint":"腾讯代理格斗手游"}'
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
                                {"constraint": "腾讯代理格斗手游", "status": "verified", "evidence": "ok", "citation_id": "C1"},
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
                        "rationale": "腾讯代理《星桥纪》43岁教官重炮与 Valorant 武器 Bucky/重炮同名 [C1]",
                        "citation_ids": ["C1"],
                        "constraint_checklist": [
                            {"constraint": "腾讯代理格斗手游", "status": "verified", "evidence": "腾讯代理星桥纪", "citation_id": "C1"},
                            {"constraint": "武器与角色同名", "status": "verified", "evidence": "Bucky 早期译名重炮", "citation_id": "C1"},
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
                            {"constraint": "腾讯代理格斗手游", "status": "verified", "evidence": "ok", "citation_id": "C1"},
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
                content='{"relevant":true,"bullets":["Valorant 霰弹枪 Bucky 国服称雄鹿，早期称重炮"],"aliases":["Bucky: 雄鹿 / 重炮"],"quotes":["Bucky 在中文语境中称雄鹿，早期译作重炮。"]}'
            )
        if "轻量猜测核验员" in text:
            if "(H2)" in text:
                return AIMessage(
                    content='{"verdict":"rejected","conflict_confirmed":true,"rejected_pattern":"Valorant melee knife 同名重炮","summary":"原文明确否认近战刀名与目标角色相同","citation_ids":["C1"],"rewrite_queries":[]}'
                )
            return AIMessage(
                content='{"verdict":"supported","conflict_confirmed":false,"summary":"轻量快查通过，Bucky 早期译名重炮 [C1]","citation_ids":["C1"],"rewrite_queries":[]}'
            )
        if any(getattr(m, "type", "") == "tool" for m in messages):
            if "verifier" in text:
                return AIMessage(
                    content='{"verdict":"supported","conflict_confirmed":false,"summary":"verifier 核验通过 [C1]","candidates":["星桥纪"],"aliases":{"Bucky":["重炮"]},"citation_ids":["C1"],"rewrite_queries":[]}'
                )
            return AIMessage(
                content='{"summary":"探索盲区完成","candidates":["雄鹿"],"aliases":{"Bucky":["雄鹿","重炮"]},"citation_ids":["C1"]}'
            )
        return AIMessage(
            content="",
            tool_calls=[{"id": "ws1", "name": "web_search", "args": {"query": "Valorant Bucky 重炮", "objective": "查别名"}}],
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
            title="Valorant 武器条目",
            content="Bucky 在中文语境中称雄鹿，早期译作重炮。腾讯代理手游星桥纪角色也叫重炮。",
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


async def test_2plus1_verifier_hypotheses_avoid_scope_and_live_snapshot(tmp_path: Path):
    cfg = FlowConfig(
        lead_model=ModelSpec(model="fake-lead", api_key="k", base_url="http://x"),
        flash_model=ModelSpec(model="fake-flash", api_key="k", base_url="http://x"),
        guardrails=GuardrailConfig(max_subagent_concurrency=3, subagent_timeout_s=0.4, max_total_steps=12),
        retrieval=RetrievalConfig(rerank_topk=2),
        runs_dir=tmp_path / "runs",
        skills_dir=Path(__file__).resolve().parents[1] / "skills",
        data_dir=Path(__file__).resolve().parents[1] / "data",
    )
    searcher = MultiSourceSearcher(
        [_FakeSearcher([SearchResult(title="Valorant 武器条目", url="https://example.com/bucky", snippet="Bucky 雄鹿 重炮", source="fake")])]
    )

    summary = await execute_run(
        cfg=cfg,
        question="这款格斗手游的名字是什么？",
        question_id="Q4",
        ground_truth="星桥纪",
        run_id="base_run",
        lead_llm=_FakeBoundLead(),
        flash_llm=_FakeFlash(),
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
    assert any("Valorant melee knife" in x.get("pattern", "") for x in summary.rejected_clues)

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
        question="这款格斗手游的名字是什么？",
        question_id="Q4",
        ground_truth="星桥纪",
        run_id="resumed_run",
        parent_run_id="base_run",
        resume_checkpoint_step="02_after_lead_r1",
        lead_llm=_FakeResumeLead(),
        flash_llm=_FakeFlash(),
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
                    content='{"verdict":"rejected","conflict_confirmed":false,"summary":"某款游戏里没查到","citation_ids":[],"rewrite_queries":["腾讯 格斗手游 角色 重炮","Valorant 译名 重炮"]}'
                )
            if any(getattr(m, "type", "") == "tool" for m in messages):
                return AIMessage(
                    content='{"verdict":"rejected","conflict_confirmed":false,"summary":"某款游戏里没查到","candidates":[],"aliases":{},"citation_ids":[],"rewrite_queries":["腾讯 格斗手游 角色 重炮","Valorant 译名 重炮"]}'
                )
            return AIMessage(content="", tool_calls=[{"id": "w1", "name": "web_search", "args": {"query": "q1"}}])

    ws = RunWorkspace(tmp_path / "runs", "gate_test")
    em = TraceEmitter(ws.trace_path, "gate_test")
    cfg = FlowConfig(
        lead_model=ModelSpec(model="fake", api_key="k", base_url="http://x"),
        flash_model=ModelSpec(model="fake", api_key="k", base_url="http://x"),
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
                        '"remaining_subclaim":"Riot Games 英雄联盟使用 Elo 评分系统",'
                        '"summary":"前半句已实证，后半句缺证","citation_ids":["C1"],'
                        '"rewrite_queries":["Riot League of Legends Elo matchmaking"]}'
                    )
                )
            if any(getattr(m, "type", "") == "tool" for m in messages):
                return AIMessage(
                    content=(
                        '{"verdict":"insufficient","conflict_confirmed":false,'
                        '"confirmed_subclaim":"Arpad Elo 为国际象棋创建 Elo 评分系统",'
                        '"remaining_subclaim":"Riot Games 英雄联盟使用 Elo 评分系统",'
                        '"summary":"前半句已实证，后半句缺证","candidates":[],"aliases":{},'
                        '"citation_ids":["C1"],"rewrite_queries":["Riot League of Legends Elo matchmaking"]}'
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
    h = HypothesisItem(id="H1", claim="Arpad Elo 设计 Elo 且被 Riot 用于英雄联盟")

    updated, _, _, rej, child = await verify_hypothesis_item(
        hypothesis=h, query="Arpad Elo", question="Q", brief=ResearchBrief(hard_constraints=["C"]),
        snapshot_summary="", known_aliases={}, cfg=cfg, flash_llm=_PartialFlash(),
        searcher=searcher, fetcher=_FakeFetcher(), skills=skills, citations=cits,
        workspace=ws, emitter=em, budget=budget, token_sink=lambda _: None,
    )
    assert updated.status == "verified" and "Arpad Elo" in updated.claim
    assert rej is None
    assert child is not None and child["status"] == "deferred" and "Riot Games" in child["claim"]
