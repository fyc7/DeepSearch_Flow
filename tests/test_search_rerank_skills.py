from __future__ import annotations

from pathlib import Path

from langchain_core.messages import AIMessage

from deepsearch_flow.config import PROJECT_ROOT
from deepsearch_flow.evaluator import quasi_exact_match
from deepsearch_flow.schemas import SearchResult
from deepsearch_flow.skills import SkillRegistry
from deepsearch_flow.tools.citations import CitationRegistry
from deepsearch_flow.tools.rerank import rerank_search_results
from deepsearch_flow.tools.search_tool import MultiSourceSearcher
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
                content='[{"index": 1, "score": 2, "reason": "激战2职业，同名噪音"}, {"index": 2, "score": 9.5, "reason": "腾讯代理格斗手游星桥纪"}]'
            )

    rows = [
        SearchResult(title="星桥纪 - 激战2 Wiki", url="https://gw2.example/rev", snippet="职业技能", source="wiki"),
        SearchResult(title="星桥纪 - 腾讯格斗手游", url="https://baike.example/hwz", snippet="角色重炮 43岁教官", source="iqs"),
    ]
    ranked = await rerank_search_results(
        _FakeRerankLLM(),
        question="腾讯代理的格斗手游",
        objective="查格斗手游角色",
        query="星桥纪 角色",
        results=rows,
        top_k=2,
    )
    assert ranked[0].url == "https://baike.example/hwz" and ranked[0].kept is True
    assert ranked[1].url == "https://gw2.example/rev" and ranked[1].kept is False


def test_skill_registry_progressive_load():
    reg = SkillRegistry(PROJECT_ROOT / "skills")
    index_prompt = reg.render_index_prompt()
    assert "deep_search" in index_prompt and "verify_entity" in index_prompt
    assert "只忠实于原题硬约束" not in index_prompt  # 正文未提前塞入索引
    body = reg.load_skill("verify_entity")
    assert body is not None and "只忠实于原题硬约束" in body


def test_citations_and_quasi_exact_match():
    reg = CitationRegistry()
    c1 = reg.add(url="https://example.com/a", title="A", quote="腾讯于2015年全资收购拳头游戏。", source_agent="explorer:1")
    c2 = reg.add(url="https://example.com/a", title="A", quote="腾讯于2015年全资收购拳头游戏。", source_agent="verifier:1", verified=True)
    assert c1.id == c2.id == "C1"
    assert reg.all_records()[0].verified is True
    assert reg.has_valid_citations(["C1"]) is True
    assert reg.has_valid_citations(["C99"]) is False

    assert quasi_exact_match("星桥纪。", "星桥纪") is True
    assert quasi_exact_match("3", "3.") is True
    assert quasi_exact_match("2,500", "2500") is True
    assert quasi_exact_match("街霸：对决", "星桥纪") is False
