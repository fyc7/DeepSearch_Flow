# -*- coding: utf-8 -*-
"""v0.8.0 离线单测：官方学术 API 抓手/独立检索 + 实体槽位向后兼容 + 终审/拆题通用 Prompt 规则。"""
from __future__ import annotations

import json
from pathlib import Path

import httpx

from deepsearch_flow.config import FlowConfig, ModelSpec, RetrievalConfig
from deepsearch_flow.events import TraceEmitter
from deepsearch_flow.graph import BRIEF_PROMPT, MENTOR_ALIGN_PROMPT
from deepsearch_flow.middlewares import BudgetGuard
from deepsearch_flow.schemas import Document, ResearchBrief
from deepsearch_flow.subagents import execute_search_pipeline
from deepsearch_flow.tools.academic import AcademicApiFetcher, search_academic
from deepsearch_flow.tools.citations import CitationRegistry
from deepsearch_flow.tools.fetch_tool import HybridFetcher
from deepsearch_flow.workspace import RunWorkspace


def test_research_brief_entities_and_prompt_rules_are_generic():
    old = ResearchBrief(core_question="Q", hard_constraints=["c1"])
    assert old.target_ref == "" and old.entities == []
    new = ResearchBrief(
        core_question="Q",
        target_ref="E2 的某个属性",
        entities=[{"slot": "E1", "orig": "source_obj", "role": "前提"}, {"slot": "E2", "orig": "target_obj", "role": "目标"}],
        hard_constraints=["c1"],
    )
    assert len(new.entities) == 2 and new.target_ref == "E2 的某个属性"
    assert "target_ref" in BRIEF_PROMPT and "entities" in BRIEF_PROMPT
    assert "主干桥接" in MENTOR_ALIGN_PROMPT and "否定/穷尽条件" in MENTOR_ALIGN_PROMPT
    from deepsearch_flow.mentor import MENTOR_WATCH_PROMPT
    assert "A + Δ = B" in MENTOR_ALIGN_PROMPT and "A + Δ = B" in MENTOR_WATCH_PROMPT


async def test_academic_api_fetcher_routes_pubmed_doi_arxiv_and_openalex(monkeypatch):
    pubmed_xml = """<PubmedArticleSet><PubmedArticle><MedlineCitation><Article>
        <Journal><Title>Plant Demo J</Title><JournalIssue><PubDate><Year>2023</Year></PubDate></JournalIssue></Journal>
        <ArticleTitle>Demo Protein Study</ArticleTitle>
        <Abstract><AbstractText Label="RESULT">Protein X showed clear biochemical activity in vitro across three replicates.</AbstractText></Abstract>
    </Article></MedlineCitation><PubmedData><ArticleIdList>
        <ArticleId IdType="pmc">PMC123456</ArticleId>
    </ArticleIdList></PubmedData></PubmedArticle></PubmedArticleSet>"""
    fulltext_xml = "<article><body><sec><title>Results</title>" + ("<p>Detailed open access experimental evidence about Protein X.</p>" * 240) + "<p>LATE_RESULT</p></sec></body></article>"
    arxiv_xml = """<feed xmlns="http://www.w3.org/2005/Atom"><entry>
        <id>http://arxiv.org/abs/2401.12345v1</id>
        <title>Demo Preprint</title>
        <published>2024-01-20T00:00:00Z</published>
        <summary>This preprint demonstrates a reproducible retrieval benchmark with open code and quantitative benchmark results.</summary>
        <author><name>Alice Smith</name></author>
    </entry></feed>"""

    class _Resp:
        def __init__(self, status_code=200, text="", data=None):
            self.status_code = status_code
            self.text = text
            self._data = data

        def raise_for_status(self):
            if self.status_code >= 400:
                raise RuntimeError(f"HTTP {self.status_code}")

        def json(self):
            return self._data

    class _FakeClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url):
            from urllib.parse import unquote
            u = unquote(url)
            if "eutils.ncbi.nlm.nih.gov" in u:
                return _Resp(200, text=pubmed_xml)
            if "PMC123456/fullTextXML" in u:
                return _Resp(200, text=fulltext_xml)
            if "europepmc/webservices/rest/search" in u and "10.1000/nonbio" in u:
                return _Resp(200, data={"resultList": {"result": []}})
            if "europepmc/webservices/rest/search" in u and "10.1000/bio_closed" in u:
                return _Resp(200, data={"resultList": {"result": [{
                    "title": "Closed Bio Paper",
                    "abstractText": "Official abstract from Europe PMC describing significant findings for non-open-access publication.",
                    "journalTitle": "Bio J",
                    "pubYear": "2022",
                    "isOpenAccess": "N",
                }]}})
            if "api.openalex.org/works/" in u:
                return _Resp(200, data={
                    "title": "CS DOI Paper",
                    "publication_year": 2021,
                    "abstract_inverted_index": {"Open": [0], "metadata": [1], "abstract": [2], "works": [3], "cleanly": [4]},
                    "best_oa_location": {"pdf_url": "https://oa.example/paper.pdf"},
                })
            if "export.arxiv.org/api/query" in u:
                return _Resp(200, text=arxiv_xml)
            return _Resp(404)

    monkeypatch.setattr(httpx, "AsyncClient", _FakeClient)
    af = AcademicApiFetcher(RetrievalConfig())
    assert af.matches("https://pubmed.ncbi.nlm.nih.gov/37976211/") is True
    assert af.matches("https://doi.org/10.1000/bio_closed") is True
    assert af.matches("https://arxiv.org/abs/2401.12345") is True
    assert af.matches("https://en.wikipedia.org/wiki/Python") is False

    # PubMed -> 自动升级拿 Europe PMC OA 全文 XML
    d_pm = await af.fetch("https://pubmed.ncbi.nlm.nih.gov/37976211/")
    assert d_pm.fetcher == "europepmc_oa" and "Detailed open access" in d_pm.content
    assert len(d_pm.content) > 12000 and "LATE_RESULT" in d_pm.content

    # 非 OA DOI -> 官方摘要
    d_bio = await af.fetch("https://doi.org/10.1000/bio_closed")
    assert d_bio.fetcher == "europepmc_meta" and "非 OA 正文未公开" in d_bio.content

    # Europe PMC 未命中的 DOI -> OpenAlex 倒排索引重建摘要
    d_oa = await af.fetch("https://doi.org/10.1000/nonbio")
    assert d_oa.fetcher == "openalex_meta" and "Open metadata abstract works cleanly" in d_oa.content

    # arXiv Atom
    d_ax = await af.fetch("https://arxiv.org/abs/2401.12345")
    assert d_ax.fetcher == "arxiv_api" and "reproducible retrieval benchmark" in d_ax.content


async def test_hybrid_fetcher_prioritizes_academic_and_skips_for_normal_urls():
    calls: list[str] = []

    class _Special:
        name = "academic_api"

        def matches(self, url):
            return "doi.org/" in url

        async def fetch(self, url, query=None):
            calls.append("academic")
            return Document(url=url, title="DOI", content="A" * 120, fetcher="europepmc_meta", quality="ok")

    class _General:
        name = "simple"

        async def fetch(self, url, query=None):
            calls.append("simple")
            return Document(url=url, title="Web", content="B" * 120, fetcher="simple", quality="ok")

    hf = HybridFetcher([_Special(), _General()])
    d1 = await hf.fetch("https://doi.org/10.1000/xyz")
    assert d1.fetcher == "europepmc_meta" and calls == ["academic"]

    calls.clear()
    d2 = await hf.fetch("https://example.org/news")
    assert d2.fetcher == "simple" and calls == ["simple"]


async def test_search_academic_and_batch_override_pipeline(tmp_path: Path, monkeypatch):
    from langchain_core.messages import AIMessage

    class _Resp:
        def __init__(self, status_code=200, text="", data=None):
            self.status_code = status_code
            self.text = text
            self._data = data

        def raise_for_status(self):
            return None

        def json(self):
            return self._data

    class _FakeClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url):
            if "europepmc" in url:
                return _Resp(data={"resultList": {"result": [{
                    "title": "Demo EPMC", "doi": "10.1000/epmc", "journalTitle": "J", "pubYear": "2024",
                    "abstractText": "Quantitative academic findings for benchmark query.",
                }]}})
            return _Resp(text="<feed xmlns='http://www.w3.org/2005/Atom'></feed>")

    monkeypatch.setattr(httpx, "AsyncClient", _FakeClient)
    batch = await search_academic("demo benchmark", max_results=3)
    assert batch.empty_reason == "ok" and batch.source_counts["europepmc"] == 1
    assert batch.results[0].url == "https://doi.org/10.1000/epmc"

    class _Flash:
        async def ainvoke(self, messages):
            txt = str(messages[0].content)
            if "重排过滤器" in txt:
                return AIMessage(content='[{"index": 1, "page_type": "paper", "coverage": "both", "score": 9, "reason": "ok"}]')
            return AIMessage(content='{"relevant": true, "bullets": ["hit"], "aliases": [], "quotes": ["Quantitative academic findings"]}')

    class _Fetcher:
        async def fetch(self, url, query=None):
            return Document(url=url, title="Demo EPMC", content="Quantitative academic findings for benchmark query.", fetcher="europepmc_meta", quality="ok")

    cfg = FlowConfig(
        lead_model=ModelSpec(model="m", api_key="k", base_url="http://x"),
        flash_model=ModelSpec(model="m", api_key="k", base_url="http://x"),
        runs_dir=tmp_path / "runs",
    )
    ws = RunWorkspace(cfg.runs_dir, "acad_test")
    em = TraceEmitter(ws.trace_path, "acad_test")
    out, cids, _ = await execute_search_pipeline(
        query="demo benchmark", objective="obj", question="Q", agent_label="explorer:1", parent_span_id="s1",
        cfg=cfg, searcher=None, fetcher=_Fetcher(), flash_llm=_Flash(),
        citations=CitationRegistry(), workspace=ws, emitter=em,
        token_sink=lambda _: None, budget=BudgetGuard(cfg.guardrails),
        seen_urls=set(), source_errors_acc={}, batch_override=batch, source_tag="学术",
    )
    assert cids and "europepmc_meta" in out
    evts = [json.loads(l) for l in ws.trace_path.read_text(encoding="utf-8").splitlines() if l.strip()]
    sb = [e for e in evts if e["type"] == "search_batch"][0]
    assert sb["data"]["academic_only"] is True and sb["title"].startswith("[学术]")


async def test_v081_subagent_search_cap_and_executed_queries(tmp_path: Path):
    from langchain_core.messages import AIMessage

    from deepsearch_flow.config import GuardrailConfig
    from deepsearch_flow.schemas import SearchBatch, SearchResult
    from deepsearch_flow.skills import SkillRegistry
    from deepsearch_flow.subagents import run_subagent

    turn_idx = 0

    class _RunawayFlash:
        def bind_tools(self, _tools):
            return self

        async def ainvoke(self, messages):
            nonlocal turn_idx
            turn_idx += 1
            if turn_idx == 1:
                # 单轮企图并发派发 5 个英文查询，但单隔间上限为 2
                tcs = [
                    {"id": f"tc_{i}", "name": "web_search", "args": {"query": f"english query {i}"}}
                    for i in range(1, 6)
                ]
                return AIMessage(content="", tool_calls=tcs)
            return AIMessage(content='{"summary": "done", "candidates": ["C"], "aliases": {}, "citation_ids": []}')

    class _StubSearcher:
        async def search_batch(self, query, workspace=None, use_cache=True):
            return SearchBatch(query=query, results=[], empty_reason="no_results")

    class _StubFetcher:
        async def fetch(self, url, query=None):
            raise RuntimeError("unused")

    cfg = FlowConfig(
        lead_model=ModelSpec(model="m", api_key="k", base_url="http://x"),
        flash_model=ModelSpec(model="m", api_key="k", base_url="http://x"),
        guardrails=GuardrailConfig(max_searches_per_subagent=2, max_total_tool_calls=45),
        runs_dir=tmp_path / "runs",
    )
    ws = RunWorkspace(cfg.runs_dir, "cap_test")
    em = TraceEmitter(ws.trace_path, "cap_test")
    budget = BudgetGuard(cfg.guardrails)
    res, _ = await run_subagent(
        task_id="r1_s1_exp",
        agent_type="explorer",
        instruction="中文任务指令：请用中英文并行检索",
        context_mode="isolated",
        focus_entity="",
        question="一个中文问题",
        brief=ResearchBrief(core_question="Q", hard_constraints=["c1"]),
        snapshot_summary="",
        known_aliases={},
        cfg=cfg,
        flash_llm=_RunawayFlash(),
        searcher=_StubSearcher(),
        fetcher=_StubFetcher(),
        skills=SkillRegistry(tmp_path),
        citations=CitationRegistry(),
        workspace=ws,
        emitter=em,
        budget=budget,
        token_sink=lambda _: None,
    )
    # 单隔间只允许真实执行 2 次搜索，且 executed_queries 精准记录英文原词而非中文指令
    assert res.tool_calls == 2 and budget.tool_calls == 2
    assert res.executed_queries == ["english query 1", "english query 2"]


async def test_v082_brief_plan_retries_and_falls_back_nonempty(tmp_path: Path):
    from langchain_core.messages import AIMessage

    from deepsearch_flow.config import GuardrailConfig
    from deepsearch_flow.runner import execute_run
    from deepsearch_flow.schemas import SearchBatch
    from deepsearch_flow.tools.fetch_tool import SimpleFetcher

    calls = 0

    class _BadBriefThenStopLead:
        def bind_tools(self, _tools):
            return self

        async def ainvoke(self, messages):
            nonlocal calls
            calls += 1
            if calls <= 2:
                # 连续两次输出畸形 JSON，验证 brief_plan 重试 1 次并以原题保底（绝不产出 0 条铁律）
                return AIMessage(content="not valid json {{{")
            return AIMessage(content="", tool_calls=[])

    class _EmptyFlash:
        async def ainvoke(self, messages):
            return AIMessage(content='{"final_answer":"","rationale":"无证据","citation_ids":[],"constraint_checklist":[]}')

    class _StubSearcher:
        async def search_batch(self, query, workspace=None, use_cache=True):
            return SearchBatch(query=query, results=[], empty_reason="no_results")

    cfg = FlowConfig(
        lead_model=ModelSpec(model="m", api_key="k", base_url="http://x"),
        flash_model=ModelSpec(model="m", api_key="k", base_url="http://x"),
        guardrails=GuardrailConfig(max_total_steps=4, max_total_tool_calls=10),
        runs_dir=tmp_path / "runs",
    )
    summary = await execute_run(
        cfg=cfg,
        question="验证保底硬约束的原题",
        question_id="QT82",
        ground_truth="x",
        run_id="brief_fallback_test",
        lead_llm=_BadBriefThenStopLead(),
        flash_llm=_EmptyFlash(),
        mentor_llm=_EmptyFlash(),
        searcher=_StubSearcher(),
        fetcher=SimpleFetcher(cfg.retrieval),
    )
    evts = [json.loads(l) for l in (cfg.runs_dir / "brief_fallback_test/workspace/trace.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    bp = [e for e in evts if e["type"] == "node_end" and e.get("span_id") == "brief_plan"][0]
    assert bp["status"] == "warn" and bp["data"]["hard_constraints"] == ["验证保底硬约束的原题"]
    assert calls >= 3 and summary.chain_complete is False
