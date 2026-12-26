from __future__ import annotations

import asyncio
from pathlib import Path

from langchain_core.messages import AIMessage

from deepsearch_flow.config import FlowConfig, GuardrailConfig, ModelSpec, RetrievalConfig
from deepsearch_flow.runner import execute_run
from deepsearch_flow.schemas import Document, SearchResult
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
            return AIMessage(content='{"core_question":"找格斗手游","answer_format":"游戏名","hard_constraints":["腾讯代理"],"initial_clues":["Valorant"],"plan_steps":["查武器"],"done_criteria":["verifier supported"]}')
        if self.calls == 2:
            # 故意一次性发 4 个 task，测试 SubagentLimit(max=3) 截断第 4 个且不产生 DanglingToolCall
            return AIMessage(
                content="",
                tool_calls=[
                    {"id": "tk1", "name": "task", "args": {"agent_type": "explorer", "instruction": "查 Valorant 近战武器及别名", "context_mode": "isolated"}},
                    {"id": "tk2", "name": "task", "args": {"agent_type": "explorer", "instruction": "slow_branch", "context_mode": "isolated"}},
                    {"id": "tk3", "name": "task", "args": {"agent_type": "verifier", "instruction": "核验星桥纪是否腾讯代理含重炮", "context_mode": "snapshot", "focus_entity": "星桥纪"}},
                    {"id": "tk4", "name": "task", "args": {"agent_type": "explorer", "instruction": "超额第4个任务", "context_mode": "isolated"}},
                ],
            )
        return AIMessage(
            content="",
            tool_calls=[
                {"id": "sub1", "name": "submit_answer", "args": {"final_answer": "星桥纪", "rationale": "腾讯代理格斗手游《星桥纪》含角色重炮，与 Valorant 武器 Bucky/雄鹿/重炮同名 [C1]", "citation_ids": ["C1"]}}
            ],
        )


class _FakeResumeLead:
    def bind_tools(self, tools):
        return self

    async def ainvoke(self, messages):
        return AIMessage(
            content="",
            tool_calls=[
                {"id": "sub_r", "name": "submit_answer", "args": {"final_answer": "星桥纪", "rationale": "续跑验证通过 [C1]", "citation_ids": ["C1"]}}
            ],
        )


class _FakeFlash:
    def bind_tools(self, tools):
        self._bound = tools
        return self

    async def ainvoke(self, messages):
        text = "\n".join(str(getattr(m, "content", "")) for m in messages)
        if "slow_branch" in text:
            await asyncio.sleep(2.0)  # 触发子代理超时隔离
            return AIMessage(content='{"summary":"too late"}')
        if "搜索结果重排过滤器" in text:
            return AIMessage(content='[{"index":1,"score":9.5,"reason":"权威条目"}]')
        if "严谨的事实提取专家" in text:
            return AIMessage(
                content='{"relevant":true,"bullets":["Valorant 霰弹枪 Bucky 国服称雄鹿，台服/早期称重炮"],"aliases":["Bucky: 雄鹿 / 重炮"],"quotes":["Bucky 在中文语境中称雄鹿，早期译作重炮。"]}'
            )
        if any(getattr(m, "type", "") == "tool" for m in messages):
            if "verifier" in text:
                return AIMessage(
                    content='{"verdict":"supported","summary":"核验通过，含重炮角色 [C1]","candidates":["星桥纪"],"aliases":{"星桥纪":["Final Fighter"]},"citation_ids":["C1"]}'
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
        self.last_error = None
        self._rows = rows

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


async def test_end_to_end_concurrency_timeout_and_resume(tmp_path: Path):
    cfg = FlowConfig(
        lead_model=ModelSpec(model="fake-lead", api_key="k", base_url="http://x"),
        flash_model=ModelSpec(model="fake-flash", api_key="k", base_url="http://x"),
        guardrails=GuardrailConfig(max_subagent_concurrency=3, subagent_timeout_s=0.4, max_total_steps=8),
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
    assert summary.subagent_runs == 3  # 第 4 个被硬拦截

    ws = RunWorkspace(cfg.runs_dir, "base_run")
    assert "question.txt" in ws.list_uploads()
    assert "01_after_brief" in ws.list_checkpoints()
    assert ws.answer_path.exists() and ws.citations_path.exists()
    slow_art = ws.load_subagent_artifact("r1_s2_exp")
    assert slow_art is not None and slow_art["result"]["status"] == "timed_out"

    # 从 01_after_brief 断点续跑 → 新建独立目录，原 base_run 不受影响
    resumed = await execute_run(
        cfg=cfg,
        question="这款格斗手游的名字是什么？",
        question_id="Q4",
        ground_truth="星桥纪",
        run_id="resumed_run",
        parent_run_id="base_run",
        resume_checkpoint_step="01_after_brief",
        lead_llm=_FakeResumeLead(),
        flash_llm=_FakeFlash(),
        searcher=searcher,
        fetcher=_FakeFetcher(),
    )
    assert resumed.status == "completed"
    assert resumed.parent_run_id == "base_run"
    assert resumed.resumed_from_step == "01_after_brief"
    assert (tmp_path / "runs" / "base_run" / "meta.json").exists()
