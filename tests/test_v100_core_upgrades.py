"""Targeted unit tests for v1.0.0 core retrieval, evidence, and leak-fix upgrades."""
from __future__ import annotations

import sys
import types
from pathlib import Path

from deepsearch_flow.config import RetrievalConfig
from deepsearch_flow.graph import validate_evidence_chain
from deepsearch_flow.tools.citations import CitationRegistry
from deepsearch_flow.tools.fetch_tool import SimpleFetcher, _clean_text
from deepsearch_flow.tools.search_tool import BrightDataSerpSearcher, LinkupSearcher, build_multi_searcher


def test_clean_text_preserves_leading_indentation():
    raw = "first line   with   gaps  \n\n\n\n    indented   poem\n  two   spaces\t\tline"
    cleaned = _clean_text(raw)
    assert cleaned == "first line with gaps\n\n    indented poem\n  two spaces line"


def test_parse_pdf_quoted_phrase_page_count_skips_blank_page_numbers(monkeypatch):
    class _Page:
        def __init__(self, text: str):
            self._text = text

        def extract_text(self) -> str:
            return self._text

    class _FakeReader:
        def __init__(self, _buf):
            self.metadata = types.SimpleNamespace(title="IPCC Test")
            # Page 2 is blank (scanned image / empty text), page 3 holds the phrase
            self.pages = [
                _Page("Intro paragraph without match."),
                _Page(""),
                _Page("Here nuclear energy appears clearly."),
                _Page("Another line about NUCLEAR ENERGY here."),
            ]

    monkeypatch.setitem(sys.modules, "pypdf", types.SimpleNamespace(PdfReader=_FakeReader))
    sf = SimpleFetcher(RetrievalConfig(fetch_query_topk=2, fetch_query_chunk_size=300, fetch_query_chunk_overlap=50))
    doc = sf._parse_pdf("https://example.org/test.pdf", b"%PDF", query='"nuclear energy" count pages')
    assert doc.content.startswith('[PDF全文页级统计] 可提取文本页: 3/4 | 精确匹配 "nuclear energy": 共 2 页（页码: 3, 4）')


def test_validate_evidence_chain_supports_constraint_id_and_separates_unverified():
    reg = CitationRegistry()
    reg.add(url="https://example.com/1", title="T", quote="alpha quote", source_agent="verifier:1", verified=True)
    ok, issues, norm = validate_evidence_chain(
        constraint_checklist=[
            {"constraint": "H1", "constraint_id": "C_H1", "status": "verified", "evidence": "ok", "citation_id": "C1"},
            {"constraint": "H2", "status": "unverified", "evidence": "exhaustive gap noted", "citation_id": ""},
        ],
        citation_ids=["C1"],
        citations=reg,
        required_constraints=["第一条很长的原始约束", "第二条排他性穷尽约束"],
    )
    assert ok is False
    # Only the unverified note remains; zero hard errors (no missing constraint / fake citation)
    hard_issues = [x for x in issues if "尚未证实（unverified）" not in x]
    assert hard_issues == []
    assert [x["status"] for x in norm] == ["verified", "unverified"]


def test_graph_leak_a_and_b_guards():
    from pathlib import Path
    src = Path(__file__).resolve().parents[1].joinpath("deepsearch_flow", "graph.py").read_text(encoding="utf-8")
    # 漏口 A: 唤起分支不再硬设 retry_priority = True
    awoken_block = src.split("# 自动唤起机制：", 1)[1].split("brief_dict[\"hypotheses\"] = hypotheses", 1)[0]
    assert 'h["status"] = "pending"' in awoken_block
    assert 'h["retry_priority"] = True' not in awoken_block
    # 漏口 B: ready_to_finish 且未 intervene 时，observed_guidance 作为轻提醒接线进 mentor_block
    assert 'last_review.get("on_track") == "ready_to_finish" and last_review.get("observed_guidance")' in src


async def test_brightdata_serp_filters_goto_and_retries_captcha(monkeypatch):
    import httpx
    from deepsearch_flow.tools import search_tool

    calls = []

    class _FakeClient:
        def __init__(self, *args, **kwargs):
            assert kwargs.get("trust_env") is False

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, headers=None, json=None):
            calls.append((url, json))
            assert "x-unblock-resolve-links" not in (headers or {})
            assert "x-unblock-resolve-links" not in (json.get("headers") or {})
            if len(calls) == 1:
                return httpx.Response(
                    200,
                    json={"status_code": 502, "headers": {"x-brd-error-code": "captcha"}, "body": ""},
                    request=httpx.Request("POST", url),
                )
            return httpx.Response(
                200,
                json={
                    "status_code": 200,
                    "body": {
                        "organic": [
                            {"title": "Wiki", "link": "https://en.wikipedia.org/wiki/Unlambda", "description": "Lang"},
                            {"title": "Goto", "link": "/goto?url=CAES123", "description": "Hidden"},
                            {"title": "Esolang", "link": "https://esolangs.org/wiki/Unlambda", "description": "Spec"},
                        ]
                    },
                },
                request=httpx.Request("POST", url),
            )

    monkeypatch.setattr(search_tool.httpx, "AsyncClient", _FakeClient)
    monkeypatch.setattr(search_tool.asyncio, "sleep", lambda _s: _noop_coro())
    s = BrightDataSerpSearcher(api_key="test-key", zone="deepsearch_serp", max_results=5)
    rows, err = await s.search_with_error("Unlambda programming language")
    assert err is None and len(calls) == 2
    assert [r.url for r in rows] == ["https://en.wikipedia.org/wiki/Unlambda", "https://esolangs.org/wiki/Unlambda"]


async def _noop_coro():
    return None


def test_build_multi_searcher_brightdata_primary_ddg_fallback(monkeypatch):
    monkeypatch.setenv("BRIGHT_DATA_API_KEY", "bd-test-key")
    monkeypatch.setenv("BRIGHT_DATA_SERP_ZONE", "deepsearch_serp")
    ms = build_multi_searcher(
        RetrievalConfig(search_sources="brightdata,duckduckgo", search_primary_sources="brightdata")
    )
    assert [s.name for s in ms.searchers] == ["brightdata"]
    assert [s.name for s in ms.fallback_searchers] == ["duckduckgo"]


async def test_linkup_searcher_locks_pure_retrieval_caps_snippet_and_filters_leaks(monkeypatch):
    import httpx
    from deepsearch_flow.tools import search_tool

    seen_payloads = []

    class _FakeClient:
        def __init__(self, *args, **kwargs):
            assert kwargs.get("trust_env") is False

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, headers=None, json=None):
            seen_payloads.append(json)
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "name": "Leak HF",
                            "url": "https://huggingface.co/datasets/Intelligent-Internet/GAIA-Subset-Benchmark",
                            "content": "leak",
                        },
                        {
                            "name": "Leak GH",
                            "url": "https://github.com/MinorJerry/WebVoyager/blob/main/data/GAIA_web.jsonl",
                            "content": "leak2",
                        },
                        {
                            "name": "Valid Page",
                            "url": "https://esolangs.org/wiki/Unlambda",
                            "content": "A" * 1500,
                        },
                    ]
                },
                request=httpx.Request("POST", url),
            )

    monkeypatch.setattr(search_tool.httpx, "AsyncClient", _FakeClient)
    s = LinkupSearcher(api_key="lk-test-key", max_results=5, depth="deep", snippet_max_chars=800)
    assert s.depth == "fast"
    rows, err = await s.search_with_error("Unlambda")
    assert err is None
    assert seen_payloads[0]["outputType"] == "searchResults"
    assert seen_payloads[0]["depth"] == "fast"
    assert [r.url for r in rows] == ["https://esolangs.org/wiki/Unlambda"]
    assert len(rows[0].snippet) == 800


def test_build_multi_searcher_linkup_primary_ddg_fallback(monkeypatch):
    monkeypatch.setenv("LINKUP_API_KEY", "lk-test-key")
    monkeypatch.setenv("LINKUP_DEPTH", "fast")
    monkeypatch.setenv("LINKUP_SNIPPET_MAX_CHARS", "800")
    ms = build_multi_searcher(
        RetrievalConfig(search_sources="linkup,duckduckgo", search_primary_sources="linkup")
    )
    assert [s.name for s in ms.searchers] == ["linkup"]
    assert [s.name for s in ms.fallback_searchers] == ["duckduckgo"]


def test_load_questions_falls_back_when_validation_absent(tmp_path: Path):
    from deepsearch_flow.config import FlowConfig, ModelSpec
    from deepsearch_flow.runner import load_questions

    spec = ModelSpec("deepseek-flash", "k", "https://api.deepseek.com/v1")
    (tmp_path / "blind_10_20261227.jsonl").write_text(
        '{"question_id":"B1","question":"示例问题","answer":"示例答案"}\n',
        encoding="utf-8",
    )
    cfg = FlowConfig(spec, spec, data_dir=tmp_path)
    rows = load_questions(cfg)
    assert len(rows) == 1 and rows[0]["question_id"] == "Q1" and rows[0]["question"] == "示例问题"


def test_runner_load_release_notes_reads_archive_path():
    from deepsearch_flow.runner import _load_release_notes

    notes = _load_release_notes(force_refresh=True)
    assert notes, "release notes should load from docs/archive/改进日志.md and CHANGELOG.md"
    assert any(v.get("source") == "改进日志.md" for v in notes.values())
