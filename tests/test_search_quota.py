import asyncio
import os
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import httpx
import pytest

from deepsearch_flow.tools import search_quota
from deepsearch_flow.tools.search_tool import (
    DuckDuckGoSearcher, ExaSearcher, MultiSourceSearcher, SerperSearcher, TavilySearcher,
)


@pytest.fixture(autouse=True)
def isolate(monkeypatch, tmp_path):
    monkeypatch.setattr(search_quota.MeteredSearcher, "state_dir", tmp_path)


def plan():
    return MultiSourceSearcher(
        [SerperSearcher("s"), TavilySearcher("t"), ExaSearcher("e")],
        fallback_searchers=[DuckDuckGoSearcher()],
    )


def order(search):
    return [[s.name for s in group] for group in search.plan_sources()]


@pytest.mark.parametrize("index,status,message,down", [
    (0, 400, "Not enough credits", True),
    (0, 403, "Forbidden", False),
    (1, 432, "Limit", True),
    (1, 429, "Rate limit", False),
    (2, 402, "NO_MORE_CREDITS", True),
    (2, 402, "X402_PAYMENT_REQUIRED", False),
    (2, 503, "Unavailable", False),
])
async def test_failure_moves_only_affected_key(monkeypatch, index, status, message, down):
    search = plan()
    source = search.searchers[index]
    async def post(self, url, **kwargs):
        return httpx.Response(status, request=httpx.Request("POST", url), json={"message": message})
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    assert (await source.search_with_error("test"))[1]
    first, last = order(plan())
    assert (source.name not in first) == down
    assert last == (["duckduckgo", source.name] if down else ["duckduckgo"])
    assert not type(source)("different").deprioritized()


async def test_all_depleted_ddg_first_and_success_restores(monkeypatch):
    search = plan()
    for s in search.searchers:
        s.mark_exhausted()
    assert order(search) == [[], ["duckduckgo", "serper", "tavily", "exa"]]
    ddg = AsyncMock(return_value=([], None))
    monkeypatch.setattr(search.fallback_searchers[0], "search_with_error", ddg)
    for s in search.searchers:
        monkeypatch.setattr(s, "_search", AsyncMock(return_value=([], None)))
    await search.search_batch("q")
    ddg.assert_awaited_once()
    for s in search.searchers:
        s._search.assert_not_awaited()
    os.utime(search.searchers[0]._marker, (0, 0))
    await search.search_batch("q2")
    assert order(plan()) == [["serper"], ["duckduckgo", "tavily", "exa"]]


async def test_month_rollover_allows_single_probe(monkeypatch):
    search = plan()
    jan = datetime(2027, 1, 1, tzinfo=timezone.utc)
    dec = (jan - timedelta(minutes=5)).timestamp()
    for s in search.searchers:
        s.mark_exhausted()
        os.utime(s._marker, (dec, dec))
    monkeypatch.setattr(search_quota, "_now", lambda: jan)
    assert order(search) == [["tavily", "exa"], ["duckduckgo", "serper"]]
    async def fake(self, query):
        await asyncio.sleep(0)
        return [], None
    monkeypatch.setattr(ExaSearcher, "_search", fake)
    a, b = await asyncio.gather(*(ExaSearcher("e").search_with_error("q") for _ in range(2)))
    assert a == ([], None) and "quota_paused" in b[1]
    assert not ExaSearcher("e")._marker.exists()


async def test_live_capture_degrades_without_cancelling(monkeypatch, tmp_path):
    from deepsearch_flow.observations import Capture, unpack
    from deepsearch_flow.schemas import SearchResult

    serper, tavily, ddg = SerperSearcher("s"), TavilySearcher("t"), DuckDuckGoSearcher()
    search = MultiSourceSearcher([serper, tavily], fallback_searchers=[ddg])
    def fail(code):
        r = httpx.Response(code, request=httpx.Request("POST", "https://example.org"),
                           json={"message": "Not enough credits"})
        return httpx.HTTPStatusError("quota", request=r.request, response=r)
    ok = ([SearchResult(title="live", url="https://example.org/")], None)
    monkeypatch.setattr(serper, "_search", AsyncMock(side_effect=fail(400)))
    monkeypatch.setattr(tavily, "_search", AsyncMock(side_effect=[ok, fail(432)]))
    monkeypatch.setattr(ddg, "search_with_error", AsyncMock(return_value=ok))
    folder = tmp_path / "run" / "G1" / "attempt"
    with Capture(folder, "test").active():
        assert (await search.search_batch("a")).source_counts["tavily"] == 1
        assert (await search.search_batch("b")).source_counts["duckduckgo"] == 1
        assert (await search.search_batch("c")).source_counts["duckduckgo"] == 1
        assert serper._search.await_count == 1 and tavily._search.await_count == 2
        assert [s.name for group in search.plan_sources() for s in group] == [
            "duckduckgo", "serper", "tavily"]
        os.utime(serper._marker, (0, 0))
        monkeypatch.setattr(serper, "_search", AsyncMock(return_value=ok))
        await search.search_batch("d")
        assert search.plan_sources()[0][0] is serper
    quota_events = [unpack(p) for p in sorted((folder / "events").glob("*_quota.gz"))]
    assert [(q["source"], q["state"]) for q in quota_events] == [
        ("serper", "depleted"), ("tavily", "depleted"), ("serper", "restored")]
