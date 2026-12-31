"""全文选段与下游 8,000 字符边界，全部使用本地数据。"""

import httpx
import pytest
from langchain_core.messages import AIMessage

from deepsearch_flow.config import RetrievalConfig, load_config
from deepsearch_flow.schemas import Document
from deepsearch_flow.tools.compress import CHUNK_RERANK_SYSTEM, COMPRESS_SYSTEM, compress_document
from deepsearch_flow.tools.fetch_tool import JinaReaderFetcher, _extract_query_passages, select_passages


def test_settings_without_env_and_with_obsolete_limit(monkeypatch):
    monkeypatch.delenv("FETCH_QUERY_TOPK", raising=False)
    monkeypatch.delenv("COMPRESS_MAX_DOC_CHARS", raising=False)
    monkeypatch.setenv("FETCH_MAX_CHARS", "12000")
    cfg = load_config(require_api_key=False).retrieval
    assert cfg.fetch_query_topk == 8
    assert cfg.compress_max_doc_chars == 8000
    text = "." * 13000 + "evidence"
    doc = Document(url="https://example.org", content=text, fetcher="simple")
    assert select_passages(doc, "evidence", cfg).content.endswith("evidence")
    assert doc.content == text


def test_full_page_scoring_respects_distinct_terms_and_breaks_ties_by_position():
    # 前九段反复命中一个词，末段命中两个不同词。末段应排第一，同分保留靠前的七段。
    blocks = [f"alpha alpha {i}".ljust(800, ".") for i in range(9)]
    blocks.append("alpha beta".ljust(800, "."))
    text = "".join(blocks)
    selected = _extract_query_passages(text, "ALPHA alpha beta", overlap=0)
    assert selected.split("\n\n") == [blocks[-1], *blocks[:7]]
    assert len(selected) == 6414
    assert _extract_query_passages(text, "beta", overlap=0) == blocks[-1]


def test_short_page_no_match_and_bypass_routes_stay_intact():
    eight_chunks = "needle".ljust(5560, ".")
    assert _extract_query_passages(eight_chunks, "needle") == eight_chunks
    assert _extract_query_passages(eight_chunks + ".", "needle") == eight_chunks[:800]
    text = eight_chunks * 4
    for query in (None, "", "a , b", "absent"):
        assert _extract_query_passages(text, query) == text
    for source, quality in (("europepmc_oa", "ok"), ("jina_direct+snippet_fallback", "snippet_only")):
        doc = Document(url="https://example.org", content=text, fetcher=source, quality=quality)
        assert select_passages(doc, "needle", RetrievalConfig()) is doc


@pytest.mark.parametrize("engine", ["direct", "browser"])
async def test_jina_keeps_tail_for_later_queries(monkeypatch, engine):
    monkeypatch.delenv("JINA_TOKEN_BUDGET", raising=False)
    text = "." * 14000 + "needle"

    def serve(request):
        assert "X-Token-Budget" not in request.headers
        return httpx.Response(200, text=text)

    reader = JinaReaderFetcher(RetrievalConfig(), engine=engine)
    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
        reader._client = client
        full = await reader.fetch("https://example.org")
        assert full.content == text
        selected = await reader.fetch("https://example.org", query="needle")
        assert selected.content.endswith("needle") and len(selected.content) <= 800


@pytest.mark.parametrize("length", [6001, 6407, 8000, 8001])
async def test_extra_flash_rerank_only_above_8000(length):
    calls = []

    class Flash:
        async def ainvoke(self, messages):
            system, prompt = [m.content for m in messages]
            calls.append((system, prompt))
            if system == CHUNK_RERANK_SYSTEM:
                return AIMessage(content="[0,1,2,3,4,5,6,7,8]")
            return AIMessage(content='{"relevant": true, "bullets": ["ok"]}')

    doc = Document(url="https://example.org", content="z" * length, fetcher="simple")
    result = await compress_document(Flash(), question="Q", objective="obj", doc=doc)
    assert result.relevant
    assert [system for system, _ in calls] == (
        [CHUNK_RERANK_SYSTEM, COMPRESS_SYSTEM] if length > 8000 else [COMPRESS_SYSTEM]
    )
    content = calls[-1][1].split("正文：\n", 1)[1]
    assert len(content) == min(length, 8000)
    if length <= 8000:
        assert content == doc.content
    else:
        assert "最多挑选：8 个" in calls[0][1]
