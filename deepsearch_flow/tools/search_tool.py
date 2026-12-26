# -*- coding: utf-8 -*-
"""升级版多源搜索工具（v0.2.0）：
- 修复并发查询共享 self.last_error 导致报错串味的竞态 Bug：每次调用独立返回 (results, error)
- 默认移除全程 403 的 wikipedia（仍可手动在 SEARCH_SOURCES 中显式启用）
- 返回完整 SearchBatch（source_counts / source_errors / empty_reason）并支持工作区快照缓存
"""
from __future__ import annotations

import asyncio
import os
import time
from typing import List, Optional, Protocol
from urllib.parse import urlparse

import httpx

from ..config import RetrievalConfig
from ..schemas import SearchBatch, SearchResult
from ..workspace import RunWorkspace


class AsyncSearcher(Protocol):
    name: str

    async def search(self, query: str) -> List[SearchResult]:
        ...


class SerperSearcher:
    def __init__(self, api_key: str, max_results: int = 5, timeout_s: float = 20.0, safe: str = "active"):
        self.name = "serper"
        self.api_key = api_key
        self.max_results = max_results
        self.timeout_s = timeout_s
        self.safe = (safe or "active").strip().lower()

    async def search_with_error(self, query: str) -> tuple[List[SearchResult], Optional[str]]:
        try:
            async with httpx.AsyncClient(timeout=self.timeout_s, follow_redirects=True) as client:
                resp = await client.post(
                    "https://google.serper.dev/search",
                    headers={"X-API-KEY": self.api_key, "Content-Type": "application/json"},
                    json={"q": query, "num": self.max_results, "safe": self.safe},
                )
                resp.raise_for_status()
                data = resp.json()
        except Exception as e:
            return [], f"{type(e).__name__}: {e}" if str(e) else type(e).__name__
        out: list[SearchResult] = []
        for item in data.get("organic") or []:
            title = (item.get("title") or "").strip()
            link = (item.get("link") or "").strip()
            if title and link:
                out.append(SearchResult(title=title, url=link, snippet=item.get("snippet"), source=self.name))
        return out[: self.max_results], None

    async def search(self, query: str) -> List[SearchResult]:
        rows, _ = await self.search_with_error(query)
        return rows


class AliyunIQSSearcher:
    def __init__(
        self,
        api_key: str,
        base_url: str = "https://cloud-iqs.aliyuncs.com",
        engine_type: str = "Generic",
        auth_mode: str = "bearer",
        max_results: int = 5,
        timeout_s: float = 20.0,
    ):
        self.name = "aliyun_iqs"
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.engine_type = engine_type
        self.auth_mode = auth_mode.lower().strip() or "bearer"
        self.max_results = max_results
        self.timeout_s = timeout_s

    async def search_with_error(self, query: str) -> tuple[List[SearchResult], Optional[str]]:
        headers = {"Content-Type": "application/json"}
        if self.auth_mode in ("x-api-key", "x_api_key", "xapikey"):
            headers["X-API-Key"] = self.api_key
        else:
            headers["Authorization"] = f"Bearer {self.api_key}"
        payload = {
            "query": query,
            "engineType": self.engine_type,
            "contents": {"mainText": False, "markdownText": False, "summary": False, "rerankScore": True},
        }
        try:
            async with httpx.AsyncClient(timeout=self.timeout_s, follow_redirects=True) as client:
                resp = await client.post(f"{self.base_url}/search/unified", headers=headers, json=payload)
                resp.raise_for_status()
                data = resp.json()
        except Exception as e:
            return [], f"{type(e).__name__}: {e}" if str(e) else type(e).__name__
        items = data.get("pageItems") or (data.get("result") or {}).get("pageItems") or []
        out: list[SearchResult] = []
        for item in items:
            title = (item.get("title") or "").strip()
            link = (item.get("link") or "").strip()
            snippet = item.get("snippet") or item.get("summary") or item.get("mainText")
            if title and link:
                out.append(SearchResult(title=title, url=link, snippet=snippet, source=self.name))
        return out[: self.max_results], None

    async def search(self, query: str) -> List[SearchResult]:
        rows, _ = await self.search_with_error(query)
        return rows


class BochaSearcher:
    def __init__(self, api_key: str, max_results: int = 5, timeout_s: float = 20.0):
        self.name = "bocha"
        self.api_key = api_key
        self.max_results = max_results
        self.timeout_s = timeout_s

    async def search_with_error(self, query: str) -> tuple[List[SearchResult], Optional[str]]:
        try:
            async with httpx.AsyncClient(timeout=self.timeout_s, follow_redirects=True) as client:
                resp = await client.post(
                    "https://api.bochaai.com/v1/web-search",
                    headers={"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"},
                    json={"query": query, "summary": True, "count": self.max_results, "page": 1},
                )
                resp.raise_for_status()
                data = resp.json()
        except Exception as e:
            return [], f"{type(e).__name__}: {e}" if str(e) else type(e).__name__
        if data.get("code") != 200:
            return [], f"bocha_code={data.get('code')}: {data.get('msg', '')}"
        items = ((data.get("data") or {}).get("webPages") or {}).get("value") or []
        out: list[SearchResult] = []
        for item in items:
            title = (item.get("name") or "").strip()
            link = (item.get("url") or "").strip()
            if title and link:
                out.append(SearchResult(title=title, url=link, snippet=item.get("snippet"), source=self.name))
        return out[: self.max_results], None

    async def search(self, query: str) -> List[SearchResult]:
        rows, _ = await self.search_with_error(query)
        return rows


class DuckDuckGoSearcher:
    def __init__(self, max_results: int = 5):
        self.name = "duckduckgo"
        self.max_results = max_results

    def _search_sync(self, query: str) -> tuple[List[SearchResult], Optional[str]]:
        try:
            from ddgs import DDGS
        except Exception as e:
            return [], f"{type(e).__name__}: {e}" if str(e) else type(e).__name__
        out: list[SearchResult] = []
        try:
            with DDGS() as ddgs:
                for r in ddgs.text(query, max_results=self.max_results):
                    url = (r.get("href") or "").strip()
                    title = (r.get("title") or "").strip()
                    if url and title:
                        out.append(SearchResult(title=title, url=url, snippet=r.get("body"), source=self.name))
        except Exception as e:
            return [], f"{type(e).__name__}: {e}" if str(e) else type(e).__name__
        return out, None

    async def search_with_error(self, query: str) -> tuple[List[SearchResult], Optional[str]]:
        return await asyncio.to_thread(self._search_sync, query)

    async def search(self, query: str) -> List[SearchResult]:
        rows, _ = await self.search_with_error(query)
        return rows


class WikipediaSearcher:
    def __init__(self, max_results: int = 4, timeout_s: float = 12.0):
        self.name = "wikipedia"
        self.max_results = max_results
        self.timeout_s = timeout_s

    async def search_with_error(self, query: str) -> tuple[List[SearchResult], Optional[str]]:
        try:
            async with httpx.AsyncClient(
                timeout=self.timeout_s,
                follow_redirects=True,
                headers={"User-Agent": "DeepSearchFlow/0.2 (https://localhost; research-eval)"},
            ) as client:
                resp = await client.get(
                    "https://en.wikipedia.org/w/api.php",
                    params={
                        "action": "query",
                        "format": "json",
                        "list": "search",
                        "srsearch": query,
                        "srlimit": self.max_results,
                        "utf8": 1,
                    },
                )
                resp.raise_for_status()
                data = resp.json()
        except Exception as e:
            return [], f"{type(e).__name__}: {e}" if str(e) else type(e).__name__
        items = (data.get("query") or {}).get("search") or []
        out: list[SearchResult] = []
        for item in items:
            title = (item.get("title") or "").strip()
            if not title:
                continue
            snippet = (item.get("snippet") or "").replace('<span class="searchmatch">', "").replace("</span>", "")
            out.append(
                SearchResult(
                    title=title,
                    url=f"https://en.wikipedia.org/wiki/{title.replace(' ', '_')}",
                    snippet=snippet or None,
                    source=self.name,
                )
            )
        return out, None

    async def search(self, query: str) -> List[SearchResult]:
        rows, _ = await self.search_with_error(query)
        return rows


class MultiSourceSearcher:
    """并发多源搜索 + URL 归一化去重 + 轮询交错合并 + 线程/协程隔离的报错分类回执。"""

    def __init__(self, searchers: list[AsyncSearcher], max_results: int = 10):
        self.name = "multi_source"
        self.searchers = searchers
        self.max_results = max_results

    @staticmethod
    def _normalize_url(url: str) -> str:
        u = (url or "").strip()
        if not u:
            return ""
        parsed = urlparse(u)
        if not parsed.scheme:
            return u
        netloc = parsed.netloc.lower()
        if netloc.startswith("www."):
            netloc = netloc[4:]
        return f"{parsed.scheme.lower()}://{netloc}{parsed.path}".rstrip("/")

    async def _call_one(self, searcher: Any, query: str) -> tuple[List[SearchResult], Optional[str]]:
        if hasattr(searcher, "search_with_error"):
            return await searcher.search_with_error(query)
        rows = await searcher.search(query)
        err = getattr(searcher, "last_error", None)
        return rows if isinstance(rows, list) else [], str(err) if err else None

    async def search_batch(
        self,
        query: str,
        *,
        workspace: Optional[RunWorkspace] = None,
        use_cache: bool = True,
    ) -> SearchBatch:
        if workspace is not None and use_cache:
            cached = workspace.load_search_snapshot(query)
            if cached is not None:
                return cached

        t0 = time.perf_counter()
        if not self.searchers:
            return SearchBatch(
                query=query,
                empty_reason="all_sources_failed",
                source_errors={"config": "no_search_sources_configured"},
            )

        raw = await asyncio.gather(*(self._call_one(s, query) for s in self.searchers), return_exceptions=True)
        source_counts: dict[str, int] = {}
        source_errors: dict[str, str] = {}
        buckets: list[list[SearchResult]] = []

        for i, item in enumerate(raw):
            src_name = getattr(self.searchers[i], "name", f"source_{i + 1}")
            if isinstance(item, Exception):
                source_counts[src_name] = 0
                source_errors[src_name] = f"{type(item).__name__}: {item}"
                buckets.append([])
                continue
            rows, err = item
            source_counts[src_name] = len(rows)
            if err:
                source_errors[src_name] = err
            tagged = [
                SearchResult(
                    title=r.title,
                    url=r.url,
                    snippet=r.snippet,
                    source=r.source or src_name,
                )
                for r in rows
            ]
            buckets.append(tagged)

        merged: list[SearchResult] = []
        seen: set[str] = set()
        cursor = 0
        while len(merged) < self.max_results:
            progressed = False
            for bucket in buckets:
                if cursor >= len(bucket):
                    continue
                row = bucket[cursor]
                norm = self._normalize_url(row.url)
                if norm and norm not in seen:
                    seen.add(norm)
                    merged.append(row)
                    progressed = True
                    if len(merged) >= self.max_results:
                        break
            if not progressed:
                break
            cursor += 1

        if merged:
            empty_reason = "ok"
        elif len(source_errors) == len(self.searchers):
            empty_reason = "all_sources_failed"
        elif source_errors:
            empty_reason = "partial_failure_empty"
        else:
            empty_reason = "no_results"

        batch = SearchBatch(
            query=query,
            results=merged,
            source_counts=source_counts,
            source_errors=source_errors,
            empty_reason=empty_reason,
            elapsed_ms=int((time.perf_counter() - t0) * 1000),
        )
        if workspace is not None:
            workspace.save_search_snapshot(batch)
        return batch


def build_multi_searcher(cfg: RetrievalConfig) -> MultiSourceSearcher:
    specs = [x.strip().lower() for x in cfg.search_sources.split(",") if x.strip()]
    searchers: list[AsyncSearcher] = []
    serper_key = os.getenv("SERPER_API_KEY", "").strip()
    iqs_key = os.getenv("IQS_API_KEY", "").strip()
    bocha_key = os.getenv("BOCHA_API_KEY", "").strip()

    for spec in specs:
        if spec in ("serper", "google") and serper_key:
            searchers.append(
                SerperSearcher(
                    api_key=serper_key,
                    max_results=cfg.per_source_results,
                    timeout_s=cfg.search_timeout_s,
                    safe=os.getenv("SERPER_SAFE", "active").strip().lower() or "active",
                )
            )
        elif spec in ("iqs", "aliyun_iqs", "aliyun-iqs") and iqs_key:
            searchers.append(
                AliyunIQSSearcher(
                    api_key=iqs_key,
                    base_url=os.getenv("IQS_BASE_URL", "https://cloud-iqs.aliyuncs.com").strip(),
                    engine_type=os.getenv("IQS_ENGINE_TYPE", "Generic").strip(),
                    auth_mode=os.getenv("IQS_AUTH_MODE", "bearer").strip(),
                    max_results=cfg.per_source_results,
                    timeout_s=cfg.search_timeout_s,
                )
            )
        elif spec == "bocha" and bocha_key:
            searchers.append(BochaSearcher(api_key=bocha_key, max_results=cfg.per_source_results, timeout_s=cfg.search_timeout_s))
        elif spec in ("duckduckgo", "ddg"):
            searchers.append(DuckDuckGoSearcher(max_results=cfg.per_source_results))
        elif spec in ("wikipedia", "wiki"):
            searchers.append(WikipediaSearcher(max_results=min(cfg.per_source_results, 10), timeout_s=min(cfg.search_timeout_s, 15.0)))

    if not searchers:
        searchers.append(DuckDuckGoSearcher(max_results=cfg.per_source_results))
    max_results = max(cfg.max_results, cfg.per_source_results * len(searchers))
    return MultiSourceSearcher(searchers=searchers, max_results=max_results)
