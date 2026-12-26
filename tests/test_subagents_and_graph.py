from __future__ import annotations

import asyncio
from pathlib import Path

from langchain_core.messages import AIMessage

from deepsearch_flow.config import FlowConfig, GuardrailConfig, ModelSpec, RetrievalConfig
from deepsearch_flow.graph import can_propose_brief_draft, validate_evidence_chain
from deepsearch_flow.runner import execute_run
from deepsearch_flow.schemas import Document, SearchResult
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
                    '"initial_clues":["Valorant"],"plan_steps":["查武器"],"done_criteria":["全链实证"]}'
                )
            )
        if self.calls == 2:
            # 第1轮故意先试探 propose_brief_draft（应被门禁拒绝）+ 发 4 个 task（第4个被并发上限拦截，第2个超时）
            return AIMessage(
                content="",
                tool_calls=[
                    {"id": "premature_d", "name": "propose_brief_draft", "args": {"target_assumption": "早改", "new_hypothesis": "不该放行", "reason": "太早"}},
                    {"id": "tk1", "name": "task", "args": {"agent_type": "explorer", "instruction": "查 Valorant 武器及别名", "context_mode": "isolated"}},
                    {"id": "tk2", "name": "task", "args": {"agent_type": "explorer", "instruction": "slow_branch", "context_mode": "isolated"}},
                    {"id": "tk3", "name": "task", "args": {"agent_type": "verifier", "instruction": "反向核验星桥纪", "context_mode": "snapshot", "focus_entity": "星桥纪"}},
                    {"id": "tk4", "name": "task", "args": {"agent_type": "explorer", "instruction": "超额第4个任务", "context_mode": "isolated"}},
                ],
            )
        if self.calls == 3:
            # 经过多轮尝试与冲突后，建两个临时副本 D1（待写回）和 D2（待丢弃），同时尝试未闭合交卷（应被证据链门禁拦截）
            return AIMessage(
                content="",
                tool_calls=[
                    {"id": "d1", "name": "propose_brief_draft", "args": {"target_assumption": "只查近战刀", "new_hypothesis": "扩展到近距离武器含霰弹枪", "reason": "verifier 报 premise_conflict"}},
                    {"id": "d2", "name": "propose_brief_draft", "args": {"target_assumption": "母公司疑点", "new_hypothesis": "换成其他母公司", "reason": "备用排查"}},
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
                    },
                ],
            )
        if self.calls == 4:
            # 带临时副本 D1 派 verifier 实证核验
            return AIMessage(
                content="",
                tool_calls=[
                    {"id": "tk_d1", "name": "task", "args": {"agent_type": "verifier", "instruction": "按副本 D1 核验 Bucky/重炮", "context_mode": "snapshot", "focus_entity": "重炮", "draft_id": "D1"}},
                ],
            )
        if self.calls == 5:
            # 写回 D1 到主简报 v2，丢弃 D2，并用完整证据链正式交卷
            return AIMessage(
                content="",
                tool_calls=[
                    {"id": "c_d1", "name": "commit_brief_draft", "args": {"draft_id": "D1", "citation_ids": ["C1"], "resolution_summary": "实证 Bucky 早期译作重炮"}},
                    {"id": "x_d2", "name": "discard_brief_draft", "args": {"draft_id": "D2", "reason": "无需更改母公司"}},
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
                    },
                ],
            )
        return AIMessage(content="done")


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
        self._bound = tools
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
        if "请立即停止调用任何工具" in text:
            return AIMessage(
                content='{"summary":"强制总结保留已收集证据","candidates":["雄鹿"],"aliases":{"Bucky":["雄鹿","重炮"]},"citation_ids":["C1"]}'
            )
        if any(getattr(m, "type", "") == "tool" for m in messages):
            if "临时简报副本 D1" in text:
                return AIMessage(
                    content='{"verdict":"supported","summary":"副本 D1 实证通过 [C1]","candidates":["星桥纪"],"aliases":{"Bucky":["重炮"]},"citation_ids":["C1"]}'
                )
            if "verifier" in text:
                return AIMessage(
                    content='{"verdict":"premise_conflict","summary":"星桥纪吻合多数约束，但与上游只查近战刀假设冲突 [C1]","candidates":["星桥纪"],"aliases":{},"citation_ids":["C1"]}'
                )
            return AIMessage(
                content='{"summary":"发现 Bucky/雄鹿/重炮 对应关系","candidates":["雄鹿"],"aliases":{"Bucky":["雄鹿","重炮"]},"citation_ids":["C1"]}'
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


def test_brief_draft_and_evidence_chain_gates():
    assert can_propose_brief_draft([])[0] is False
    assert can_propose_brief_draft([{"status": "ok", "verdict": None}])[0] is False
    assert can_propose_brief_draft([{"status": "ok", "verdict": "premise_conflict"}])[0] is True
    assert can_propose_brief_draft([{"status": "ok"}, {"status": "ok"}])[0] is True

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


async def test_end_to_end_transactional_brief_gate_timeout_and_resume(tmp_path: Path):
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
    assert summary.brief_version == 2
    assert summary.committed_revisions == 1
    assert summary.subagent_runs == 4  # r1(3) + r3_d1(1)

    ws = RunWorkspace(cfg.runs_dir, "base_run")
    assert "question.txt" in ws.list_uploads()
    assert "01_after_brief" in ws.list_checkpoints()
    slow_art = ws.load_subagent_artifact("r1_s2_exp")
    assert slow_art is not None and slow_art["result"]["status"] == "timed_out"

    # 从 02_after_lead_r1 断点续跑（已有 C1 引用）→ 新建独立目录，原 base_run 不受影响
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
    assert resumed.parent_run_id == "base_run"
    assert (tmp_path / "runs" / "base_run" / "meta.json").exists()


async def test_subagent_quota_and_stagnation_switch_hint(tmp_path: Path):
    """验证：① 单子代理撞自身搜索配额后强制收口总结（不吃光总预算）；② 连续无进展触发换思路提示而非强行改简报。"""
    from deepsearch_flow.events import load_trace_events

    class _GreedyFlash:
        def bind_tools(self, tools):
            return self

        async def ainvoke(self, messages):
            text = "\n".join(str(getattr(m, "content", "")) for m in messages)
            if "停止调用任何工具" in text or "已达到本隔间检索上限" in text:
                return AIMessage(content='{"summary":"配额收口总结","candidates":[],"aliases":{},"citation_ids":[]}')
            if "搜索结果重排过滤器" in text:
                return AIMessage(content='[{"index":1,"score":5,"reason":"ok"}]')
            if "严谨的事实提取专家" in text:
                return AIMessage(content='{"relevant":false,"bullets":[],"aliases":[],"quotes":[]}')
            return AIMessage(
                content="",
                tool_calls=[{"id": f"ws_{len(messages)}", "name": "web_search", "args": {"query": "q_loop", "objective": "loop"}}],
            )

    class _StagnantLead:
        def __init__(self):
            self.n = 0

        def bind_tools(self, tools):
            return self

        async def ainvoke(self, messages):
            self.n += 1
            if self.n == 1:
                return AIMessage(content='{"core_question":"q","answer_format":"短","hard_constraints":["H1"],"plan_steps":["S1"]}')
            if self.n in (2, 3, 4):
                return AIMessage(
                    content="",
                    tool_calls=[{"id": f"t_{self.n}", "name": "task", "args": {"agent_type": "explorer", "instruction": f"round {self.n}"}}],
                )
            return AIMessage(content="stop")

    cfg = FlowConfig(
        lead_model=ModelSpec(model="fake-lead", api_key="k", base_url="http://x"),
        flash_model=ModelSpec(model="fake-flash", api_key="k", base_url="http://x"),
        guardrails=GuardrailConfig(
            max_subagent_concurrency=3,
            max_searches_per_explorer=2,
            stagnation_rounds_trigger=2,
            max_total_tool_calls=50,
            max_total_steps=10,
        ),
        retrieval=RetrievalConfig(rerank_topk=1),
        runs_dir=tmp_path / "runs",
        skills_dir=Path(__file__).resolve().parents[1] / "skills",
        data_dir=Path(__file__).resolve().parents[1] / "data",
    )
    searcher = MultiSourceSearcher(
        [_FakeSearcher([SearchResult(title="T", url="https://example.com/t", snippet="s", source="fake")])]
    )
    summary = await execute_run(
        cfg=cfg,
        question="test stagnation",
        question_id="Q_STAG",
        run_id="stag_run",
        lead_llm=_StagnantLead(),
        flash_llm=_GreedyFlash(),
        searcher=searcher,
        fetcher=_FakeFetcher(),
    )
    assert summary.brief_version == 1  # 未强行篡改简报
    ws = RunWorkspace(cfg.runs_dir, "stag_run")
    events = load_trace_events(ws.trace_path)
    reasons = [(e.get("data") or {}).get("reason") for e in events if e.get("type") == "middleware_block"]
    assert "subagent_search_quota_exceeded" in reasons
    assert "stagnation_switch_approach" in reasons
    # 每个 explorer 最多真正发起 2 次 search（3 轮共 6 次）+ 3 次 task = 9 次，远小于总预算 50
    assert summary.total_tool_calls == 9

