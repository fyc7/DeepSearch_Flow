"""跨隔间复用抓取全文，压缩缓存只复用当前选段对应的证据。"""

import json
import re
from pathlib import Path
from unittest.mock import Mock

import httpx
from langchain_core.messages import AIMessage

from deepsearch_flow.config import FlowConfig, ModelSpec
from deepsearch_flow.events import TraceEmitter, load_trace_events
from deepsearch_flow.middlewares import BudgetGuard
from deepsearch_flow.schemas import SearchBatch, SearchResult
from deepsearch_flow.subagents import execute_search_pipeline
from deepsearch_flow.tools.citations import CitationRegistry
from deepsearch_flow.tools.compress import COMPRESS_SYSTEM
from deepsearch_flow.tools.fetch_tool import SimpleFetcher
from deepsearch_flow.tools.rerank import RERANK_SYSTEM
from deepsearch_flow.workspace import RunWorkspace


async def test_reselect_full_page_before_compress_cache_lookup(tmp_path: Path) -> None:
    url = "https://example.org/report"
    # 每块只在非重叠区放一个标记。两组各九块，第二组全在旧截断点之后。
    strides = ["." * 680] * 28
    for start, label in [(0, "alpha-left"), (19, "beta-right")]:
        for i in range(9):
            strides[start + i] = ("." * 250 + f"{label}-{i}").ljust(680, ".")
    page = "".join(strides)
    serve = Mock(return_value=httpx.Response(200, html=f"<html><body>{page}</body></html>"))

    class Search:
        async def search_batch(self, query, **kwargs):
            return SearchBatch(query=query, results=[SearchResult(url=url, title="Report")])

    extracted = []
    calls = []

    class Flash:
        async def ainvoke(self, messages):
            calls.append(messages[0].content)
            if messages[0].content == RERANK_SYSTEM:
                return AIMessage(content='[{"index":1,"score":9,"page_type":"article","coverage":"both"}]')
            body = messages[-1].content.split("正文：\n", 1)[1]
            extracted.append(body)
            quotes = re.findall(r"(?:alpha-left|beta-right)-\d", body)
            return AIMessage(content=json.dumps({"relevant": True, "quotes": quotes[:1]}))

    spec = ModelSpec(model="fake", api_key="fake", base_url="http://localhost")
    cfg = FlowConfig(lead_model=spec, flash_model=spec)
    ws = RunWorkspace(tmp_path, "fulltext")
    ws._init_dirs()
    fetcher = SimpleFetcher(cfg.retrieval)
    url_cache = {}
    shared = dict(
        question="Which record?",
        agent_label="explorer",
        cfg=cfg,
        searcher=Search(),
        fetcher=fetcher,
        flash_llm=Flash(),
        citations=CitationRegistry(),
        workspace=ws,
        emitter=TraceEmitter(ws.trace_path, ws.run_id),
        token_sink=lambda _: None,
        budget=BudgetGuard(cfg.guardrails),
        source_errors_acc={},
        url_cache=url_cache,
        compress_cache={},
    )

    async def lookup(query: str, objective: str = "lookup") -> list[str]:
        payload, _, _ = await execute_search_pipeline(
            query=query, objective=objective, seen_urls=set(),
            parent_span_id=f"agent-{len(calls)}", **shared,
        )
        assert url_cache[url].content == page
        return json.loads(payload)["evidence"][0]["quotes"]

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
        fetcher._client = client
        assert await lookup("alpha") == ["alpha-left-0"]
        # 同一网址、同一目标，查询换成尾部关键词，不能沿用第一份证据。
        assert await lookup("beta") == ["beta-right-0"]
        # 查询仍是 beta，但目标的两个关键词让前面的段落排名更高。
        assert await lookup("beta", "alpha left") == ["alpha-left-0"]
        # 回到第一次的目标和选段，复用证据，只调用网页重排。
        assert await lookup("alpha") == ["alpha-left-0"]

    serve.assert_called_once()
    assert calls == [RERANK_SYSTEM, COMPRESS_SYSTEM] * 3 + [RERANK_SYSTEM]
    for body, first_block in zip(extracted, (0, 19, 0), strict=True):
        assert len(body) <= 6414
        assert body.split("\n\n") == [page[i * 680 : i * 680 + 800] for i in range(first_block, first_block + 8)]

    events = [e["data"] for e in load_trace_events(ws.trace_path) if e["type"] == "fetch_compress"]
    assert [e["source_chars"] for e in events] == [len(page)] * 4
    assert [e["input_chars"] for e in events] == [len(body) for body in (*extracted, extracted[0])]
    assert [e["compressed_from_cache"] for e in events] == [False, False, False, True]
