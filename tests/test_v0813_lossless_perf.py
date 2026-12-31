# -*- coding: utf-8 -*-
"""v0.8.13 严格零损失提效单测：#1 静态 SystemMessage 前缀、#2 压缩缓存、#5 连接池复用、#6 批跑受控并发。"""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

from deepsearch_flow.config import FlowConfig, GuardrailConfig, ModelSpec, RetrievalConfig
from deepsearch_flow.events import TraceEmitter
from deepsearch_flow.middlewares import BudgetGuard
from deepsearch_flow.runner import BatchManager
from deepsearch_flow.schemas import Document, HypothesisItem, ResearchBrief, RunSummary, SearchBatch, SearchResult
from deepsearch_flow.skills import SkillRegistry
from deepsearch_flow.subagents import execute_search_pipeline, verify_hypothesis_item
from deepsearch_flow.tools.citations import CitationRegistry
from deepsearch_flow.tools.compress import COMPRESS_SYSTEM, compress_document
from deepsearch_flow.tools.fetch_tool import HybridFetcher, SimpleFetcher
from deepsearch_flow.tools.rerank import RERANK_SYSTEM, rerank_search_results
from deepsearch_flow.workspace import RunWorkspace


def _cfg(tmp_path: Path) -> FlowConfig:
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


class _RecordingLLM:
    def __init__(self, reply: str):
        self.reply = reply
        self.calls: list[list] = []

    async def ainvoke(self, messages):
        self.calls.append(list(messages))
        return AIMessage(content=self.reply)


def test_pc_split_system_and_user_for_compress_rerank_hyp(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)

    async def _run():
        # 1) compress_document
        llm_c = _RecordingLLM('{"relevant": true, "bullets": ["fact"], "aliases": [], "quotes": ["fact"]}')
        await compress_document(llm_c, question="Q?", objective="obj1", doc=Document(url="https://a", title="A", content="fact body"))
        await compress_document(llm_c, question="Q?", objective="obj2", doc=Document(url="https://b", title="B", content="other body"))
        assert len(llm_c.calls) == 2
        assert isinstance(llm_c.calls[0][0], SystemMessage) and isinstance(llm_c.calls[0][1], HumanMessage)
        assert llm_c.calls[0][0].content == COMPRESS_SYSTEM == llm_c.calls[1][0].content
        assert llm_c.calls[0][1].content.startswith("原始问题：Q?")

        # 2) rerank_search_results
        llm_r = _RecordingLLM('[{"index": 1, "page_type": "article", "coverage": "both", "score": 8, "reason": "ok"}]')
        res = [SearchResult(title="T", url="https://a", snippet="S", source="exa")]
        await rerank_search_results(llm_r, question="Q?", objective="obj", query="q1", results=res)
        assert isinstance(llm_r.calls[0][0], SystemMessage) and isinstance(llm_r.calls[0][1], HumanMessage)
        assert llm_r.calls[0][0].content == RERANK_SYSTEM
        assert llm_r.calls[0][1].content.startswith("问题：Q?")

        # 3) verify_hypothesis_item (lightweight)
        ws = RunWorkspace(cfg.runs_dir, "hyp_test")
        ws._init_dirs()
        em = TraceEmitter(ws.trace_path, ws.run_id)
        llm_h = _RecordingLLM('{"verdict": "insufficient", "summary": "none", "citation_ids": []}')

        class _NoSearcher:
            async def search_batch(self, query: str, **kw):
                return SearchBatch(query=query, results=[], source_counts={}, source_errors={})

        await verify_hypothesis_item(
            hypothesis=HypothesisItem(id="H1", claim="test claim"),
            query="q",
            question="Q?",
            brief=ResearchBrief(question="Q?", hard_constraints=["c1"]),
            snapshot_summary="",
            known_aliases={},
            cfg=cfg,
            flash_llm=llm_h,
            searcher=_NoSearcher(),
            fetcher=SimpleFetcher(cfg.retrieval),
            skills=SkillRegistry(cfg.skills_dir),
            citations=CitationRegistry(),
            workspace=ws,
            emitter=em,
            budget=BudgetGuard(cfg.guardrails),
            token_sink=lambda _u: None,
            rejected_clues=[],
        )
        assert len(llm_h.calls) == 1
        assert isinstance(llm_h.calls[0][0], SystemMessage) and isinstance(llm_h.calls[0][1], HumanMessage)
        assert "只输出合法 JSON" in llm_h.calls[0][0].content
        assert llm_h.calls[0][1].content.startswith("原题：Q?")

    asyncio.run(_run())


def test_compress_cache_hits_same_obj_and_misses_diff_obj_or_upgraded_doc(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    ws = RunWorkspace(cfg.runs_dir, "cc_test")
    ws._init_dirs()
    em = TraceEmitter(ws.trace_path, ws.run_id)

    class _OneSearcher:
        async def search_batch(self, query: str, **kw):
            return SearchBatch(
                query=query,
                results=[SearchResult(title="Page", url="https://example.com/p", snippet="snippet text long enough to pass", source="exa")],
                source_counts={"exa": 1},
                source_errors={},
            )

    class _MutableFetcher:
        def __init__(self):
            self.doc = Document(url="https://example.com/p", title="Page", content="alpha fact body", fetcher="simple", quality="ok")

        async def fetch(self, url: str, query: str = ""):
            return self.doc

    llm_calls = 0

    class _CountingLLM:
        async def ainvoke(self, messages):
            nonlocal llm_calls
            llm_calls += 1
            if isinstance(messages[0], SystemMessage) and "重排过滤器" in messages[0].content:
                return AIMessage(content='[{"index": 1, "page_type": "article", "coverage": "both", "score": 8, "reason": "ok"}]')
            return AIMessage(content='{"relevant": true, "bullets": ["alpha fact"], "aliases": [], "quotes": ["alpha fact"]}')

    async def _run():
        fetcher = _MutableFetcher()
        llm = _CountingLLM()
        url_cache: dict[str, Document] = {}
        compress_cache: dict[tuple[str, str, str], object] = {}
        kw = dict(
            question="Q?",
            agent_label="explorer",
            parent_span_id="p",
            cfg=cfg,
            searcher=_OneSearcher(),
            fetcher=fetcher,
            flash_llm=llm,
            citations=CitationRegistry(),
            workspace=ws,
            emitter=em,
            token_sink=lambda _u: None,
            budget=BudgetGuard(cfg.guardrails),
            source_errors_acc={},
            url_cache=url_cache,
            compress_cache=compress_cache,
        )
        # Call 1: rerank + compress (2 LLM calls)
        await execute_search_pipeline(query="q1", objective="Find alpha", seen_urls=set(), **kw)
        assert llm_calls == 2
        # Call 2: whitespace/case variant objective + identical cached doc -> rerank only, compress cached! (total 3)
        await execute_search_pipeline(query="q2", objective="  find   ALPHA ", seen_urls=set(), **kw)
        assert llm_calls == 3
        # Call 3: different objective -> must re-compress! (total 5)
        await execute_search_pipeline(query="q3", objective="Find beta", seen_urls=set(), **kw)
        assert llm_calls == 5
        # Call 4: upgraded doc content -> must re-compress! (total 7)
        url_cache["https://example.com/p"] = Document(url="https://example.com/p", title="Page", content="alpha beta UPDATED", fetcher="simple", quality="ok")
        await execute_search_pipeline(query="q4", objective="Find alpha", seen_urls=set(), **kw)
        assert llm_calls == 7

    asyncio.run(_run())


def test_fetcher_session_reuses_single_client(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    simple = SimpleFetcher(cfg.retrieval)
    hybrid = HybridFetcher([simple])

    async def _run():
        await hybrid.open_session()
        c1 = simple._client
        assert c1 is not None
        await hybrid.open_session()
        assert simple._client is c1
        await hybrid.close_session()
        assert simple._client is None

    asyncio.run(_run())


def test_batch_manager_controlled_concurrency(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    mgr = BatchManager(cfg)
    active = 0
    max_seen = 0

    async def _fake_execute_run(**kw):
        nonlocal active, max_seen
        active += 1
        max_seen = max(max_seen, active)
        await asyncio.sleep(0.05)
        active -= 1
        return RunSummary(run_id=f"r_{kw.get('question_id')}", question=kw["question"], status="completed")

    async def _run():
        jobs = [
            {"question_id": "Q1", "question": "q1"},
            {"question_id": "Q2", "question": "q2"},
            {"question_id": "Q3", "question": "q3"},
        ]
        with patch("deepsearch_flow.runner.execute_run", side_effect=_fake_execute_run):
            mgr.start_jobs(jobs, label="test-conc", concurrency=2)
            assert mgr.active_task is not None
            await mgr.active_task
        assert mgr.batch_info["done"] == 3
        assert mgr.batch_info["running"] is False
        assert max_seen == 2

    asyncio.run(_run())
