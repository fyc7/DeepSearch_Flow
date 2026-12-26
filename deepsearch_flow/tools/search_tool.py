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
from .fetch_tool import get_cached_ssl_context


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
            async with httpx.AsyncClient(timeout=self.timeout_s, follow_redirects=True, verify=get_cached_ssl_context()) as client:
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
            async with httpx.AsyncClient(timeout=self.timeout_s, follow_redirects=True, verify=get_cached_ssl_context()) as client:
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
            async with httpx.AsyncClient(timeout=self.timeout_s, follow_redirects=True, verify=get_cached_ssl_context()) as client:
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


class TavilySearcher:
    """Tavily Search API（免绑卡每月 1,000 credits；默认 basic=1 credit/次）。"""

    def __init__(
        self,
        api_key: str,
        max_results: int = 5,
        timeout_s: float = 20.0,
        search_depth: str = "basic",
    ):
        self.name = "tavily"
        self.api_key = api_key
        self.max_results = max_results
        self.timeout_s = timeout_s
        depth = (search_depth or "basic").strip().lower()
        self.search_depth = depth if depth in ("basic", "advanced", "fast", "ultra-fast") else "basic"

    async def search_with_error(self, query: str) -> tuple[List[SearchResult], Optional[str]]:
        try:
            async with httpx.AsyncClient(timeout=self.timeout_s, follow_redirects=True, verify=get_cached_ssl_context()) as client:
                resp = await client.post(
                    "https://api.tavily.com/search",
                    headers={"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"},
                    json={
                        "query": query,
                        "search_depth": self.search_depth,
                        "max_results": self.max_results,
                        "include_answer": False,
                        "include_raw_content": False,
                    },
                )
                resp.raise_for_status()
                data = resp.json()
        except Exception as e:
            return [], f"{type(e).__name__}: {e}" if str(e) else type(e).__name__
        out: list[SearchResult] = []
        for item in data.get("results") or []:
            url = (item.get("url") or "").strip()
            title = (item.get("title") or url).strip()
            snippet = (item.get("content") or item.get("snippet") or "").strip() or None
            if title and url:
                out.append(SearchResult(title=title, url=url, snippet=snippet, source=self.name))
        return out[: self.max_results], None

    async def search(self, query: str) -> List[SearchResult]:
        rows, _ = await self.search_with_error(query)
        return rows


class ExaSearcher:
    """Exa AI Search API（免绑卡每月 $10；默认 lite 模式约 2,500 次/月，附 highlights）。"""

    def __init__(
        self,
        api_key: str,
        max_results: int = 5,
        timeout_s: float = 20.0,
        search_type: str = "lite",
    ):
        self.name = "exa"
        self.api_key = api_key
        self.max_results = max_results
        self.timeout_s = timeout_s
        self.search_type = (search_type or "lite").strip().lower() or "lite"

    async def search_with_error(self, query: str) -> tuple[List[SearchResult], Optional[str]]:
        try:
            async with httpx.AsyncClient(timeout=self.timeout_s, follow_redirects=True, verify=get_cached_ssl_context()) as client:
                resp = await client.post(
                    "https://api.exa.ai/search",
                    headers={"x-api-key": self.api_key, "Content-Type": "application/json"},
                    json={
                        "query": query,
                        "type": self.search_type,
                        "numResults": self.max_results,
                        "contents": {"highlights": True},
                    },
                )
                resp.raise_for_status()
                data = resp.json()
        except Exception as e:
            return [], f"{type(e).__name__}: {e}" if str(e) else type(e).__name__
        out: list[SearchResult] = []
        for item in data.get("results") or []:
            url = (item.get("url") or "").strip()
            title = (item.get("title") or url).strip()
            hl = [str(x).strip() for x in (item.get("highlights") or []) if str(x).strip()]
            snippet = " ".join(hl) or ((item.get("text") or "").strip()[:400] or None)
            if title and url:
                out.append(SearchResult(title=title, url=url, snippet=snippet, source=self.name))
        return out[: self.max_results], None

    async def search(self, query: str) -> List[SearchResult]:
        rows, _ = await self.search_with_error(query)
        return rows


class DuckDuckGoSearcher:
    """免费多后端搜索器（ddgs）：优先 yahoo，短退避重试 1 次后按序切 duckduckgo / brave，并保留每源明细状态。"""

    def __init__(
        self,
        max_results: int = 5,
        timeout_s: float = 8.0,
        backends: tuple[str, ...] | None = None,
        retry_backoff_s: float = 0.6,
    ):
        self.name = "duckduckgo"
        self.max_results = max_results
        self.timeout_s = max(4.0, min(float(timeout_s or 8.0), 8.0))
        if backends is not None:
            self.backends = tuple(b.strip().lower() for b in backends if b.strip())
        else:
            env_b = os.getenv("DDGS_BACKENDS", "yahoo,duckduckgo,brave").strip()
            self.backends = tuple(b.strip().lower() for b in env_b.split(",") if b.strip()) or ("yahoo", "duckduckgo", "brave")
        self.retry_backoff_s = max(0.0, float(retry_backoff_s))

    @staticmethod
    def _is_no_results_exc(exc: Exception) -> bool:
        return "no results found" in str(exc).lower()

    @staticmethod
    def _is_transient_exc(exc: Exception) -> bool:
        msg = f"{type(exc).__name__}: {exc}".lower()
        return any(k in msg for k in ("timeout", "connecterror", "connect", "temporar", "429", "502", "503", "504", "reset"))

    def _run_backend(self, ddgs_cls: type, query: str, backend: str) -> List[SearchResult]:
        out: list[SearchResult] = []
        with ddgs_cls(timeout=int(round(self.timeout_s))) as ddgs:
            rows = ddgs.text(query, max_results=self.max_results, backend=backend)
            for r in rows or []:
                url = (r.get("href") or "").strip()
                title = (r.get("title") or "").strip()
                if url and title:
                    out.append(SearchResult(title=title, url=url, snippet=r.get("body"), source=f"ddgs:{backend}"))
        return out

    def _search_sync(self, query: str) -> tuple[List[SearchResult], Optional[str]]:
        try:
            from ddgs import DDGS
        except Exception as e:
            return [], f"{type(e).__name__}: {e}" if str(e) else type(e).__name__

        notes: list[str] = []
        had_real_error = False
        retried_once = False

        for backend in self.backends:
            attempt_labels = [backend]
            idx = 0
            while idx < len(attempt_labels):
                label = attempt_labels[idx]
                idx += 1
                try:
                    out = self._run_backend(DDGS, query, backend)
                    if out:
                        return out, None
                    notes.append(f"{label}=无结果")
                except Exception as e:
                    if self._is_no_results_exc(e):
                        notes.append(f"{label}=无结果")
                        continue
                    had_real_error = True
                    brief = f"{type(e).__name__}: {str(e)[:90]}" if str(e) else type(e).__name__
                    notes.append(f"{label}={brief}")
                    # 仅对首个瞬时网络/超时错误（优先首源）做 1 次短退避重试，避免拖长整体耗时
                    if not retried_once and backend == self.backends[0] and self._is_transient_exc(e):
                        retried_once = True
                        if self.retry_backoff_s > 0:
                            time.sleep(self.retry_backoff_s)
                        attempt_labels.append(f"{backend}#retry")

        summary = "; ".join(notes) if notes else "no_backends_configured"
        if had_real_error:
            return [], f"免费搜索源异常/回退耗尽 → {summary}"
        return [], None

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
                verify=get_cached_ssl_context(),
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
    """并发多源搜索 + URL 归一化去重 + 按需免费源兜底（主力源足够时不触发兜底，避免超时噪声）。"""

    def __init__(
        self,
        searchers: list[AsyncSearcher],
        max_results: int = 10,
        fallback_searchers: Optional[list[AsyncSearcher]] = None,
        fallback_min_results: int = 3,
    ):
        self.name = "multi_source"
        self.searchers = searchers
        self.fallback_searchers = list(fallback_searchers or [])
        self.fallback_min_results = max(1, int(fallback_min_results))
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

        async def _run_group(group: list[AsyncSearcher]) -> tuple[list[list[SearchResult]], dict[str, int], dict[str, str]]:
            raw = await asyncio.gather(*(self._call_one(s, query) for s in group), return_exceptions=True)
            sc: dict[str, int] = {}
            se: dict[str, str] = {}
            bkts: list[list[SearchResult]] = []
            for i, item in enumerate(raw):
                src_name = getattr(group[i], "name", f"source_{i + 1}")
                if isinstance(item, Exception):
                    sc[src_name] = 0
                    se[src_name] = f"{type(item).__name__}: {item}"
                    bkts.append([])
                    continue
                rows, err = item
                sc[src_name] = len(rows)
                if err:
                    se[src_name] = err
                bkts.append(
                    [
                        SearchResult(
                            title=r.title,
                            url=r.url,
                            snippet=r.snippet,
                            source=r.source or src_name,
                        )
                        for r in rows
                    ]
                )
            return bkts, sc, se

        def _merge_into(merged_list: list[SearchResult], seen_set: set[str], bkts: list[list[SearchResult]]) -> None:
            cursor = 0
            while len(merged_list) < self.max_results:
                progressed = False
                for bucket in bkts:
                    if cursor >= len(bucket):
                        continue
                    row = bucket[cursor]
                    norm = self._normalize_url(row.url)
                    if norm and norm not in seen_set:
                        seen_set.add(norm)
                        merged_list.append(row)
                        progressed = True
                        if len(merged_list) >= self.max_results:
                            break
                if not progressed:
                    break
                cursor += 1

        buckets, source_counts, source_errors = await _run_group(self.searchers)
        merged: list[SearchResult] = []
        seen: set[str] = set()
        _merge_into(merged, seen, buckets)

        total_called = len(self.searchers)
        # P1：仅当主力源全部失败或去重结果不足 fallback_min_results 时，才按需触发免费兜底源
        if self.fallback_searchers and len(merged) < self.fallback_min_results:
            fb_bkts, fb_sc, fb_se = await _run_group(self.fallback_searchers)
            source_counts.update(fb_sc)
            source_errors.update(fb_se)
            _merge_into(merged, seen, fb_bkts)
            total_called += len(self.fallback_searchers)

        if merged:
            empty_reason = "ok"
        elif len(source_errors) == total_called:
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
    primaries: list[AsyncSearcher] = []
    fallbacks: list[AsyncSearcher] = []
    serper_key = os.getenv("SERPER_API_KEY", "").strip()
    iqs_key = os.getenv("IQS_API_KEY", "").strip()
    bocha_key = os.getenv("BOCHA_API_KEY", "").strip()
    tavily_key = os.getenv("TAVILY_API_KEY", "").strip()
    exa_key = os.getenv("EXA_API_KEY", "").strip()

    for spec in specs:
        if spec in ("serper", "google") and serper_key:
            primaries.append(
                SerperSearcher(
                    api_key=serper_key,
                    max_results=cfg.per_source_results,
                    timeout_s=cfg.search_timeout_s,
                    safe=os.getenv("SERPER_SAFE", "active").strip().lower() or "active",
                )
            )
        elif spec in ("iqs", "aliyun_iqs", "aliyun-iqs") and iqs_key:
            primaries.append(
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
            primaries.append(BochaSearcher(api_key=bocha_key, max_results=cfg.per_source_results, timeout_s=cfg.search_timeout_s))
        elif spec == "tavily" and tavily_key:
            primaries.append(
                TavilySearcher(
                    api_key=tavily_key,
                    max_results=cfg.per_source_results,
                    timeout_s=cfg.search_timeout_s,
                    search_depth=os.getenv("TAVILY_SEARCH_DEPTH", "basic").strip().lower() or "basic",
                )
            )
        elif spec == "exa" and exa_key:
            primaries.append(
                ExaSearcher(
                    api_key=exa_key,
                    max_results=cfg.per_source_results,
                    timeout_s=cfg.search_timeout_s,
                    search_type=os.getenv("EXA_SEARCH_TYPE", "lite").strip().lower() or "lite",
                )
            )
        elif spec in ("duckduckgo", "ddg"):
            fallbacks.append(DuckDuckGoSearcher(max_results=cfg.per_source_results, timeout_s=cfg.search_timeout_s))
        elif spec in ("wikipedia", "wiki"):
            fallbacks.append(WikipediaSearcher(max_results=min(cfg.per_source_results, 10), timeout_s=min(cfg.search_timeout_s, 15.0)))

    if primaries:
        max_results = max(cfg.max_results, cfg.per_source_results * len(primaries))
        return MultiSourceSearcher(
            searchers=primaries,
            fallback_searchers=fallbacks,
            fallback_min_results=max(1, int(os.getenv("FALLBACK_MIN_RESULTS", "3"))),
            max_results=max_results,
        )
    if not fallbacks:
        fallbacks.append(DuckDuckGoSearcher(max_results=cfg.per_source_results, timeout_s=cfg.search_timeout_s))
    max_results = max(cfg.max_results, cfg.per_source_results * len(fallbacks))
    return MultiSourceSearcher(searchers=fallbacks, max_results=max_results)
