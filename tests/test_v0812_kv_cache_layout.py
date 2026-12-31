from __future__ import annotations

import asyncio
from pathlib import Path

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

from deepsearch_flow.config import FlowConfig, GuardrailConfig, ModelSpec, RetrievalConfig
from deepsearch_flow.events import TraceEmitter
from deepsearch_flow.graph import LEAD_DYNAMIC_TEMPLATE, LEAD_SYSTEM, build_flow_runtime
from deepsearch_flow.middlewares import BudgetGuard
from deepsearch_flow.schemas import Document, ResearchBrief, TokenTotals
from deepsearch_flow.skills import SkillRegistry
from deepsearch_flow.subagents import run_subagent
from deepsearch_flow.tools.citations import CitationRegistry
from deepsearch_flow.tools.compress import CHUNK_RERANK_PROMPT, COMPRESS_PROMPT
from deepsearch_flow.tools.rerank import RERANK_PROMPT
from deepsearch_flow.tools.search_tool import MultiSourceSearcher
from deepsearch_flow.workspace import RunWorkspace


def _dummy_cfg(tmp_path: Path) -> FlowConfig:
    spec = ModelSpec(model="fake", api_key="k", base_url="http://localhost")
    return FlowConfig(
        lead_model=spec,
        flash_model=spec,
        mentor_model=spec,
        guardrails=GuardrailConfig(),
        retrieval=RetrievalConfig(),
        runs_dir=tmp_path / "runs",
        skills_dir=Path(__file__).resolve().parents[1] / "skills",
        data_dir=tmp_path / "data",
    )


class _EmptySearcher(MultiSourceSearcher):
    def __init__(self):
        pass

    async def search_batch(self, query: str, *, max_results: int = 10, per_source: int = 5):
        from deepsearch_flow.schemas import SearchBatch

        return SearchBatch(query=query, results=[], source_counts={}, source_errors={})


class _DummyFetcher:
    async def fetch(self, url: str, *, query: str = "", max_chars: int = 12000):
        return Document(url=url, title="t", content="body", fetcher="mock", quality="ok")


class _CaptureLeadLLM:
    def __init__(self):
        self.calls: list[list] = []

    def bind_tools(self, tools):
        return self

    async def ainvoke(self, messages):
        self.calls.append(list(messages))
        idx = len(self.calls)
        if idx == 1:
            return AIMessage(
                content="",
                tool_calls=[{"id": "tc_add_1", "name": "add_hypothesis", "args": {"claim": "新线索甲"}}],
            )
        if idx == 2:
            return AIMessage(content="收口完成")
        return AIMessage(content='{"on_track":"on_track","cause":"progress","reason":"ok","diagnose":false,"open_issues":[],"resolved_issues":[],"ledger_ops":[],"recommended_next":[],"guidance":""}')


class _CaptureMentorLLM:
    async def ainvoke(self, messages):
        return AIMessage(
            content='{"on_track":"on_track","cause":"progress","reason":"ok","diagnose":false,"open_issues":[],"resolved_issues":[],"ledger_ops":[],"recommended_next":[],"guidance":""}'
        )


class _CaptureFlashLLM:
    def __init__(self):
        self.calls: list[list] = []

    def bind_tools(self, tools):
        return self

    async def ainvoke(self, messages):
        self.calls.append(list(messages))
        return AIMessage(content='{"summary":"done","candidates":[],"aliases":{},"citation_ids":[]}')


def test_pc1_lead_frozen_system_and_ephemeral_tail_human(tmp_path: Path):
    cfg = _dummy_cfg(tmp_path)
    ws = RunWorkspace(cfg.runs_dir, "pc1_test")
    em = TraceEmitter(ws.trace_path, "pc1_test")
    lead_llm = _CaptureLeadLLM()
    flash_llm = _CaptureFlashLLM()
    mentor_llm = _CaptureMentorLLM()
    citations = CitationRegistry()
    budget = BudgetGuard(cfg.guardrails)
    skills = SkillRegistry(cfg.skills_dir)

    app, _ = build_flow_runtime(
        cfg=cfg,
        lead_llm=lead_llm,
        flash_llm=flash_llm,
        mentor_llm=mentor_llm,
        searcher=_EmptySearcher(),
        fetcher=_DummyFetcher(),
        skills=skills,
        citations=citations,
        workspace=ws,
        emitter=em,
        budget=budget,
        tokens=TokenTotals(),
        resume_from_node="lead_agent",
    )

    init_state = {
        "question": "中文原题：测试缓存前缀稳定",
        "brief": {
            "hard_constraints": ["约束A", "约束B"],
            "target_ref": "E2 的年份",
            "entities": [
                {"role": "主体", "orig": "实体甲", "slot": "E1"},
                {"slot": "E2", "orig": "实体乙", "role": "目标"},
            ],
        },
        "hypotheses": [{"id": "H1", "claim": "初猜1", "status": "pending"}],
        "rejected_clues": [],
        "messages": [HumanMessage(content="原始开题消息")],
        "summary_text": "",
        "known_aliases": {},
        "subagent_results": [],
        "lead_round": 0,
        "done": False,
        "revision_log": [],
        "mentor_reviews": [],
        "mentor_guidance": "",
        "mentor_drift_streak": 0,
        "mentor_last_status": "",
    }
    final_state = asyncio.run(app.ainvoke(init_state))

    # 2 轮 lead_agent + 1 轮 finalize_answer
    assert len(lead_llm.calls) == 3
    r1_msgs, r2_msgs = lead_llm.calls[0], lead_llm.calls[1]

    # 1) 只有第 0 条是 SystemMessage，且跨轮次逐字节完全一致（即便账本/别名/导师提醒已变）
    assert isinstance(r1_msgs[0], SystemMessage) and isinstance(r2_msgs[0], SystemMessage)
    assert r1_msgs[0].content == r2_msgs[0].content
    assert sum(1 for m in r1_msgs if isinstance(m, SystemMessage)) == 1
    assert sum(1 for m in r2_msgs if isinstance(m, SystemMessage)) == 1
    assert "猜测账本" not in r1_msgs[0].content
    assert "原题实体槽位与回指提示" in r1_msgs[0].content
    assert "语种平衡提示" in r1_msgs[0].content

    # 2) 动态账本改由最末尾临时 HumanMessage 注入，且第 2 轮能看到第 1 轮新增的“新线索甲”
    assert isinstance(r1_msgs[-1], HumanMessage) and isinstance(r2_msgs[-1], HumanMessage)
    assert "[猜测账本]" in r1_msgs[-1].content and "[引用索引]" in r1_msgs[-1].content
    assert "新线索甲" not in r1_msgs[-1].content
    assert "新线索甲" in r2_msgs[-1].content

    # 3) 历史 messages 未被临时快照污染
    saved_msgs = final_state["messages"]
    assert all("[本轮实时状态快照" not in str(getattr(m, "content", "")) for m in saved_msgs)

    # 4) 模板占位符完整性断言
    assert "{static_question_block}" in LEAD_SYSTEM
    assert "{hypotheses_json}" in LEAD_DYNAMIC_TEMPLATE


def test_pc2_tool_prompts_static_rules_first():
    # COMPRESS_PROMPT: 规则与 JSON 模板 < question < objective < title < url < content
    c_pos = [
        COMPRESS_PROMPT.index("规则："),
        COMPRESS_PROMPT.index("严格只输出 JSON 对象"),
        COMPRESS_PROMPT.index("{question}"),
        COMPRESS_PROMPT.index("{objective}"),
        COMPRESS_PROMPT.index("{title}"),
        COMPRESS_PROMPT.index("{url}"),
        COMPRESS_PROMPT.index("{content}"),
    ]
    assert c_pos == sorted(c_pos)

    # CHUNK_RERANK_PROMPT: 挑选标准与 JSON 模板 < question < objective < top_k < chunks
    ch_pos = [
        CHUNK_RERANK_PROMPT.index("挑选标准"),
        CHUNK_RERANK_PROMPT.index("严格只输出 JSON 数组"),
        CHUNK_RERANK_PROMPT.index("{question}"),
        CHUNK_RERANK_PROMPT.index("{objective}"),
        CHUNK_RERANK_PROMPT.index("{top_k}"),
        CHUNK_RERANK_PROMPT.index("{chunks}"),
    ]
    assert ch_pos == sorted(ch_pos)

    # RERANK_PROMPT: 硬分类/刻度/JSON 模板 < question < objective < query < candidates
    r_pos = [
        RERANK_PROMPT.index("硬分类："),
        RERANK_PROMPT.index("刻度："),
        RERANK_PROMPT.index("只输出 JSON 数组："),
        RERANK_PROMPT.index("{question}"),
        RERANK_PROMPT.index("{objective}"),
        RERANK_PROMPT.index("{query}"),
        RERANK_PROMPT.index("{candidates}"),
    ]
    assert r_pos == sorted(r_pos)


def test_pc3_subagent_shared_question_prefix_before_task(tmp_path: Path):
    cfg = _dummy_cfg(tmp_path)
    ws = RunWorkspace(cfg.runs_dir, "pc3_test")
    em = TraceEmitter(ws.trace_path, "pc3_test")
    flash_llm = _CaptureFlashLLM()
    citations = CitationRegistry()
    budget = BudgetGuard(cfg.guardrails)
    skills = SkillRegistry(cfg.skills_dir)

    brief_a = ResearchBrief(
        core_question="q",
        target_ref="E1 名称",
        entities=[{"slot": "E1", "orig": "Alpha", "role": "目标"}],
        hard_constraints=["约束1", "约束2"],
    )
    # 故意打乱 entities 字典键序，校验 sort_keys=True 仍产生逐字节相同前缀
    brief_b = ResearchBrief(
        core_question="q",
        target_ref="E1 名称",
        entities=[{"role": "目标", "orig": "Alpha", "slot": "E1"}],
        hard_constraints=["约束1", "约束2"],
    )

    for idx, (brief, instr, avoid) in enumerate(
        [
            (brief_a, "任务一：搜维度A", ["H1 避让项"]),
            (brief_b, "任务二：搜维度B", ["H2 另一避让项"]),
        ],
        start=1,
    ):
        asyncio.run(
            run_subagent(
                task_id=f"t{idx}",
                agent_type="explorer",
                instruction=instr,
                context_mode="isolated",
                focus_entity="",
                question="中文题：测试跨隔间前缀共享",
                brief=brief,
                snapshot_summary="",
                known_aliases={},
                cfg=cfg,
                flash_llm=flash_llm,
                searcher=_EmptySearcher(),
                fetcher=_DummyFetcher(),
                skills=skills,
                citations=citations,
                workspace=ws,
                emitter=em,
                budget=budget,
                token_sink=lambda _: None,
                avoid_scope=avoid,
            )
        )

    assert len(flash_llm.calls) == 2
    h1 = flash_llm.calls[0][1].content
    h2 = flash_llm.calls[1][1].content
    # 恒定段均在动态字段之前
    assert h1.index("原题实体槽位与回指：") < h1.index("【语种平衡提示】") < h1.index("【本轮临时避让范围") < h1.index("当前子任务：")
    # 两份 HumanMessage 在“当前子任务 / 避让范围”之前逐字节一致
    cut1 = h1.index("【本轮临时避让范围")
    cut2 = h2.index("【本轮临时避让范围")
    assert h1[:cut1] == h2[:cut2]
