# -*- coding: utf-8 -*-
"""合法免费开放学术 API 适配层（v0.8.0）：
1) AcademicApiFetcher：仅在 URL 命中 pubmed / doi.org / arxiv 模式时自动接管，
   调官方免费公开接口拿 OA 全文 XML 或官方完整摘要（非学术 URL 零开销跳过）。
   - PubMed (NCBI E-utilities efetch) -> 有 PMCID 再尝试 Europe PMC fullTextXML
   - DOI -> Europe PMC REST search (OA 拿 fullTextXML / 非 OA 拿摘要) -> 无命中回退 OpenAlex abstract_inverted_index
   - arXiv -> export.arxiv.org Atom API
2) search_academic：独立按需学术搜索工具（不混入默认 search_batch），
   仅在任务明确涉及论文/实验文献/预印本时由子代理显式调用。
"""
from __future__ import annotations

from .. import observations as obs

import asyncio
import html
import re
import time
import xml.etree.ElementTree as ET
from typing import Optional
from urllib.parse import quote, unquote

import httpx

from ..config import RetrievalConfig
from ..schemas import Document, SearchBatch, SearchResult

_USER_AGENT = "DeepSearchFlow/0.8 (+https://github.com/local/deepsearch_flow; academic-api)"
_PUBMED_RE = re.compile(r"pubmed\.ncbi\.nlm\.nih\.gov/(\d+)", re.IGNORECASE)
_ARXIV_RE = re.compile(r"arxiv\.org/(?:abs|pdf|html)/([a-zA-Z\-]+/\d{7}|\d{4}\.\d{4,5}(?:v\d+)?)", re.IGNORECASE)
_DOI_URL_RE = re.compile(r"doi\.org/(10\.\d{4,9}/[^\s?#]+)", re.IGNORECASE)
_DOI_INLINE_RE = re.compile(r"(10\.\d{4,9}/[^\s?#&\"'<>]+)", re.IGNORECASE)


def _strip_xml_text(raw_xml: str) -> str:
    txt = re.sub(r"<(sec|p|title|caption|tr|row|label)[^>]*>", "\n\n", raw_xml, flags=re.IGNORECASE)
    txt = re.sub(r"<[^>]+>", " ", txt)
    txt = html.unescape(txt)
    txt = re.sub(r"[ \t]{2,}", " ", txt)
    txt = re.sub(r"\n{3,}", "\n\n", txt)
    return txt.strip()


def _reconstruct_openalex_abstract(inv_index: Optional[dict]) -> str:
    if not isinstance(inv_index, dict) or not inv_index:
        return ""
    pos_map: dict[int, str] = {}
    for word, positions in inv_index.items():
        if not isinstance(positions, list):
            continue
        for p in positions:
            try:
                pos_map[int(p)] = str(word)
            except Exception:
                continue
    if not pos_map:
        return ""
    return " ".join(pos_map[i] for i in sorted(pos_map.keys())).strip()


def _extract_academic_id(url: str) -> tuple[str, str]:
    raw = unquote((url or "").strip())
    if not raw:
        return "", ""
    m = _PUBMED_RE.search(raw)
    if m:
        return "pubmed", m.group(1)
    m = _ARXIV_RE.search(raw)
    if m:
        aid = re.sub(r"\.pdf$", "", m.group(1), flags=re.IGNORECASE)
        return "arxiv", aid
    m = _DOI_URL_RE.search(raw)
    if m:
        return "doi", m.group(1).rstrip(".,;)")
    if any(host in raw.lower() for host in ("wiley.com", "nature.com", "cell.com", "springer.com", "oup.com", "sagepub.com", "tandfonline.com", "sciencedirect.com")):
        m = _DOI_INLINE_RE.search(raw)
        if m:
            return "doi", m.group(1).rstrip(".,;)")
    return "", ""


def _local_tag(tag: str) -> str:
    return tag.split("}", 1)[-1] if "}" in tag else tag


def _xml_child_text(elem: ET.Element) -> str:
    return " ".join("".join(elem.itertext()).split()).strip()


def _parse_pubmed_xml(xml_text: str) -> tuple[str, str, str, str]:
    """返回 (title, abstract, meta_line, pmcid)。"""
    root = ET.fromstring(xml_text)
    title, year, journal, pmcid = "", "", "", ""
    abs_parts: list[str] = []
    for el in root.iter():
        lt = _local_tag(el.tag)
        if lt == "ArticleTitle" and not title:
            title = _xml_child_text(el)
        elif lt == "AbstractText":
            label = (el.attrib.get("Label") or "").strip()
            body = _xml_child_text(el)
            if body:
                abs_parts.append(f"{label}: {body}" if label else body)
        elif lt == "Title" and not journal:
            journal = _xml_child_text(el)
        elif lt == "Year" and not year:
            y = _xml_child_text(el)
            if y.isdigit():
                year = y
        elif lt == "ArticleId" and el.attrib.get("IdType") == "pmc" and not pmcid:
            pmcid = _xml_child_text(el).upper()
            if pmcid and not pmcid.startswith("PMC"):
                pmcid = f"PMC{pmcid}"
    meta = " · ".join(x for x in (journal, year, pmcid) if x)
    return title, "\n".join(abs_parts).strip(), meta, pmcid


def _parse_arxiv_atom(xml_text: str) -> list[dict[str, str]]:
    root = ET.fromstring(xml_text)
    items: list[dict[str, str]] = []
    for entry in root.iter():
        if _local_tag(entry.tag) != "entry":
            continue
        title, summary, link, pub = "", "", "", ""
        authors: list[str] = []
        for ch in list(entry):
            lt = _local_tag(ch.tag)
            if lt == "title":
                title = _xml_child_text(ch)
            elif lt == "summary":
                summary = _xml_child_text(ch)
            elif lt == "id" and not link:
                link = _xml_child_text(ch)
            elif lt == "published" and not pub:
                pub = _xml_child_text(ch)[:10]
            elif lt == "author":
                for sub in list(ch):
                    if _local_tag(sub.tag) == "name":
                        nm = _xml_child_text(sub)
                        if nm:
                            authors.append(nm)
        if title and link:
            items.append({
                "title": title,
                "url": link,
                "summary": summary,
                "published": pub,
                "authors": ", ".join(authors[:6]),
            })
    return items


class AcademicApiFetcher:
    """按 URL 模式自动接管的免费官方学术 API 抓手。"""

    def __init__(self, cfg: RetrievalConfig):
        self.cfg = cfg
        self.name = "academic_api"

    def matches(self, url: str) -> bool:
        kind, ident = _extract_academic_id(url)
        return bool(kind and ident)

    def _ssl_ctx(self):
        from .fetch_tool import get_cached_ssl_context

        return get_cached_ssl_context()

    async def _fetch_europepmc_fulltext(self, client: httpx.AsyncClient, pmcid: str, url: str, fallback_title: str) -> Optional[Document]:
        api = f"https://www.ebi.ac.uk/europepmc/webservices/rest/{quote(pmcid)}/fullTextXML"
        try:
            obs.record("fetch_request", name="academic")
            resp = await client.get(api)
            if resp.status_code != 200 or len(resp.text) < 400:
                return None
            clean = _strip_xml_text(resp.text)
            if len(clean) < 200:
                return None
            return Document(
                url=url,
                title=fallback_title or pmcid,
                content=clean,
                fetcher="europepmc_oa",
                quality="ok",
            )
        except Exception:
            return None

    async def _fetch_pubmed(self, client: httpx.AsyncClient, pmid: str, url: str) -> Document:
        api = f"https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi?db=pubmed&id={quote(pmid)}&retmode=xml"
        obs.record("fetch_request", name="academic")
        resp = await client.get(api)
        resp.raise_for_status()
        title, abstract, meta, pmcid = _parse_pubmed_xml(resp.text)
        if pmcid:
            full_doc = await self._fetch_europepmc_fulltext(client, pmcid, url, title)
            if full_doc is not None:
                return full_doc
        parts = [p for p in (f"标题：{title}" if title else "", f"元数据：{meta}" if meta else "", f"摘要：\n{abstract}" if abstract else "") if p]
        content = "\n\n".join(parts).strip()
        if not content:
            raise RuntimeError(f"pubmed_empty:{pmid}")
        return Document(url=url, title=title or f"PubMed {pmid}", content=content, fetcher="pubmed_api", quality="ok")

    async def _fetch_doi(self, client: httpx.AsyncClient, doi: str, url: str) -> Document:
        # 1) Europe PMC：命中 OA 且有 PMCID 时优先拿公开全文 XML；否则取官方摘要
        epmc_url = f"https://www.ebi.ac.uk/europepmc/webservices/rest/search?query=DOI:%22{quote(doi, safe='')}%22&format=json&resultType=core&pageSize=1"
        try:
            obs.record("fetch_request", name="academic")
            resp = await client.get(epmc_url)
            if resp.status_code == 200:
                rows = (((resp.json() or {}).get("resultList") or {}).get("result") or [])
                if rows:
                    rec = rows[0]
                    title = str(rec.get("title") or "").strip()
                    pmcid = str(rec.get("pmcid") or "").strip().upper()
                    is_oa = str(rec.get("isOpenAccess") or "").upper() == "Y"
                    if pmcid and is_oa:
                        full_doc = await self._fetch_europepmc_fulltext(client, pmcid, url, title)
                        if full_doc is not None:
                            return full_doc
                    abstract = _strip_xml_text(str(rec.get("abstractText") or ""))
                    journal = str(rec.get("journalTitle") or "").strip()
                    year = str(rec.get("pubYear") or "").strip()
                    oa_pdf = ""
                    for ft in (((rec.get("fullTextUrlList") or {}).get("fullTextUrl")) or []):
                        if str(ft.get("availabilityCode") or "").upper() == "OA" and ft.get("url"):
                            oa_pdf = str(ft["url"])
                            break
                    if abstract:
                        meta = " · ".join(x for x in (journal, year, f"DOI:{doi}", pmcid) if x)
                        extra = f"\n开放副本链接：{oa_pdf}" if oa_pdf else ""
                        content = f"标题：{title}\n元数据：{meta}{extra}\n\n摘要（官方 API，非 OA 正文未公开）：\n{abstract}" if not is_oa else f"标题：{title}\n元数据：{meta}{extra}\n\n摘要：\n{abstract}"
                        return Document(url=url, title=title or doi, content=content, fetcher="europepmc_meta", quality="ok")
        except Exception:
            pass

        # 2) OpenAlex 回退：覆盖非生物医学学科（CS/物理/人文等 DOI）
        oa_url = f"https://api.openalex.org/works/https://doi.org/{quote(doi, safe='/')}"
        obs.record("fetch_request", name="academic")
        resp = await client.get(oa_url)
        resp.raise_for_status()
        work = resp.json() or {}
        title = str(work.get("title") or "").strip()
        year = str(work.get("publication_year") or "").strip()
        abstract = _reconstruct_openalex_abstract(work.get("abstract_inverted_index"))
        oa_info = work.get("best_oa_location") or {}
        pdf_url = str(oa_info.get("pdf_url") or oa_info.get("landing_page_url") or "").strip()
        if not abstract and not title:
            raise RuntimeError(f"openalex_empty:{doi}")
        parts = [
            f"标题：{title}" if title else "",
            f"年份：{year} · DOI:{doi}" if year else f"DOI:{doi}",
            f"开放获取链接：{pdf_url}" if pdf_url else "",
            f"摘要（OpenAlex 官方元数据）：\n{abstract}" if abstract else "",
        ]
        return Document(
            url=url,
            title=title or doi,
            content="\n\n".join(p for p in parts if p),
            fetcher="openalex_meta",
            quality="ok" if abstract else "short_shell",
        )

    async def _fetch_arxiv(self, client: httpx.AsyncClient, arxiv_id: str, url: str) -> Document:
        api = f"https://export.arxiv.org/api/query?id_list={quote(arxiv_id)}"
        obs.record("fetch_request", name="academic")
        resp = await client.get(api)
        resp.raise_for_status()
        items = _parse_arxiv_atom(resp.text)
        if not items:
            raise RuntimeError(f"arxiv_empty:{arxiv_id}")
        it = items[0]
        content = f"标题：{it['title']}\n作者：{it['authors']}\n日期：{it['published']}\n\n摘要：\n{it['summary']}"
        return Document(url=url, title=it["title"], content=content, fetcher="arxiv_api", quality="ok")

    async def fetch(self, url: str, query: Optional[str] = None) -> Document:
        kind, ident = _extract_academic_id(url)
        if not kind or not ident:
            raise ValueError(f"not_academic_url:{url[:60]}")
        timeout = httpx.Timeout(min(10.0, self.cfg.fetch_timeout_s), read=self.cfg.fetch_timeout_s)
        async with httpx.AsyncClient(
            timeout=timeout,
            follow_redirects=True,
            headers={"User-Agent": _USER_AGENT},
            verify=self._ssl_ctx(),
        ) as client:
            if kind == "pubmed":
                return await self._fetch_pubmed(client, ident, url)
            if kind == "doi":
                return await self._fetch_doi(client, ident, url)
            return await self._fetch_arxiv(client, ident, url)


async def search_academic(query: str, *, max_results: int = 5, timeout_s: float = 15.0) -> SearchBatch:
    """独立按需学术搜索：并行查询 Europe PMC 与 arXiv（免费、无 Key、不混入默认 search_batch）。"""
    t0 = time.perf_counter()
    clean_q = (query or "").strip()
    if not clean_q:
        return SearchBatch(query="", empty_reason="no_results")
    from .fetch_tool import get_cached_ssl_context

    per = max(1, min(max_results, 6))
    source_counts: dict[str, int] = {}
    source_errors: dict[str, str] = {}
    results: list[SearchResult] = []
    timeout = httpx.Timeout(min(8.0, timeout_s), read=timeout_s)

    async def _query_europepmc(client: httpx.AsyncClient) -> list[SearchResult]:
        url = (
            "https://www.ebi.ac.uk/europepmc/webservices/rest/search"
            f"?query={quote(clean_q)}&format=json&resultType=core&pageSize={per}"
        )
        obs.record("provider", name="academic")
        resp = await client.get(url)
        resp.raise_for_status()
        rows = (((resp.json() or {}).get("resultList") or {}).get("result") or [])
        out: list[SearchResult] = []
        for rec in rows:
            title = str(rec.get("title") or "").strip()
            doi = str(rec.get("doi") or "").strip()
            pmcid = str(rec.get("pmcid") or "").strip()
            pmid = str(rec.get("pmid") or "").strip()
            link = (
                f"https://pmc.ncbi.nlm.nih.gov/articles/{pmcid}/"
                if pmcid
                else (f"https://doi.org/{doi}" if doi else (f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/" if pmid else ""))
            )
            if not link or not title:
                continue
            abstract = _strip_xml_text(str(rec.get("abstractText") or ""))
            meta = " · ".join(x for x in (str(rec.get("journalTitle") or "").strip(), str(rec.get("pubYear") or "").strip(), f"DOI:{doi}" if doi else "") if x)
            snip = f"{meta}\n{abstract}".strip() if meta else abstract
            out.append(SearchResult(title=title, url=link, snippet=snip, source="europepmc"))
        return out

    async def _query_arxiv(client: httpx.AsyncClient) -> list[SearchResult]:
        url = f"https://export.arxiv.org/api/query?search_query=all:{quote(clean_q)}&start=0&max_results={min(per, 3)}"
        obs.record("provider", name="academic")
        resp = await client.get(url)
        resp.raise_for_status()
        out: list[SearchResult] = []
        for it in _parse_arxiv_atom(resp.text):
            snip = f"{it['authors']} ({it['published']})\n{it['summary']}".strip()
            out.append(SearchResult(title=it["title"], url=it["url"], snippet=snip, source="arxiv"))
        return out

    async with httpx.AsyncClient(
        timeout=timeout,
        follow_redirects=True,
        headers={"User-Agent": _USER_AGENT},
        verify=get_cached_ssl_context(),
    ) as client:
        raw = await asyncio.gather(_query_europepmc(client), _query_arxiv(client), return_exceptions=True)

    if obs.enabled():
        obs.record("sources", query=clean_q, names=["europepmc", "arxiv"],
                   rows=[[] if isinstance(r, Exception) else [x.model_dump() for x in r] for r in raw],
                   errors=[name for name, r in zip(("europepmc", "arxiv"), raw) if isinstance(r, Exception)])
    for src, res in zip(("europepmc", "arxiv"), raw):
        if isinstance(res, Exception):
            source_errors[src] = f"{type(res).__name__}: {str(res)[:140]}"
            source_counts[src] = 0
        else:
            source_counts[src] = len(res)
            results.extend(res)

    seen: set[str] = set()
    deduped: list[SearchResult] = []
    for r in results:
        key = r.url.rstrip("/").lower()
        if key not in seen:
            seen.add(key)
            deduped.append(r)

    if deduped:
        empty_reason = "ok"
    elif len(source_errors) == 2:
        empty_reason = "all_sources_failed"
    elif source_errors:
        empty_reason = "partial_failure_empty"
    else:
        empty_reason = "no_results"
    return SearchBatch(
        query=clean_q,
        results=deduped[: max_results * 2],
        source_counts=source_counts,
        source_errors=source_errors,
        empty_reason=empty_reason,
        elapsed_ms=int((time.perf_counter() - t0) * 1000),
    )
