# -*- coding: utf-8 -*-
"""抓取工具（迁移自 DeepSearch_Agent 并补充 fetcher/quality 元信息）：
- 智能中文编码识别（HTTP/meta/utf-8/gb18030）
- 质检回退：Simple -> Jina(direct) -> Jina(browser)
- 默认返回清洗后的完整正文，显式传入 query 时返回本次选段
"""
from __future__ import annotations

from .. import observations as obs

import asyncio
import heapq
import io
import os
import re
import ssl
import threading
from typing import Iterator, Optional
from urllib.parse import urlparse

import httpx
from bs4 import BeautifulSoup

from ..config import RetrievalConfig
from ..schemas import Document

_SSL_LOCK = threading.Lock()
_CACHED_SSL_CTX: Optional[ssl.SSLContext] = None


def get_cached_ssl_context() -> ssl.SSLContext:
    """进程级缓存 SSLContext：避免 Windows 下每次新建 httpx.AsyncClient() 阻塞事件循环 2~3 秒。"""
    global _CACHED_SSL_CTX
    if _CACHED_SSL_CTX is None:
        with _SSL_LOCK:
            if _CACHED_SSL_CTX is None:
                try:
                    import certifi

                    _CACHED_SSL_CTX = ssl.create_default_context(cafile=certifi.where())
                except Exception:
                    _CACHED_SSL_CTX = ssl.create_default_context()
    return _CACHED_SSL_CTX

DEFAULT_BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

ANTIBOT_MARKERS = (
    "just a moment...",
    "enable javascript and cookies",
    "checking your browser",
    "access denied",
    "attention required! | cloudflare",
    "请开启javascript",
    "安全验证",
)


def _clean_text(text: str) -> str:
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    text = re.sub(r"(?<=\S)[ \t]{2,}", " ", text)
    return text.strip()


def _decode_html_bytes(resp: httpx.Response) -> str:
    raw = resp.content or b""
    if not raw:
        return ""
    declared: list[str] = []
    ct = (resp.headers.get("content-type") or "").lower()
    m_ct = re.search(r"charset=([a-zA-Z0-9_-]+)", ct)
    if m_ct:
        declared.append(m_ct.group(1).lower())
    head_ascii = raw[:4096].decode("ascii", errors="ignore")
    m_meta = re.search(r"charset=['\"]?\s*([a-zA-Z0-9_-]+)", head_ascii, flags=re.IGNORECASE)
    if m_meta:
        declared.append(m_meta.group(1).lower())
    if resp.encoding:
        declared.append(resp.encoding.lower())
    candidates: list[str] = []
    for enc in declared + ["utf-8", "gb18030"]:
        norm = "gb18030" if enc in ("gbk", "gb2312", "gb-2312", "gb_2312") else enc
        if norm and norm not in candidates:
            candidates.append(norm)
    best_text = ""
    best_bad = len(raw) + 1
    for enc in candidates:
        try:
            decoded = raw.decode(enc)
            if "\ufffd" not in decoded:
                return decoded
        except Exception:
            try:
                decoded = raw.decode(enc, errors="replace")
                bad = decoded.count("\ufffd")
                if bad < best_bad:
                    best_bad = bad
                    best_text = decoded
            except Exception:
                continue
    return best_text or raw.decode("utf-8", errors="replace")


def _is_low_quality(content: str, min_chars: int = 80) -> tuple[bool, str]:
    txt = (content or "").strip()
    if not txt:
        return True, "empty_body"
    bad_cnt = txt.count("\ufffd")
    if bad_cnt >= 3 and (bad_cnt / max(1, len(txt))) > 0.02:
        return True, f"mojibake({bad_cnt})"
    low = txt.lower()
    if len(txt) < 600 and any(m in low for m in ANTIBOT_MARKERS):
        return True, "antibot_shell"
    if len(txt) < min_chars:
        return True, f"short_shell({len(txt)}c)"
    return False, "ok"


def _chunk_text(text: str, chunk_size: int = 800, overlap: int = 120) -> Iterator[str]:
    chunk_size = max(200, chunk_size)
    overlap = max(0, min(overlap, chunk_size // 2))
    step = chunk_size - overlap
    for i in range(0, len(text), step):
        yield text[i : i + chunk_size]
        if i + chunk_size >= len(text):
            break


def _extract_query_passages(
    text: str,
    query: Optional[str],
    top_k: int = RetrievalConfig.fetch_query_topk,
    chunk_size: int = 800,
    overlap: int = 120,
) -> str:
    if not query or not query.strip() or not text:
        return text
    raw_terms = [t.strip().lower() for t in re.split(r"[\s,;，。！？:：()\[\]{}\"'`]+", query) if len(t.strip()) >= 2]
    terms = list(dict.fromkeys(raw_terms))
    if not terms:
        return text
    # 全文逐块打分，只额外保留 Top-K。分数相同时优先靠前的块。
    top_k = max(1, top_k)
    best: list[tuple[int, int, str]] = []
    count = 0
    for count, ch in enumerate(_chunk_text(text, chunk_size, overlap), start=1):
        low = ch.lower()
        score = sum(1 for t in terms if t in low)
        if score > 0:
            heapq.heappush(best, (score, -count, ch))
            if len(best) > top_k:
                heapq.heappop(best)
    if count <= top_k or not best:
        return text
    picked = [ch for _, _, ch in sorted(best, reverse=True)]
    return _clean_text("\n\n".join(picked))


def select_passages(doc: Document, query: Optional[str], cfg: RetrievalConfig) -> Document:
    """为当前任务选段，保留 URL 缓存中的全文。学术接口和保底摘要直接进入压缩层。"""
    if not query or doc.quality == "snippet_only":
        return doc
    if doc.fetcher not in {"simple", "simple_pdf"} and not doc.fetcher.startswith("jina_"):
        return doc
    selected = _extract_query_passages(
        doc.content, query, cfg.fetch_query_topk, cfg.fetch_query_chunk_size, cfg.fetch_query_chunk_overlap,
    )
    return doc if selected == doc.content else doc.model_copy(update={"content": selected})


def _headers(url: str) -> dict[str, str]:
    h = dict(DEFAULT_BROWSER_HEADERS)
    parsed = urlparse(url)
    if parsed.scheme and parsed.netloc:
        h["Referer"] = f"{parsed.scheme}://{parsed.netloc}"
    return h


class SimpleFetcher:
    def __init__(self, cfg: RetrievalConfig):
        self.cfg = cfg
        self.name = "simple"
        self._client: Optional[httpx.AsyncClient] = None

    async def open_session(self) -> None:
        if self._client is None:
            self._client = httpx.AsyncClient(
                follow_redirects=True,
                http2=True,
                verify=get_cached_ssl_context(),
                limits=httpx.Limits(max_connections=20, max_keepalive_connections=12),
            )

    async def close_session(self) -> None:
        if self._client is not None:
            client = self._client
            self._client = None
            await client.aclose()

    async def fetch(self, url: str, query: Optional[str] = None) -> Document:
        obs.record("fetch_request", name="direct")
        parsed = urlparse((url or "").strip())
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError(f"invalid_url_scheme: {url[:60]}")
        timeout = httpx.Timeout(connect=min(10.0, self.cfg.fetch_timeout_s), read=self.cfg.fetch_timeout_s, write=self.cfg.fetch_timeout_s, pool=self.cfg.fetch_timeout_s)
        if self._client is not None:
            resp = await self._client.get(url, headers=_headers(url), timeout=timeout)
            resp.raise_for_status()
            ct = (resp.headers.get("content-type") or "").lower()
            if "pdf" in ct or url.lower().endswith(".pdf"):
                return await asyncio.to_thread(self._parse_pdf, url, resp.content, query)
            return await asyncio.to_thread(self._parse_html, url, resp, query)
        async with httpx.AsyncClient(
            timeout=timeout,
            follow_redirects=True,
            http2=True,
            verify=get_cached_ssl_context(),
        ) as client:
            resp = await client.get(url, headers=_headers(url))
            resp.raise_for_status()
            ct = (resp.headers.get("content-type") or "").lower()
            if "pdf" in ct or url.lower().endswith(".pdf"):
                return await asyncio.to_thread(self._parse_pdf, url, resp.content, query)
        return await asyncio.to_thread(self._parse_html, url, resp, query)

    def _parse_html(self, url: str, resp: httpx.Response, query: Optional[str] = None) -> Document:
        html = _decode_html_bytes(resp)
        soup = BeautifulSoup(html, "html.parser")
        for tag in soup(["script", "style", "noscript"]):
            tag.decompose()
        title = soup.title.string.strip() if soup.title and soup.title.string else ""
        text = _clean_text(soup.get_text("\n"))
        doc = Document(url=url, title=title, content=text, fetcher=self.name)
        return select_passages(doc, query, self.cfg)

    def _parse_pdf(self, url: str, data: bytes, query: Optional[str] = None) -> Document:
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(data))
        pages: list[str] = []
        raw_pages: list[tuple[int, str]] = []
        for i, page in enumerate(reader.pages, start=1):
            txt = (page.extract_text() or "").strip()
            if txt:
                pages.append(f"[第{i}页]\n{txt}")
                raw_pages.append((i, txt))
        content = _clean_text("\n\n".join(pages))
        meta_title = ""
        try:
            if reader.metadata and getattr(reader.metadata, "title", None):
                meta_title = str(reader.metadata.title).strip()
        except Exception:
            meta_title = ""
        doc = Document(url=url, title=meta_title or "PDF Document", content=content, fetcher="simple_pdf")
        out = select_passages(doc, query, self.cfg)
        phrases = list(dict.fromkeys(p.strip() for p in re.findall(r'"([^"]{2,})"', query or "") if p.strip()))
        if phrases and raw_pages:
            stats = []
            for ph in phrases[:3]:
                low = ph.lower()
                hits = [pg_no for pg_no, txt in raw_pages if low in txt.lower()]
                page_list = ", ".join(str(x) for x in hits[:30]) + (" ..." if len(hits) > 30 else "")
                stats.append(f'精确匹配 "{ph}": 共 {len(hits)} 页' + (f"（页码: {page_list}）" if hits else ""))
            header = f"[PDF全文页级统计] 可提取文本页: {len(raw_pages)}/{len(reader.pages)} | " + " | ".join(stats)
            out = out.model_copy(update={"content": header + "\n" + out.content})
        return out


class JinaReaderFetcher:
    def __init__(self, cfg: RetrievalConfig, engine: str = "direct"):
        self.cfg = cfg
        self.engine = engine
        self.name = f"jina_{engine}"
        cleaned = (cfg.jina_base_url or "https://r.jina.ai/").strip()
        cleaned = re.sub(r"/https?:/+$", "/", cleaned, flags=re.IGNORECASE)
        self.base_url = cleaned.rstrip("/") + "/"
        self._client: Optional[httpx.AsyncClient] = None

    async def open_session(self) -> None:
        if self._client is None:
            self._client = httpx.AsyncClient(
                follow_redirects=True,
                verify=get_cached_ssl_context(),
                limits=httpx.Limits(max_connections=10, max_keepalive_connections=6),
            )

    async def close_session(self) -> None:
        if self._client is not None:
            client = self._client
            self._client = None
            await client.aclose()

    async def fetch(self, url: str, query: Optional[str] = None) -> Document:
        obs.record("fetch_request", name="jina")
        target = (url or "").strip()
        parsed = urlparse(target)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError(f"invalid_url_scheme: {target[:60]}")
        headers = {
            **_headers(url),
            "X-Engine": self.engine,
            "X-Return-Format": "text",
            "X-Timeout": str(int(self.cfg.fetch_timeout_s)),
        }
        if budget := os.getenv("JINA_TOKEN_BUDGET", "").strip():
            headers["X-Token-Budget"] = str(int(budget))
        if self.cfg.jina_api_key:
            headers["Authorization"] = f"Bearer {self.cfg.jina_api_key}"
        timeout = max(self.cfg.fetch_timeout_s, 20.0)
        if self._client is not None:
            resp = await self._client.get(f"{self.base_url}{target}", headers=headers, timeout=timeout)
            resp.raise_for_status()
            text = _clean_text(resp.text)
        else:
            async with httpx.AsyncClient(
                timeout=timeout,
                follow_redirects=True,
                verify=get_cached_ssl_context(),
            ) as client:
                resp = await client.get(f"{self.base_url}{target}", headers=headers)
                resp.raise_for_status()
                text = _clean_text(resp.text)
        doc = Document(url=url, title=f"JinaReader: {url}", content=text, fetcher=self.name)
        return select_passages(doc, query, self.cfg)


class HybridFetcher:
    def __init__(self, fetchers: list[object], min_chars: int = 80):
        self.fetchers = fetchers
        self.min_chars = min_chars

    async def open_session(self) -> None:
        for f in self.fetchers:
            opener = getattr(f, "open_session", None)
            if callable(opener):
                await opener()

    async def close_session(self) -> None:
        for f in self.fetchers:
            closer = getattr(f, "close_session", None)
            if callable(closer):
                await closer()

    async def fetch(self, url: str, query: Optional[str] = None) -> Document:
        errs: list[str] = []
        best_fallback: Optional[Document] = None
        # 优先调用显式匹配该 URL 模式的专用抓手（如学术 API），不匹配的专用抓手零开销跳过
        matched_special = []
        general = []
        for f in self.fetchers:
            matcher = getattr(f, "matches", None)
            if callable(matcher):
                if matcher(url):
                    matched_special.append(f)
            else:
                general.append(f)
        ordered = matched_special + general
        for f in ordered:
            fname = getattr(f, "name", type(f).__name__)
            try:
                doc = await f.fetch(url, query=query)
            except Exception as exc:
                detail = str(exc).strip()[:140]
                errs.append(f"{fname}: {type(exc).__name__}" + (f": {detail}" if detail else ""))
                continue
            low, reason = _is_low_quality(doc.content, min_chars=self.min_chars)
            doc.quality = reason
            if not low:
                return doc
            if best_fallback is None or len(doc.content) > len(best_fallback.content):
                best_fallback = doc
        if best_fallback is not None:
            return best_fallback
        if errs:
            raise RuntimeError(" | ".join(errs))
        raise RuntimeError("HybridFetcher 未配置可用 fetcher")


def build_fetcher(cfg: RetrievalConfig) -> HybridFetcher | SimpleFetcher | JinaReaderFetcher:
    from .academic import AcademicApiFetcher

    mode = cfg.fetch_mode
    if mode == "simple":
        return SimpleFetcher(cfg)
    if mode == "jina":
        return JinaReaderFetcher(cfg, engine=os.getenv("JINA_ENGINE", "direct").strip() or "direct")
    # AcademicApiFetcher 仅在 URL 命中 pubmed / doi.org / arxiv 时接管，平时 0 开销
    # r.jina.ai 现拦截匿名请求（40103）；仅在配置了 JINA_API_KEY 时启用 Jina 回退
    fetchers: list[object] = [AcademicApiFetcher(cfg), SimpleFetcher(cfg)]
    if (cfg.jina_api_key or "").strip():
        fetchers.append(JinaReaderFetcher(cfg, engine="direct"))
        fetchers.append(JinaReaderFetcher(cfg, engine="browser"))
    return HybridFetcher(fetchers)
