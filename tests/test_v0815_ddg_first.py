"""普通网页优先查 DuckDuckGo，检索回退用例不访问外部服务。"""

import asyncio
from unittest.mock import MagicMock

import httpx
import pytest

from deepsearch_flow.config import RetrievalConfig, load_config
from deepsearch_flow.schemas import SearchResult
from deepsearch_flow.tools.search_tool import DuckDuckGoSearcher, ExaSearcher, SerperSearcher, build_multi_searcher


def results(*ids):
    return [SearchResult(title=str(i), url=f"https://example.org/{i}") for i in ids]


@pytest.mark.parametrize("ddg_ids,serper_ids,expected", [
    ([1, 2, 3], [], ["duckduckgo"]),
    ([1, 1, 2], [1, 3], ["duckduckgo", "serper"]),
    ([1], [1], ["duckduckgo", "serper", "exa"]),
    ([], [], ["duckduckgo", "serper", "exa"]),
])
async def test_fallback_order_and_unique_urls(monkeypatch, ddg_ids, serper_ids, expected):
    monkeypatch.setenv("EXA_API_KEY", "fake")
    monkeypatch.setenv("SERPER_API_KEY", "fake")
    monkeypatch.setenv("FALLBACK_MIN_RESULTS", "3")
    # 故意使用与目标相反的旧顺序，同时覆盖重复源。
    search = build_multi_searcher(RetrievalConfig(search_sources="exa,serper,ddg,exa"))
    calls = []
    responses = {"duckduckgo": ddg_ids, "serper": serper_ids, "exa": [1, 2, 3]}
    for s in search.searchers + search.fallback_searchers:
        async def query(_, name=s.name):
            calls.append(name)
            return results(*responses[name]), None
        monkeypatch.setattr(s, "search_with_error", query)

    batch = await search.search_batch("test")
    assert calls == expected
    assert list(batch.source_counts) == expected
    assert [r.title for r in batch.results] == ["1", "2", "3"]


@pytest.mark.parametrize("exa_ids,expected", [
    ([1, 2, 3], ["exa"]),
    ([1, 1, 2], ["exa", "duckduckgo"]),
    ([], ["exa", "duckduckgo"]),
])
async def test_exa_first_opt_in(monkeypatch, exa_ids, expected):
    monkeypatch.setenv("SEARCH_SOURCES", "duckduckgo,serper,exa")
    monkeypatch.setenv("SEARCH_PRIMARY_SOURCES", "exa")
    monkeypatch.setenv("EXA_API_KEY", "fake")
    monkeypatch.setenv("SERPER_API_KEY", "fake")
    monkeypatch.setenv("FALLBACK_MIN_RESULTS", "3")
    search = build_multi_searcher(load_config(require_api_key=False).retrieval)
    calls = []
    for source in search.searchers + search.fallback_searchers:
        async def query(_, name=source.name):
            calls.append(name)
            if name == "exa":
                return results(*exa_ids), None if exa_ids else "exa_quota_paused"
            return results(1, 2, 3), None
        monkeypatch.setattr(source, "search_with_error", query)

    batch = await search.search_batch("test")
    assert calls == expected
    assert [r.title for r in batch.results] == ["1", "2", "3"]


@pytest.mark.parametrize("serper_ids,expected", [
    ([1, 3], ["exa", "serper"]),
    ([1, 2], ["exa", "serper", "duckduckgo"]),
])
async def test_parallel_sources_then_ddg(monkeypatch, serper_ids, expected):
    monkeypatch.setenv("EXA_API_KEY", "fake")
    monkeypatch.setenv("SERPER_API_KEY", "fake")
    monkeypatch.setenv("FALLBACK_MIN_RESULTS", "3")
    cfg = RetrievalConfig(search_sources="duckduckgo,serper,exa",
                          search_primary_sources="exa,serper,exa")
    search = build_multi_searcher(cfg)
    assert [s.name for s in search.searchers] == ["exa", "serper"]
    assert [s.name for s in search.fallback_searchers] == ["duckduckgo"]
    started = set()
    responses = {"exa": [1, 2], "serper": serper_ids, "duckduckgo": [3]}
    for source in search.searchers + search.fallback_searchers:
        async def query(_, name=source.name):
            started.add(name)
            await asyncio.sleep(0)
            assert {"exa", "serper"} <= started
            return results(*responses[name]), None
        monkeypatch.setattr(source, "search_with_error", query)
    batch = await search.search_batch("test")
    assert not batch.source_errors
    assert list(batch.source_counts) == expected
    assert [r.title for r in batch.results] == ["1", "2", "3"]


async def test_serper_can_cover_exa_quota_failure(monkeypatch):
    monkeypatch.setenv("EXA_API_KEY", "fake")
    monkeypatch.setenv("SERPER_API_KEY", "fake")
    monkeypatch.setenv("FALLBACK_MIN_RESULTS", "3")
    search = build_multi_searcher(RetrievalConfig(
        search_sources="duckduckgo,serper,exa", search_primary_sources="exa,serper"))

    async def unavailable(_):
        return [], "exa_quota_paused"

    async def available(_):
        return results(1, 2, 3), None

    monkeypatch.setattr(search.searchers[0], "search_with_error", unavailable)
    monkeypatch.setattr(search.searchers[1], "search_with_error", available)
    monkeypatch.setattr(search.fallback_searchers[0], "search_with_error", unavailable)
    batch = await search.search_batch("test")
    assert batch.source_counts == {"exa": 0, "serper": 3}
    assert batch.source_errors == {"exa": "exa_quota_paused"}
    assert batch.empty_reason == "ok"


def test_primary_sources_skip_missing_keys(monkeypatch):
    cfg = RetrievalConfig(search_sources="duckduckgo,serper,exa",
                          search_primary_sources="exa,serper")
    monkeypatch.delenv("EXA_API_KEY", raising=False)
    monkeypatch.setenv("SERPER_API_KEY", "fake")
    assert [s.name for s in build_multi_searcher(cfg).searchers] == ["serper"]
    monkeypatch.delenv("SERPER_API_KEY")
    assert [s.name for s in build_multi_searcher(cfg).searchers] == ["duckduckgo"]


async def test_duckduckgo_is_the_first_real_ddgs_backend(monkeypatch):
    monkeypatch.delenv("DDGS_BACKENDS", raising=False)
    monkeypatch.delenv("EXA_API_KEY", raising=False)
    search = build_multi_searcher(RetrievalConfig(search_sources="exa,duckduckgo"))
    assert not search.fallback_searchers
    called = []

    def fake_backend(self, cls, query, backend):
        called.append(backend)
        return [] if backend == "duckduckgo" else results(1, 2, 3)

    monkeypatch.setattr(DuckDuckGoSearcher, "_run_backend", fake_backend)
    batch = await search.search_batch("test")
    assert called == ["duckduckgo", "yahoo"]
    assert len(batch.results) == 3


def test_relative_links_cannot_fill_the_fallback_threshold():
    ddgs = MagicMock()
    ddgs.return_value.__enter__.return_value.text.return_value = [
        {"title": "path", "href": "/go/v1/example"},
        {"title": "not a webpage", "href": "mailto:hello@example.org"},
        {"title": "broken", "href": "https://[invalid"},
        {"title": "valid", "href": "https://example.org/report"},
    ]
    rows = DuckDuckGoSearcher()._run_backend(ddgs, "test", "duckduckgo")
    assert [r.url for r in rows] == ["https://example.org/report"]


async def test_serper_uses_organic_results_only(monkeypatch):
    async def fake_post(self, url, **kwargs):
        assert url == "https://google.serper.dev/search"
        return httpx.Response(200, request=httpx.Request("POST", url), json={
            "answerBox": {"answer": "not a search result"},
            "organic": [{"title": "page", "link": "https://example.org/", "snippet": "text"}],
        })

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    rows = await SerperSearcher("fake").search("test")
    assert rows == [SearchResult(title="page", url="https://example.org/", snippet="text", source="serper")]


async def test_exa_402_pauses_only_this_key_across_runs(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(ExaSearcher, "state_dir", tmp_path)

    async def fake_post(self, url, **kwargs):
        key = kwargs["headers"]["x-api-key"]
        calls.append(key)
        status = 402 if len(calls) == 1 else 200
        return httpx.Response(status, request=httpx.Request("POST", url), json={"results": []})

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    _, err = await ExaSearcher("a").search_with_error("first")
    assert "exa_quota_exhausted" in err
    _, err = await ExaSearcher("a").search_with_error("next")
    assert "exa_quota_paused" in err
    assert await ExaSearcher("b").search_with_error("other") == ([], None)
    assert calls == ["a", "b"]
    import os
    os.utime(next(tmp_path.iterdir()), (0, 0))
    assert await ExaSearcher("a").search_with_error("after cooldown") == ([], None)
    assert calls == ["a", "b", "a"]
