from __future__ import annotations

from pathlib import Path

from langchain_core.messages import AIMessage

from deepsearch_flow.config import PROJECT_ROOT, RetrievalConfig
from deepsearch_flow.evaluator import quasi_exact_match
from deepsearch_flow.schemas import SearchResult
from deepsearch_flow.skills import SkillRegistry
from deepsearch_flow.tools.citations import CitationRegistry
from deepsearch_flow.tools.rerank import rerank_search_results
from deepsearch_flow.tools.search_tool import (
    DuckDuckGoSearcher,
    ExaSearcher,
    MultiSourceSearcher,
    TavilySearcher,
    build_multi_searcher,
)
from deepsearch_flow.workspace import RunWorkspace


class _StubSource:
    def __init__(self, name: str, rows: list[SearchResult], err: str | None = None):
        self.name = name
        self._rows = rows
        self.last_error = err

    async def search(self, query: str) -> list[SearchResult]:
        if self.last_error:
            return []
        return list(self._rows)


async def test_search_batch_error_distinction_and_snapshot(tmp_path: Path):
    ws = RunWorkspace(tmp_path, "r1")
    all_fail = MultiSourceSearcher([_StubSource("s1", [], "Timeout"), _StubSource("s2", [], "HTTP 403")])
    b1 = await all_fail.search_batch("q_fail", workspace=ws, use_cache=False)
    assert b1.empty_reason == "all_sources_failed"
    assert set(b1.source_errors.keys()) == {"s1", "s2"}

    partial = MultiSourceSearcher([_StubSource("s1", [], "HTTP 429"), _StubSource("s2", [], None)])
    b2 = await partial.search_batch("q_partial", workspace=ws, use_cache=False)
    assert b2.empty_reason == "partial_failure_empty"

    ok_search = MultiSourceSearcher(
        [_StubSource("s1", [SearchResult(title="T1", url="https://example.com/1", snippet="abc", source="s1")])]
    )
    b3 = await ok_search.search_batch("q_ok", workspace=ws, use_cache=True)
    assert b3.empty_reason == "ok" and b3.from_cache is False
    b4 = await ok_search.search_batch("q_ok", workspace=ws, use_cache=True)
    assert b4.from_cache is True and len(b4.results) == 1


async def test_rerank_filters_same_name_noise():
    class _FakeRerankLLM:
        async def ainvoke(self, messages):
            return AIMessage(
                content=(
                    '[{"index": 1, "score": 2, "reason": "风港纪职业，同名噪音"},'
                    ' {"index": 2, "score": 9.5, "reason": "青屿代理冒险手游星桥纪"},'
                    ' {"index": 3, "score": 4.0, "reason": "仅沾边但未涉及核心约束"}]'
                )
            )

    rows = [
        SearchResult(title="星桥纪 - 风港纪 Wiki", url="https://harbor.example/rev", snippet="职业技能", source="wiki"),
        SearchResult(title="星桥纪 - 青屿冒险手游", url="https://baike.example/bridge", snippet="角色流萤 领航员", source="iqs"),
        SearchResult(title="格斗游戏盘点", url="https://list.example/fg", snippet="泛泛推荐", source="exa"),
    ]
    ranked = await rerank_search_results(
        _FakeRerankLLM(),
        question="青屿代理的冒险手游",
        objective="查冒险手游角色",
        query="星桥纪 角色",
        results=rows,
        top_k=3,
    )
    assert ranked[0].url == "https://baike.example/bridge" and ranked[0].kept is True
    assert ranked[1].url == "https://list.example/fg" and ranked[1].kept is False
    assert ranked[2].url == "https://harbor.example/rev" and ranked[2].kept is False


def test_skill_registry_progressive_load():
    reg = SkillRegistry(PROJECT_ROOT / "skills")
    index_prompt = reg.render_index_prompt()
    assert "deep_search" in index_prompt and "verify_entity" in index_prompt
    assert "只忠实于原题硬约束" not in index_prompt  # 正文未提前塞入索引
    body = reg.load_skill("verify_entity")
    assert body is not None and "只忠实于原题硬约束" in body


def test_citations_and_quasi_exact_match():
    reg = CitationRegistry()
    c1 = reg.add(url="https://example.com/a", title="A", quote="青屿于2015年全资收购流云工作室。", source_agent="explorer:1")
    c2 = reg.add(url="https://example.com/a", title="A", quote="青屿于2015年全资收购流云工作室。", source_agent="verifier:1", verified=True)
    assert c1.id == c2.id == "C1"
    assert reg.all_records()[0].verified is True
    assert reg.has_valid_citations(["C1"]) is True
    assert reg.has_valid_citations(["C99"]) is False

    assert quasi_exact_match("星桥纪。", "星桥纪") is True
    assert quasi_exact_match("3", "3.") is True
    assert quasi_exact_match("2,500", "2500") is True
    assert quasi_exact_match("海风：远航", "星桥纪") is False


async def test_free_search_backoff_retry_and_backend_fallback(monkeypatch):
    import sys
    import types

    # 1) 首源 yahoo 瞬时超时 -> 短退避重试 1 次成功并标记 source=ddgs:yahoo
    calls = []

    class _FakeDDGSRetry:
        def __init__(self, timeout=8):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def text(self, query, max_results=5, backend="yahoo"):
            calls.append(backend)
            if len(calls) == 1:
                raise RuntimeError("TimeoutException: timed out")
            return [{"title": "River", "href": "https://example.com/r", "body": "2015"}]

    monkeypatch.setitem(sys.modules, "ddgs", types.SimpleNamespace(DDGS=_FakeDDGSRetry))
    s = DuckDuckGoSearcher(max_results=3, timeout_s=6.0, backends=("yahoo", "duckduckgo"), retry_backoff_s=0.0)
    rows, err = await s.search_with_error("River Tencent")
    assert err is None and len(rows) == 1 and rows[0].source == "ddgs:yahoo"
    assert calls == ["yahoo", "yahoo"]

    # 2) yahoo 持续报错、duckduckgo 回退成功
    calls2 = []

    class _FakeDDGSFallback:
        def __init__(self, timeout=8):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def text(self, query, max_results=5, backend="yahoo"):
            calls2.append(backend)
            if backend == "yahoo":
                raise RuntimeError("ConnectError: refused")
            return [{"title": "Luma", "href": "https://example.com/b", "body": "shotgun"}]

    monkeypatch.setitem(sys.modules, "ddgs", types.SimpleNamespace(DDGS=_FakeDDGSFallback))
    s2 = DuckDuckGoSearcher(max_results=3, timeout_s=6.0, backends=("yahoo", "duckduckgo"), retry_backoff_s=0.0)
    rows2, err2 = await s2.search_with_error("SkyHarbor Luma")
    assert err2 is None and rows2[0].source == "ddgs:duckduckgo"
    assert calls2 == ["yahoo", "yahoo", "duckduckgo"]

    # 3) 全部免费源失败 -> 返回显式逐源明细
    class _FakeDDGSAllFail:
        def __init__(self, timeout=8):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def text(self, query, max_results=5, backend="yahoo"):
            if backend == "brave":
                raise RuntimeError("No results found.")
            raise RuntimeError("TimeoutException: timed out")

    monkeypatch.setitem(sys.modules, "ddgs", types.SimpleNamespace(DDGS=_FakeDDGSAllFail))
    s3 = DuckDuckGoSearcher(max_results=3, timeout_s=6.0, backends=("yahoo", "duckduckgo", "brave"), retry_backoff_s=0.0)
    rows3, err3 = await s3.search_with_error("bad query")
    assert rows3 == [] and err3 is not None
    assert "yahoo=" in err3 and "yahoo#retry=" in err3 and "duckduckgo=" in err3 and "brave=无结果" in err3


async def test_tavily_and_exa_searchers_and_builder(monkeypatch):
    import httpx

    captured: list[tuple[str, dict, dict]] = []

    class _FakeResp:
        def __init__(self, payload):
            self._payload = payload

        def raise_for_status(self):
            return None

        def json(self):
            return self._payload

    class _FakeAsyncClient:
        def __init__(self, timeout=20.0, follow_redirects=True, verify=None):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, headers=None, json=None):
            captured.append((url, dict(headers or {}), dict(json or {})))
            if "tavily" in url:
                return _FakeResp(
                    {"results": [{"title": "T-Hit", "url": "https://t.example/1", "content": "tv snippet"}]}
                )
            return _FakeResp(
                {"results": [{"title": "E-Hit", "url": "https://e.example/1", "highlights": ["hl1", "hl2"]}]}
            )

    monkeypatch.setattr(httpx, "AsyncClient", _FakeAsyncClient)

    t_rows, t_err = await TavilySearcher("tvly-demo", max_results=3).search_with_error("River Tencent")
    assert t_err is None and t_rows[0].source == "tavily" and t_rows[0].snippet == "tv snippet"
    assert captured[0][0] == "https://api.tavily.com/search"
    assert captured[0][1]["Authorization"] == "Bearer tvly-demo"
    assert captured[0][2]["search_depth"] == "basic"

    e_rows, e_err = await ExaSearcher("exa-demo", max_results=3).search_with_error("Claude Shannon")
    assert e_err is None and e_rows[0].source == "exa" and e_rows[0].snippet == "hl1 hl2"
    assert captured[1][0] == "https://api.exa.ai/search"
    assert captured[1][1]["x-api-key"] == "exa-demo"
    assert captured[1][2]["type"] == "lite"

    monkeypatch.setenv("TAVILY_API_KEY", "tvly-demo")
    monkeypatch.setenv("EXA_API_KEY", "exa-demo")
    monkeypatch.delenv("SERPER_API_KEY", raising=False)
    monkeypatch.delenv("IQS_API_KEY", raising=False)
    monkeypatch.delenv("BOCHA_API_KEY", raising=False)
    ms = build_multi_searcher(RetrievalConfig(search_sources="serper,iqs,tavily,exa,bocha,duckduckgo"))
    assert [s.name for s in ms.searchers] == ["duckduckgo"]
    assert [s.name for s in ms.fallback_searchers] == ["tavily", "exa"]


async def test_primary_vs_fallback_and_normalized_semantic_eval(tmp_path: Path):
    from deepsearch_flow.evaluator import judge_semantic_match, normalized_answer_match

    # P1: 主力源命中 >= 3 条时不调用免费兜底源；不足 3 条时按需调用
    fb_called = 0

    class _CountingFallback:
        name = "duckduckgo"

        async def search_with_error(self, q):
            nonlocal fb_called
            fb_called += 1
            return [SearchResult(title="FB", url="https://fb.example/1", snippet="s", source="ddgs:yahoo")], None

    enough_primary = [
        SearchResult(title=f"P{i}", url=f"https://p.example/{i}", snippet="s", source="tavily") for i in range(3)
    ]
    ms_enough = MultiSourceSearcher([_StubSource("tavily", enough_primary)], fallback_searchers=[_CountingFallback()], fallback_min_results=3)
    b_enough = await ms_enough.search_batch("q1", workspace=RunWorkspace(tmp_path, "p1a"), use_cache=False)
    assert fb_called == 0 and len(b_enough.results) == 3 and "duckduckgo" not in b_enough.source_errors

    few_primary = [SearchResult(title="P0", url="https://p.example/0", snippet="s", source="tavily")]
    ms_few = MultiSourceSearcher([_StubSource("tavily", few_primary)], fallback_searchers=[_CountingFallback()], fallback_min_results=3)
    b_few = await ms_few.search_batch("q2", workspace=RunWorkspace(tmp_path, "p1b"), use_cache=False)
    assert fb_called == 1 and len(b_few.results) == 2

    # P2: 归一化匹配（书名号/括号注释）+ 轻量语义等效判分
    assert normalized_answer_match("《Neues Bauen heute?》（Walter Gropius 著）", "Neues Bauen Heute?") is True
    assert normalized_answer_match("Max Mustermann（马克斯·穆斯特曼）", "Max Mustermann") is True
    assert normalized_answer_match("水稻（Oryza sativa L.）", "水稻") is True
    assert normalized_answer_match("甲方案", "乙方案") is False

    class _FakeJudgeLLM:
        async def ainvoke(self, messages):
            return AIMessage(content='{"match": true}')

    assert await judge_semantic_match(_FakeJudgeLLM(), question="出版社?", pred="Example Press", ground_truth="示例出版社") is True


async def test_cached_ssl_context_and_hybrid_fetcher_skips_anon_jina():
    from deepsearch_flow.tools.fetch_tool import HybridFetcher, build_fetcher, get_cached_ssl_context

    # 1) SSLContext 单例缓存
    ctx1 = get_cached_ssl_context()
    ctx2 = get_cached_ssl_context()
    assert ctx1 is ctx2

    # 2) 无 JINA_API_KEY 时跳过匿名 r.jina.ai 回退（避免白撞 40103）；v0.8.0 默认包含按 URL 接管的 academic_api
    f_no_key = build_fetcher(RetrievalConfig(fetch_mode="hybrid", jina_api_key=""))
    assert isinstance(f_no_key, HybridFetcher) and [f.name for f in f_no_key.fetchers] == ["academic_api", "simple"]
    f_with_key = build_fetcher(RetrievalConfig(fetch_mode="hybrid", jina_api_key="jina-demo"))
    assert isinstance(f_with_key, HybridFetcher) and [f.name for f in f_with_key.fetchers] == [
        "academic_api",
        "simple",
        "jina_direct",
        "jina_browser",
    ]

    # 3) HybridFetcher 保留全部底层报错，不被后者覆盖
    class _FailFetcher:
        def __init__(self, name, msg):
            self.name = name
            self._msg = msg

        async def fetch(self, url, query=None):
            raise RuntimeError(self._msg)

    hf = HybridFetcher([_FailFetcher("simple", "403 Forbidden"), _FailFetcher("jina_direct", "401 Unauthorized")])
    try:
        await hf.fetch("https://example.com")
        assert False, "expected RuntimeError"
    except RuntimeError as exc:
        s = str(exc)
        assert "simple: RuntimeError: 403 Forbidden" in s
        assert "jina_direct: RuntimeError: 401 Unauthorized" in s


def test_citation_registry_dedupes_url_fragment_and_substring_quote():
    reg = CitationRegistry()
    r1 = reg.add(
        url="https://Example.com/paper/#section-1",
        title="Paper",
        quote="This study confirms that protein X interacts directly with regulator Y in vitro under standard conditions.",
        verified=False,
    )
    # 同页去 fragment/尾斜杠 + 空白/标点微差或子串摘录（>=30字）必须复用 C1 并升级 verified
    r2 = reg.add(
        url="https://example.com/paper/",
        title="Paper",
        quote="confirms that protein X interacts directly with regulator Y in vitro under standard conditions",
        verified=True,
    )
    assert r1.id == r2.id == "C1"
    assert len(reg.all_records()) == 1
    assert reg.all_records()[0].verified is True
    # 不同页面即使同引文仍应独立分配 C2
    r3 = reg.add(
        url="https://other.example/paper",
        title="Other",
        quote="confirms that protein X interacts directly with regulator Y in vitro under standard conditions",
        verified=True,
    )
    assert r3.id == "C2" and len(reg.all_records()) == 2


async def test_rerank_hard_classification_caps_and_snippet_window():
    seen_prompt = ""
    long_tail = "TAIL_MARKER_AT_350"
    long_snip = ("A" * 330) + " " + long_tail + " " + ("B" * 200)

    class _CapCheckLLM:
        async def ainvoke(self, messages):
            nonlocal seen_prompt
            seen_prompt = "\n".join(str(m.content) for m in messages)
            # 故意虚高打分：验证代码层按 page_type / coverage 强制封顶
            return AIMessage(
                content=(
                    '[{"index": 1, "page_type": "article", "coverage": "both", "score": 8.5, "reason": "两端均覆盖"},'
                    ' {"index": 2, "page_type": "article", "coverage": "single", "score": 7.5, "reason": "仅沾单端"},'
                    ' {"index": 3, "page_type": "shop", "coverage": "both", "score": 9.0, "reason": "商城引流页"}]'
                )
            )

    rows = [
        SearchResult(title="Core Article", url="https://a.example/1", snippet=long_snip, source="exa"),
        SearchResult(title="Single Side", url="https://b.example/2", snippet="only one side", source="exa"),
        SearchResult(title="Shop Page", url="https://c.example/3", snippet="buy now", source="exa"),
    ]
    ranked = await rerank_search_results(
        _CapCheckLLM(), question="Q", objective="obj", query="q", results=rows, top_k=3
    )
    assert long_tail in seen_prompt  # 已放宽到 500 字（超过旧 220 字截断）
    by_url = {r.url: r for r in ranked}
    assert by_url["https://a.example/1"].score == 8.5 and by_url["https://a.example/1"].kept is True
    assert by_url["https://b.example/2"].score == 4.0 and by_url["https://b.example/2"].kept is False
    assert by_url["https://c.example/3"].score == 3.0 and by_url["https://c.example/3"].kept is False


async def test_dead_urls_skips_known_irrelevant_before_rerank(tmp_path: Path):
    from deepsearch_flow.config import FlowConfig, ModelSpec
    from deepsearch_flow.events import TraceEmitter
    from deepsearch_flow.middlewares import BudgetGuard
    from deepsearch_flow.schemas import Document
    from deepsearch_flow.subagents import execute_search_pipeline

    rerank_calls = 0

    class _CountingFlash:
        async def ainvoke(self, messages):
            nonlocal rerank_calls
            txt = "\n".join(str(m.content) for m in messages)
            if "重排过滤器" in txt:
                rerank_calls += 1
                return AIMessage(content='[{"index": 1, "page_type": "article", "coverage": "both", "score": 8, "reason": "ok"}]')
            return AIMessage(content='{"relevant": false, "bullets": [], "aliases": [], "quotes": []}')

    class _DocFetcher:
        async def fetch(self, url, query=None):
            return Document(url=url, title="Irrelevant Doc", content="no match here", fetcher="simple", quality="ok")

    cfg = FlowConfig(
        lead_model=ModelSpec(model="m", api_key="k", base_url="http://x"),
        flash_model=ModelSpec(model="m", api_key="k", base_url="http://x"),
        runs_dir=tmp_path / "runs",
    )
    ws = RunWorkspace(cfg.runs_dir, "dead_test")
    em = TraceEmitter(ws.trace_path, "dead_test")
    cits = CitationRegistry()
    budget = BudgetGuard(cfg.guardrails)
    searcher = MultiSourceSearcher([_StubSource("exa", [SearchResult(title="T", url="https://x.example/p1", snippet="snip", source="exa")])])
    dead_urls: set[tuple[str, str]] = set()

    # 第一次：全文判定无关 → 写入 dead_urls
    await execute_search_pipeline(
        query="alpha beta", objective="obj", question="Q", agent_label="explorer:1", parent_span_id="s1",
        cfg=cfg, searcher=searcher, fetcher=_DocFetcher(), flash_llm=_CountingFlash(),
        citations=cits, workspace=ws, emitter=em, token_sink=lambda _: None,
        budget=budget, seen_urls=set(), source_errors_acc={}, dead_urls=dead_urls,
    )
    assert rerank_calls == 1 and len(dead_urls) == 1

    # 第二次：换隔间（seen_urls 全新）但同查询词（词序打乱）→ 必须在 rerank 之前被零成本跳过
    out2, _, _ = await execute_search_pipeline(
        query="beta alpha", objective="obj2", question="Q", agent_label="explorer:2", parent_span_id="s2",
        cfg=cfg, searcher=searcher, fetcher=_DocFetcher(), flash_llm=_CountingFlash(),
        citations=cits, workspace=ws, emitter=em, token_sink=lambda _: None,
        budget=budget, seen_urls=set(), source_errors_acc={}, dead_urls=dead_urls,
    )
    assert rerank_calls == 1 and "零成本跳过" in out2

    # 第三次：换全新查询词 → 仍允许重查同一 URL（防误杀）
    await execute_search_pipeline(
        query="gamma delta", objective="obj3", question="Q", agent_label="explorer:3", parent_span_id="s3",
        cfg=cfg, searcher=searcher, fetcher=_DocFetcher(), flash_llm=_CountingFlash(),
        citations=cits, workspace=ws, emitter=em, token_sink=lambda _: None,
        budget=budget, seen_urls=set(), source_errors_acc={}, dead_urls=dead_urls,
    )
    assert rerank_calls == 2


async def test_v0710_fetch_ok_event_provenance_and_full_pdf_selection(tmp_path: Path, monkeypatch):
    import json
    import sys
    import types

    from deepsearch_flow.config import FlowConfig, ModelSpec
    from deepsearch_flow.events import TraceEmitter
    from deepsearch_flow.middlewares import BudgetGuard
    from deepsearch_flow.schemas import Document
    from deepsearch_flow.subagents import execute_search_pipeline
    from deepsearch_flow.tools.citations import citation_quality_tag
    from deepsearch_flow.tools.compress import compress_document
    from deepsearch_flow.tools.fetch_tool import SimpleFetcher

    # 1) CitationRegistry 保存 fetcher/quality，支持从 snippet_only 升级为 ok，并输出 [仅摘要] 标签
    reg = CitationRegistry()
    c_snip = reg.add(
        url="https://doc.example/item",
        title="Item",
        quote="Exact long quote from preview snippet about target.",
        source_agent="explorer:1",
        fetcher="snippet_fallback",
        quality="snippet_only",
    )
    assert c_snip.quality == "snippet_only" and citation_quality_tag(c_snip) == " [仅摘要]"
    c_full = reg.add(
        url="https://doc.example/item",
        title="Item",
        quote="Exact long quote from preview snippet about target.",
        source_agent="verifier:1",
        verified=True,
        fetcher="simple",
        quality="ok",
    )
    assert c_full.id == c_snip.id and c_full.quality == "ok" and c_full.fetcher == "simple"
    assert citation_quality_tag(c_full) == ""

    # 2) compress_document 针对 snippet_only 显式注入保守提取提示
    seen_compress_prompts: list[str] = []

    class _FakeFlash:
        async def ainvoke(self, messages):
            txt = "\n".join(str(m.content) for m in messages)
            seen_compress_prompts.append(txt)
            if "重排过滤器" in txt:
                return AIMessage(content='[{"index": 1, "page_type": "article", "coverage": "both", "score": 8, "reason": "ok"}]')
            return AIMessage(content='{"relevant": true, "bullets": ["fact"], "aliases": [], "quotes": ["quote text here"]}')

    await compress_document(
        _FakeFlash(),
        question="Q",
        objective="obj",
        doc=Document(url="https://a.example", title="A", content="preview text", fetcher="snippet_fallback", quality="snippet_only"),
    )
    assert seen_compress_prompts and "snippet_only" in seen_compress_prompts[0]

    # 3) execute_search_pipeline 成功抓取也会发 status="ok" 的 fetch 事件，并透传 quality/fetcher
    class _OkFetcher:
        async def fetch(self, url, query=None):
            return Document(url=url, title="Full Page", content="full body content", fetcher="simple", quality="ok")

    cfg = FlowConfig(
        lead_model=ModelSpec(model="m", api_key="k", base_url="http://x"),
        flash_model=ModelSpec(model="m", api_key="k", base_url="http://x"),
        runs_dir=tmp_path / "runs",
    )
    ws = RunWorkspace(cfg.runs_dir, "fetch_ok_test")
    em = TraceEmitter(ws.trace_path, "fetch_ok_test")
    cits = CitationRegistry()
    out_json, _, _ = await execute_search_pipeline(
        query="alpha target", objective="obj", question="Q", agent_label="explorer:1", parent_span_id="p1",
        cfg=cfg,
        searcher=MultiSourceSearcher([_StubSource("exa", [SearchResult(title="T", url="https://ok.example/p", snippet="s", source="exa")])]),
        fetcher=_OkFetcher(), flash_llm=_FakeFlash(), citations=cits, workspace=ws, emitter=em,
        token_sink=lambda _: None, budget=BudgetGuard(cfg.guardrails), seen_urls=set(), source_errors_acc={},
    )
    evts = [json.loads(line) for line in ws.trace_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    fetch_evts = [e for e in evts if e["type"] == "fetch"]
    assert len(fetch_evts) == 1 and fetch_evts[0]["status"] == "ok"
    assert fetch_evts[0]["data"]["fetcher"] == "simple" and fetch_evts[0]["data"]["snippet_fallback"] is False
    parsed_out = json.loads(out_json)
    assert parsed_out["evidence"][0]["quality"] == "ok" and parsed_out["evidence"][0]["fetcher"] == "simple"

    # 4) PDF 解析：完整保留 60 页之后的内容，再按 query 选段。
    class _FakePage:
        def __init__(self, text):
            self._text = text

        def extract_text(self):
            return self._text

    class _FakePdfReader:
        def __init__(self, _buf):
            self.metadata = types.SimpleNamespace(title="Demo Report")
            self.pages = [_FakePage(f"Filler paragraph {i} " * 30) for i in range(60)]
            self.pages.append(_FakePage("Target needle_keyword appears on the last page with key evidence."))

    monkeypatch.setitem(sys.modules, "pypdf", types.SimpleNamespace(PdfReader=_FakePdfReader))
    sf = SimpleFetcher(RetrievalConfig(fetch_query_topk=2, fetch_query_chunk_size=300, fetch_query_chunk_overlap=50))
    full = sf._parse_pdf("https://pdf.example/doc.pdf", b"%PDF-fake")
    assert len(full.content) > 12000 and "[第1页]" in full.content and "[第61页]" in full.content
    assert full.content.endswith("key evidence.")
    pdf_doc = sf._parse_pdf("https://pdf.example/doc.pdf", b"%PDF-fake", query="needle_keyword evidence")
    assert pdf_doc.title == "Demo Report" and pdf_doc.fetcher == "simple_pdf"
    assert "needle_keyword" in pdf_doc.content and "[第61页]" in pdf_doc.content
    assert len(pdf_doc.content) <= 2 * 300 + 1


async def test_v0712_full_snippet_preserved_and_chunk_rerank_compress(tmp_path: Path):
    import json

    from deepsearch_flow.config import FlowConfig, ModelSpec
    from deepsearch_flow.events import TraceEmitter
    from deepsearch_flow.middlewares import BudgetGuard
    from deepsearch_flow.schemas import Document
    from deepsearch_flow.subagents import execute_search_pipeline
    from deepsearch_flow.tools.compress import compress_document

    # 1) rerank_search_results 保留完整 snippet；Trace 事件中单独截断到 <=550
    long_snip = ("Intro background text. " * 190) + " TARGET_LATE_TOKEN=4400 " + ("Tail note. " * 90)
    assert len(long_snip) > 5000

    compress_seen: list[str] = []

    class _FakeFlash:
        async def ainvoke(self, messages):
            txt = "\n".join(str(m.content) for m in messages)
            if "重排过滤器" in txt:
                return AIMessage(content='[{"index": 1, "page_type": "paper", "coverage": "both", "score": 8, "reason": "ok"}]')
            if "超长文档分块重排器" in txt:
                # 模拟选中包含 TARGET_LATE_TOKEN 的分块
                for line in txt.splitlines():
                    if "TARGET_LATE_TOKEN" in line and line.startswith("["):
                        idx = int(line[1 : line.index("]")])
                        return AIMessage(content=f"[{idx}, 0]")
                return AIMessage(content="[0]")
            compress_seen.append(txt)
            return AIMessage(content='{"relevant": true, "bullets": ["found"], "aliases": [], "quotes": ["TARGET_LATE_TOKEN=4400"]}')

    class _FailFetcher:
        async def fetch(self, url, query=None):
            raise RuntimeError("HTTP 403 Forbidden")

    cfg = FlowConfig(
        lead_model=ModelSpec(model="m", api_key="k", base_url="http://x"),
        flash_model=ModelSpec(model="m", api_key="k", base_url="http://x"),
        runs_dir=tmp_path / "runs",
    )
    assert cfg.retrieval.compress_max_doc_chars == 8000
    ws = RunWorkspace(cfg.runs_dir, "snip_keep_test")
    em = TraceEmitter(ws.trace_path, "snip_keep_test")
    await execute_search_pipeline(
        query="alpha target", objective="obj", question="Q", agent_label="explorer:1", parent_span_id="p1",
        cfg=cfg,
        searcher=MultiSourceSearcher([_StubSource("exa", [SearchResult(title="Paper", url="https://paper.example/1", snippet=long_snip, source="exa")])]),
        fetcher=_FailFetcher(), flash_llm=_FakeFlash(), citations=CitationRegistry(), workspace=ws, emitter=em,
        token_sink=lambda _: None, budget=BudgetGuard(cfg.guardrails), seen_urls=set(), source_errors_acc={},
    )
    evts = [json.loads(line) for line in ws.trace_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    rr_evt = [e for e in evts if e["type"] == "rerank"][0]
    assert len(rr_evt["data"]["ranked"][0]["snippet"]) <= 550
    assert len(compress_seen) == 1 and "TARGET_LATE_TOKEN=4400" in compress_seen[0]

    # 2) 超 8000 字长文档触发「分块 → Flash 块重排 → 选 Top-K → 按原序压缩」
    call_log: list[str] = []

    class _ChunkFlash:
        async def ainvoke(self, messages):
            txt = "\n".join(str(m.content) for m in messages)
            if "超长文档分块重排器" in txt:
                call_log.append("chunk_rerank")
                for line in txt.splitlines():
                    if "LATE_RESULT_MARKER" in line and line.startswith("["):
                        idx = int(line[1 : line.index("]")])
                        return AIMessage(content=f"[{idx}, 0]")
                return AIMessage(content="[0]")
            call_log.append("compress")
            assert "LATE_RESULT_MARKER" in txt
            assert txt.index("HEAD_INTRO_MARKER") < txt.index("LATE_RESULT_MARKER")
            return AIMessage(content='{"relevant": true, "bullets": ["late"], "aliases": [], "quotes": ["LATE_RESULT_MARKER"]}')

    huge_doc = "HEAD_INTRO_MARKER " + ("Setup filler text. " * 440) + " LATE_RESULT_MARKER key finding " + ("Closing text. " * 120)
    assert len(huge_doc) > 8000
    ev = await compress_document(
        _ChunkFlash(),
        question="Q",
        objective="obj",
        doc=Document(url="https://long.example/p", title="Long", content=huge_doc, fetcher="simple", quality="ok"),
        max_doc_chars=8000,
    )
    assert ev.relevant is True and call_log == ["chunk_rerank", "compress"]

    # 3) 块重排异常时回退「保留首尾」（不盲砍结尾）
    seen_fb: list[str] = []

    class _BrokenRerankFlash:
        async def ainvoke(self, messages):
            txt = "\n".join(str(m.content) for m in messages)
            if "超长文档分块重排器" in txt:
                return AIMessage(content="not json")
            seen_fb.append(txt)
            return AIMessage(content='{"relevant": true, "bullets": ["ok"], "aliases": [], "quotes": ["TAIL_MARKER"]}')

    ht_doc = "HEAD_MARKER " + ("Middle noise. " * 500) + " TAIL_MARKER"
    await compress_document(
        _BrokenRerankFlash(),
        question="Q",
        objective="obj",
        doc=Document(url="https://long.example/fb", title="FB", content=ht_doc, fetcher="simple", quality="ok"),
        max_doc_chars=8000,
    )
    assert seen_fb and "HEAD_MARKER" in seen_fb[0] and "TAIL_MARKER" in seen_fb[0]
