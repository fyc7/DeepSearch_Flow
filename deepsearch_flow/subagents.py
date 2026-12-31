# -*- coding: utf-8 -*-
"""专职子代理与阶梯式猜测核验器（v0.6.6 · B 组）：
- 第 1~2 次尝试走轻量级快查（单次 execute_search_pipeline + 1 次 flash 裁决），快且省预算
- 仅当“前序无网络/源报错”且进入最后一次（attempts == max_attempts）仍未决时，自动升档为深度 `verifier` 子代理
- 保持：不计入 subagent_runs、不占 SubagentLimit 并发配额（单独受单轮 ≤2 条控制）
- 保留：v0.5.0 严格反证删除门槛 / rewrite_queries / 3 次 stale / rejected_clues + v0.6.1 部分落口 deferred 唤起
"""
from __future__ import annotations

from . import observations as obs

import asyncio
import hashlib
import json
import re
import time
from typing import Any, Callable, Literal, Optional

from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage
from langchain_core.tools import tool

from .config import FlowConfig, extract_token_usage, is_content_filtered
from .events import TraceEmitter
from .middlewares import BudgetGuard, repair_dangling_tool_calls, strip_task_tool
from .schemas import CitationRecord, CompressedEvidence, Document, HypothesisItem, ResearchBrief, SearchBatch, SubagentResult
from .skills import SkillRegistry
from .tools.academic import search_academic
from .tools.citations import CitationRegistry
from .tools.compress import compress_document
from .tools.fetch_tool import HybridFetcher, JinaReaderFetcher, SimpleFetcher, select_passages
from .tools.rerank import rerank_search_results
from .tools.search_tool import MultiSourceSearcher
from .workspace import RunWorkspace

EXPLORER_SYSTEM = """你是宽搜子代理 `explorer`（隔离运行，不可再派生子代理）。
1. 仅按已证实约束构造多样查询（并用中英文/正式名/旧译名/同义词），勿绑死未证实猜测；主动避开 `avoid_scope`。
2. `source_errors`/0 条时换词重试，勿误判不存在；列出全部合理候选，实证别名完整记入 `aliases`。
3. 默认用 `web_search`，仅学术论文/DOI/预印本用 `academic_search`；遇阻调 `load_skill("deep_search")`。
只输出合法 JSON：
{"summary": "实证结论 [C#]", "candidates": [], "aliases": {}, "citation_ids": ["C1"]}"""

VERIFY_CORE_RULES = """裁决规则：
- `supported`：原文 `[C#]` 直接证实（核对领域/主体/年代，勿混同名实体；缺证不得判 supported）。
- `rejected`：仅原文直接反驳时允许（须设 `conflict_confirmed: true`、填反证 `[C#]` 与 `rejected_pattern`；没找到≠反证）。
- `insufficient`：其余情况（含源报错/覆盖不足）。“尚无已知证据”类陈述须记下已查查询词与有效来源数，标注“经定向检索未见阳性证据”及边界；复合猜测仅部分证实时拆填 `confirmed_subclaim`（落袋 verified）/ `remaining_subclaim`（暂放 deferred 待唤起）；给 1～2 条 `rewrite_queries`。"""

VERIFIER_SYSTEM = """你是独立核验子代理 `verifier`（隔离运行，不可再派生子代理）。
逐条对照原题硬约束：字面不合时先反查别名；默认用 `web_search`，仅学术论文/DOI/预印本用 `academic_search`；必要时 `load_skill("verify_entity")`。
""" + VERIFY_CORE_RULES + """
只输出合法 JSON：
{"verdict": "supported|rejected|insufficient", "conflict_confirmed": false, "rejected_pattern": "", "confirmed_subclaim": "", "remaining_subclaim": "", "summary": "逐条依据 [C#]", "candidates": [], "aliases": {}, "citation_ids": ["C1"], "rewrite_queries": []}"""


def _parse_json_dict(text: str) -> Optional[dict]:
    cleaned = (text or "").strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        obj = json.loads(cleaned)
        return obj if isinstance(obj, dict) else None
    except Exception:
        pass
    m = re.search(r"\{.*\}", cleaned, flags=re.DOTALL)
    if not m:
        return None
    try:
        obj = json.loads(m.group(0))
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def _query_dedup_key(query: str) -> str:
    tokens = sorted({t for t in re.findall(r"[a-z0-9\u4e00-\u9fff]+", (query or "").casefold()) if t})
    return " ".join(tokens)


def _query_semantic_key(query: str) -> str:
    """查重键：仅去引号/标点与 AND/OR 布尔连词并排序（保留 paper 等实义词防误伤）。"""
    tokens = sorted(
        {
            t
            for t in re.findall(r"[a-z0-9\u4e00-\u9fff]+", (query or "").casefold())
            if t and t not in ("and", "or")
        }
    )
    return " ".join(tokens)


def _cache_doc(url_cache: Optional[dict[str, Document]], nu: str, doc: Document) -> None:
    if url_cache is None or not nu:
        return
    prev = url_cache.get(nu)
    if prev is None:
        url_cache[nu] = doc
        return
    prev_q = prev.quality or "ok"
    new_q = doc.quality or "ok"
    # 只允许低质量 → 高质量升级，绝不用失败摘要覆盖已抓到的正文
    if new_q == "ok" and prev_q != "ok":
        url_cache[nu] = doc
    elif new_q == "snippet_only" and (prev_q == "empty_body" or prev_q.startswith("short_shell")):
        url_cache[nu] = doc
    elif new_q == "snippet_only" and prev_q == "snippet_only" and len(doc.content or "") > len(prev.content or "") + 40:
        url_cache[nu] = doc


def _objective_key(obj: str) -> str:
    return re.sub(r"\s+", " ", (obj or "").strip().lower())


def _doc_sig(doc: Document) -> str:
    digest = hashlib.sha1((doc.content or "").encode("utf-8")).hexdigest()[:16]
    return f"{doc.quality or 'ok'}|{digest}"


async def execute_search_pipeline(
    *,
    query: str,
    objective: str,
    question: str,
    agent_label: str,
    parent_span_id: str,
    cfg: FlowConfig,
    searcher: MultiSourceSearcher,
    fetcher: HybridFetcher | SimpleFetcher | JinaReaderFetcher,
    flash_llm: Any,
    citations: CitationRegistry,
    workspace: RunWorkspace,
    emitter: TraceEmitter,
    token_sink: Callable[[dict[str, int]], None],
    budget: BudgetGuard,
    seen_urls: set[str],
    source_errors_acc: dict[str, str],
    dead_urls: Optional[set[tuple[str, str]]] = None,
    url_cache: Optional[dict[str, Document]] = None,
    compress_cache: Optional[dict[tuple[str, str, str], CompressedEvidence]] = None,
    batch_override: Optional[SearchBatch] = None,
    source_tag: str = "",
    reranker: Optional[Callable] = None,
) -> tuple[str, list[str], dict[str, list[str]]]:
    """原子检索流水线：多源搜索(快照+报错透传) → 快模型重排 → 并发抓取 → 压缩提别名与引文 → 登记引用。"""
    t0 = time.perf_counter()
    span_id = f"{parent_span_id}_q_{budget.tool_calls}"
    batch: SearchBatch = (
        batch_override
        if batch_override is not None
        else await searcher.search_batch(query, workspace=workspace, use_cache=True)
    )
    for k, v in batch.source_errors.items():
        source_errors_acc[f"{query[:32]}::{k}"] = v

    prefix = f"[{source_tag}] " if source_tag else ""
    emitter.emit(
        "search_batch",
        span_id=f"{span_id}_search",
        parent_id=parent_span_id,
        agent=agent_label,
        title=f"{prefix}搜索: {query}" + (" [缓存]" if batch.from_cache else ""),
        status="warn" if batch.source_errors else ("ok" if batch.results else "empty"),
        elapsed_ms=batch.elapsed_ms,
        data={
            "query": query,
            "result_count": len(batch.results),
            "source_counts": batch.source_counts,
            "source_errors": batch.source_errors,
            "empty_reason": batch.empty_reason,
            "from_cache": batch.from_cache,
            "academic_only": source_tag == "学术",
        },
    )

    if not batch.results:
        obs.search(batch, objective, parent_span_id)
        payload: dict[str, Any] = {"query": query, "empty_reason": batch.empty_reason, "evidence": []}
        if batch.source_errors:
            payload["source_errors"] = batch.source_errors
        return json.dumps(payload, ensure_ascii=False), [], {}

    q_key = _query_dedup_key(query)
    candidates = batch.results
    skipped_dead = 0
    if dead_urls is not None and q_key:
        kept_candidates = []
        for r in candidates:
            nu = MultiSourceSearcher._normalize_url(r.url)
            if nu and (q_key, nu) in dead_urls:
                skipped_dead += 1
                continue
            kept_candidates.append(r)
        candidates = kept_candidates

    if not candidates:
        obs.search(batch, objective, parent_span_id)
        payload = {
            "query": query,
            "note": f"本查询命中的 {skipped_dead} 条 URL 在本轮运行前序已全文核查判定无关，已零成本跳过",
            "skipped_dead": skipped_dead,
            "evidence": [],
        }
        return json.dumps(payload, ensure_ascii=False), [], {}

    t_rr = time.perf_counter()
    ranked = await (reranker or rerank_search_results)(
        flash_llm,
        question=question,
        objective=objective,
        query=query,
        results=candidates,
        top_k=cfg.retrieval.rerank_topk,
        token_sink=token_sink,
    )
    emitter.emit(
        "rerank",
        span_id=f"{span_id}_rerank",
        parent_id=parent_span_id,
        agent=agent_label,
        title=f"重排: {sum(1 for x in ranked if x.kept)}/{len(ranked)} 页通过抓取阈值" + (f"（跳过 {skipped_dead} 已知无关）" if skipped_dead else ""),
        status="ok",
        elapsed_ms=int((time.perf_counter() - t_rr) * 1000),
        data={
            "query": query,
            "objective": objective,
            "skipped_dead": skipped_dead,
            "ranked": [{**r.model_dump(), "snippet": (r.snippet or "")[:550]} for r in ranked],
        },
    )

    to_fetch = []
    for item in ranked:
        if not item.kept:
            continue
        norm = MultiSourceSearcher._normalize_url(item.url)
        if norm and norm in seen_urls:
            continue
        if norm:
            seen_urls.add(norm)
        to_fetch.append(item)

    obs.search(batch, objective, parent_span_id, ranked, to_fetch, candidates)
    if not to_fetch:
        payload = {
            "query": query,
            "note": "重排后的候选 URL 在当前隔间已抓取过",
            "ranked_top": [r.model_dump() for r in ranked[:3]],
            "evidence": [],
        }
        return json.dumps(payload, ensure_ascii=False), [], {}

    async def _fetch_and_compress(item):
        tf = time.perf_counter()
        nu = MultiSourceSearcher._normalize_url(item.url)
        snip = (getattr(item, "snippet", "") or "").strip()
        cached_doc = url_cache.get(nu) if (url_cache is not None and nu) else None
        doc = None
        fetch_err = ""
        if cached_doc is not None:
            cq = cached_doc.quality or "ok"
            if cq == "ok":
                doc = cached_doc
                emitter.emit(
                    "fetch",
                    span_id=f"{span_id}_f_{abs(hash(item.url)) % 9999}",
                    parent_id=parent_span_id,
                    agent=agent_label,
                    title=f"命中缓存(0ms): {item.title[:34] or item.url[:34]}",
                    status="ok",
                    elapsed_ms=0,
                    data={"url": item.url, "fetcher": f"cache:{cached_doc.fetcher}", "quality": cq, "chars": len(doc.content or ""), "cached": True},
                )
            elif cq == "snippet_only" and len(snip) <= len(cached_doc.content or "") + 40:
                emitter.emit(
                    "fetch",
                    span_id=f"{span_id}_f_{abs(hash(item.url)) % 9999}",
                    parent_id=parent_span_id,
                    agent=agent_label,
                    title=f"跳过重复付费墙/失败页: {item.title[:30] or item.url[:30]}",
                    status="muted",
                    elapsed_ms=0,
                    data={"url": item.url, "fetcher": "cache:snippet_only", "quality": cq, "cached": True, "skipped_repeat_snippet": True},
                )
                return None
            elif cq == "empty_body" or cq.startswith("short_shell"):
                emitter.emit(
                    "fetch",
                    span_id=f"{span_id}_f_{abs(hash(item.url)) % 9999}",
                    parent_id=parent_span_id,
                    agent=agent_label,
                    title=f"跳过已知空壳页: {item.title[:32] or item.url[:32]}",
                    status="muted",
                    elapsed_ms=0,
                    data={"url": item.url, "fetcher": "cache:empty", "quality": cq, "cached": True, "skipped_empty": True},
                )
                return None

        if doc is None:
            n_fetchers = len(fetcher.fetchers) if hasattr(fetcher, "fetchers") else 1
            outer_timeout = cfg.retrieval.fetch_timeout_s * max(1, min(n_fetchers, 2)) + 5.0
            try:
                doc = await asyncio.wait_for(
                    fetcher.fetch(item.url, query=None),
                    timeout=outer_timeout,
                )
            except Exception as exc:
                detail = str(exc).strip()[:200]
                fetch_err = (
                    f"TimeoutError: 抓取超时 (>{int(outer_timeout)}s)"
                    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)) and not detail
                    else f"{type(exc).__name__}: {detail}"
                )
                if len(snip) >= 24:
                    doc = Document(
                        url=item.url,
                        title=item.title,
                        content=f"[搜索摘要保底，正文抓取失败]\n{snip}",
                        fetcher="snippet_fallback",
                        quality="snippet_only",
                    )
                    _cache_doc(url_cache, nu, doc)
                else:
                    _cache_doc(url_cache, nu, Document(url=item.url, title=item.title, content="", fetcher="failed", quality="empty_body"))
                emitter.emit(
                    "fetch",
                    span_id=f"{span_id}_f_{abs(hash(item.url)) % 9999}",
                    parent_id=parent_span_id,
                    agent=agent_label,
                    title=f"抓取{'降级摘要' if doc else '失败'}: {item.title[:34] or item.url[:34]}",
                    status="warn",
                    elapsed_ms=int((time.perf_counter() - tf) * 1000),
                    data={"url": item.url, "error": fetch_err, "snippet_fallback": doc is not None},
                )
                if doc is None:
                    return None
            else:
                orig_q = doc.quality or "ok"
                if orig_q == "empty_body" or orig_q.startswith("short_shell"):
                    # 结构②：空壳页绝不送 Flash 白压缩，有足够搜索摘要则降级保底，否则跳过
                    if len(snip) >= 24:
                        doc = Document(
                            url=item.url,
                            title=item.title,
                            content=f"[搜索摘要保底，网页为空壳/{orig_q}]\n{snip}",
                            fetcher=f"{doc.fetcher}+snippet_fallback",
                            quality="snippet_only",
                        )
                        _cache_doc(url_cache, nu, doc)
                        emitter.emit(
                            "fetch",
                            span_id=f"{span_id}_f_{abs(hash(item.url)) % 9999}",
                            parent_id=parent_span_id,
                            agent=agent_label,
                            title=f"空壳改摘要保底: {item.title[:32] or item.url[:32]}",
                            status="warn",
                            elapsed_ms=int((time.perf_counter() - tf) * 1000),
                            data={"url": item.url, "fetcher": doc.fetcher, "quality": "snippet_only", "orig_quality": orig_q, "snippet_fallback": True},
                        )
                    else:
                        _cache_doc(url_cache, nu, doc)
                        emitter.emit(
                            "fetch",
                            span_id=f"{span_id}_f_{abs(hash(item.url)) % 9999}",
                            parent_id=parent_span_id,
                            agent=agent_label,
                            title=f"跳过空壳页(无摘要): {item.title[:30] or item.url[:30]}",
                            status="warn",
                            elapsed_ms=int((time.perf_counter() - tf) * 1000),
                            data={"url": item.url, "fetcher": doc.fetcher, "quality": orig_q, "skipped_empty": True, "snippet_fallback": False},
                        )
                        return None
                else:
                    _cache_doc(url_cache, nu, doc)
                    q_ok = orig_q == "ok"
                    emitter.emit(
                        "fetch",
                        span_id=f"{span_id}_f_{abs(hash(item.url)) % 9999}",
                        parent_id=parent_span_id,
                        agent=agent_label,
                        title=f"抓取{'成功' if q_ok else '低质'}: {item.title[:34] or item.url[:34]}",
                        status="ok" if q_ok else "warn",
                        elapsed_ms=int((time.perf_counter() - tf) * 1000),
                        data={
                            "url": item.url,
                            "fetcher": doc.fetcher,
                            "quality": doc.quality,
                            "chars": len(doc.content or ""),
                            "snippet_fallback": False,
                        },
                    )

        # 首次抓取和命中缓存都从全文选段。压缩缓存只复用本次目标下相同选段的证据。
        source_ref = obs.source(doc.content)
        source_chars = len(doc.content)
        doc = await asyncio.to_thread(select_passages, doc, f"{objective} {query}", cfg.retrieval)
        ckey = (nu, _objective_key(objective), _doc_sig(doc))
        compressed_from_cache = False
        if compress_cache is not None and ckey[0] and ckey in compress_cache:
            ev = compress_cache[ckey]
            compressed_from_cache = True
        else:
            obs.compress_input.set(None)
            ev = await compress_document(
                flash_llm,
                question=question,
                objective=objective,
                doc=doc,
                max_doc_chars=cfg.retrieval.compress_max_doc_chars,
                token_sink=token_sink,
            )
            if compress_cache is not None and ckey[0]:
                compress_cache[ckey] = ev
            if obs.enabled():
                ev._model_text = obs.compress_input.get() or ""
        registered_cids: list[str] = []
        if ev.relevant:
            quotes = ev.quotes or (ev.bullets[:2] if ev.bullets else [])
            for q_txt in quotes[:2]:
                rec: CitationRecord = citations.add(
                    url=ev.url,
                    title=ev.title or item.title,
                    quote=q_txt,
                    claim_hint=objective,
                    source_agent=agent_label,
                    verified=(agent_label.startswith("verifier") or agent_label.startswith("hyp:")),
                    fetcher=doc.fetcher,
                    quality=doc.quality,
                )
                registered_cids.append(rec.id)
        if not ev.relevant and dead_urls is not None and q_key and doc.quality != "snippet_only":
            nu = MultiSourceSearcher._normalize_url(item.url)
            if nu:
                dead_urls.add((q_key, nu))
        if obs.enabled():
            obs.record("page", parent=parent_span_id, url=item.url, objective=objective, query=query,
                       source=source_ref, quality=doc.quality, selected=obs.page_input(source_ref, doc.content),
                       model_input=ev._model_text, compressed=ev.model_dump(), citations=registered_cids,
                       delivered=dict(bullets=ev.bullets, quotes=ev.quotes, aliases=ev.aliases) if ev.relevant else {})
        emitter.emit(
            "fetch_compress",
            span_id=f"{span_id}_fc_{abs(hash(item.url)) % 9999}",
            parent_id=parent_span_id,
            agent=agent_label,
            title=f"{'提取有效' if ev.relevant else '判定无关'}: {(ev.title or item.title)[:34]}",
            status="ok" if ev.relevant else "muted",
            elapsed_ms=int((time.perf_counter() - tf) * 1000),
            data={
                "url": ev.url,
                "fetcher": doc.fetcher,
                "quality": doc.quality,
                "relevant": ev.relevant,
                "source_chars": source_chars,
                "input_chars": len(doc.content),
                "compressed_from_cache": compressed_from_cache,
                "bullets": ev.bullets,
                "aliases": ev.aliases,
                "quotes": ev.quotes,
                "citation_ids": registered_cids,
            },
        )
        return (ev, registered_cids, doc.fetcher, doc.quality)

    raw_items = await asyncio.gather(*(_fetch_and_compress(it) for it in to_fetch), return_exceptions=True)
    evidences_out = []
    cids_all: list[str] = []
    aliases_acc: dict[str, list[str]] = {}
    for row in raw_items:
        if not row or isinstance(row, Exception):
            continue
        ev, cids, doc_fetcher, doc_quality = row
        if not ev.relevant:
            continue
        cids_all.extend(cids)
        if ev.aliases:
            aliases_acc.setdefault("extracted", [])
            for a in ev.aliases:
                if a not in aliases_acc["extracted"]:
                    aliases_acc["extracted"].append(a)
        evidences_out.append(
            {
                "citation_ids": cids,
                "title": ev.title,
                "url": ev.url,
                "fetcher": doc_fetcher,
                "quality": doc_quality,
                "bullets": ev.bullets,
                "aliases": ev.aliases,
                "quotes": ev.quotes,
            }
        )

    # 结构③：精简回传给子代理大模型的回执（Trace 日志仍完整记录耗时与来源数）
    payload: dict[str, Any] = {"evidence": evidences_out}
    if batch.empty_reason != "ok":
        payload["empty_reason"] = batch.empty_reason
    if batch.source_errors:
        payload["source_errors"] = batch.source_errors
    return json.dumps(payload, ensure_ascii=False), cids_all, aliases_acc


async def run_subagent(
    *,
    task_id: str,
    agent_type: Literal["explorer", "verifier"],
    instruction: str,
    context_mode: Literal["isolated", "snapshot"],
    focus_entity: str,
    question: str,
    brief: ResearchBrief,
    snapshot_summary: str,
    known_aliases: dict[str, list[str]],
    cfg: FlowConfig,
    flash_llm: Any,
    searcher: MultiSourceSearcher,
    fetcher: HybridFetcher | SimpleFetcher | JinaReaderFetcher,
    skills: SkillRegistry,
    citations: CitationRegistry,
    workspace: RunWorkspace,
    emitter: TraceEmitter,
    budget: BudgetGuard,
    token_sink: Callable[[dict[str, int]], None],
    rejected_clues: Optional[list[dict[str, Any]]] = None,
    avoid_scope: Optional[list[str]] = None,
    agent_label_override: str = "",
    cancel_event: Optional[asyncio.Event] = None,
    dead_urls: Optional[set[tuple[str, str]]] = None,
    url_cache: Optional[dict[str, Document]] = None,
    compress_cache: Optional[dict[tuple[str, str, str], CompressedEvidence]] = None,
    seen_queries: Optional[set[str]] = None,
) -> tuple[SubagentResult, dict[str, Any]]:
    """在独立隔间运行 explorer 或 verifier 子代理，强制超时隔离并禁止递归派生。
    返回 (SubagentResult, extra_meta)，extra_meta 含 conflict_confirmed / rejected_pattern / rewrite_queries。
    """
    t0 = time.perf_counter()
    agent_label = agent_label_override or f"{agent_type}:{task_id}"
    span_id = f"sub_{task_id}"
    is_hyp_mode = agent_label.startswith("hyp:")
    if not is_hyp_mode:
        emitter.emit(
            "subagent_start",
            span_id=span_id,
            parent_id="lead",
            agent=agent_label,
            title=f"启动 {agent_type} ({context_mode}): {instruction[:48]}",
            status="running",
            data={
                "task_id": task_id,
                "agent_type": agent_type,
                "context_mode": context_mode,
                "focus_entity": focus_entity,
                "instruction": instruction,
                "avoid_scope": avoid_scope or [],
            },
        )

    local_tokens = 0
    local_tool_calls = 0
    dup_rejects = 0
    executed_queries: list[str] = []
    if agent_type == "explorer":
        search_cap = max(1, min(int(cfg.guardrails.max_searches_per_explorer), int(cfg.guardrails.max_searches_per_subagent)))
    else:
        search_cap = max(1, int(cfg.guardrails.max_searches_per_subagent))
    seen_urls: set[str] = set()
    cids_seen: list[str] = []
    aliases_seen: dict[str, list[str]] = {}
    source_errors_acc: dict[str, str] = {}
    transcript_log: list[dict[str, Any]] = []
    extra_meta: dict[str, Any] = {
        "conflict_confirmed": False,
        "rejected_pattern": "",
        "rewrite_queries": [],
        "confirmed_subclaim": "",
        "remaining_subclaim": "",
    }

    def _local_sink(usage: dict[str, int]) -> None:
        nonlocal local_tokens
        local_tokens += int(usage.get("total_tokens") or 0)
        token_sink(usage)

    @tool("web_search")
    async def web_search_tool(query: str, objective: str = "") -> str:
        """执行多源网络搜索 → 快模型重排 → 并发抓取 → 提取事实、别名与引用 ID。"""
        nonlocal local_tool_calls, dup_rejects
        if local_tool_calls >= search_cap:
            return json.dumps(
                {
                    "error": f"subagent_search_cap_reached:{local_tool_calls}/{search_cap}",
                    "note": "本隔间已达单次搜索上限，请立即停止调用搜索工具，仅基于已获证据输出最终 JSON 交给 Lead/Mentor 复盘。",
                },
                ensure_ascii=False,
            )
        q_sem = _query_semantic_key(query)
        if seen_queries is not None and q_sem and q_sem in seen_queries:
            dup_rejects += 1
            if dup_rejects > 2:
                return json.dumps(
                    {"duplicate_query": True, "note": "已连续多次重复搜旧词，请立即停止搜索，直接基于已有证据输出最终 JSON。"},
                    ensure_ascii=False,
                )
            return json.dumps(
                {"duplicate_query": True, "note": "这组查询词在本道题里已经搜过（仅引号/标点/AND/OR/词序不同），请换新实体、属性或语言重试。"},
                ensure_ascii=False,
            )
        ok, reason = budget.check()
        if not ok:
            return json.dumps({"error": f"budget_exhausted:{reason}"}, ensure_ascii=False)
        if seen_queries is not None and q_sem:
            seen_queries.add(q_sem)
        budget.consume_tools(1)
        local_tool_calls += 1
        executed_queries.append(str(query or "").strip())
        text, cids, als = await execute_search_pipeline(
            query=query,
            objective=objective or instruction,
            question=question,
            agent_label=agent_label,
            parent_span_id=span_id,
            cfg=cfg,
            searcher=searcher,
            fetcher=fetcher,
            flash_llm=flash_llm,
            citations=citations,
            workspace=workspace,
            emitter=emitter,
            token_sink=_local_sink,
            budget=budget,
            seen_urls=seen_urls,
            source_errors_acc=source_errors_acc,
            dead_urls=dead_urls,
            url_cache=url_cache,
            compress_cache=compress_cache,
        )
        for cid in cids:
            if cid not in cids_seen:
                cids_seen.append(cid)
        for k, vals in als.items():
            dst = aliases_seen.setdefault(k, [])
            for v in vals:
                if v not in dst:
                    dst.append(v)
        return text

    @tool("academic_search")
    async def academic_search_tool(query: str, objective: str = "") -> str:
        """仅在需要学术论文、实验文献、DOI 或预印本时按需调用（检索 Europe PMC + arXiv 官方免费接口）。"""
        nonlocal local_tool_calls, dup_rejects
        if local_tool_calls >= search_cap:
            return json.dumps(
                {
                    "error": f"subagent_search_cap_reached:{local_tool_calls}/{search_cap}",
                    "note": "本隔间已达单次搜索上限，请立即停止调用搜索工具，仅基于已获证据输出最终 JSON 交给 Lead/Mentor 复盘。",
                },
                ensure_ascii=False,
            )
        q_sem = _query_semantic_key(query)
        acad_key = f"acad::{q_sem}" if q_sem else ""
        if seen_queries is not None and acad_key and acad_key in seen_queries:
            dup_rejects += 1
            return json.dumps(
                {"duplicate_query": True, "note": "这组学术查询词在本道题里已经搜过，请换新关键词或作者名。"},
                ensure_ascii=False,
            )
        ok, reason = budget.check()
        if not ok:
            return json.dumps({"error": f"budget_exhausted:{reason}"}, ensure_ascii=False)
        if seen_queries is not None and acad_key:
            seen_queries.add(acad_key)
        budget.consume_tools(1)
        local_tool_calls += 1
        executed_queries.append(str(query or "").strip())
        acad_batch = await search_academic(
            query,
            max_results=cfg.retrieval.per_source_results,
            timeout_s=min(15.0, cfg.retrieval.search_timeout_s),
        )
        text, cids, als = await execute_search_pipeline(
            query=query,
            objective=objective or instruction,
            question=question,
            agent_label=agent_label,
            parent_span_id=span_id,
            cfg=cfg,
            searcher=searcher,
            fetcher=fetcher,
            flash_llm=flash_llm,
            citations=citations,
            workspace=workspace,
            emitter=emitter,
            token_sink=_local_sink,
            budget=budget,
            seen_urls=seen_urls,
            source_errors_acc=source_errors_acc,
            dead_urls=dead_urls,
            url_cache=url_cache,
            compress_cache=compress_cache,
            batch_override=acad_batch,
            source_tag="学术",
        )
        for cid in cids:
            if cid not in cids_seen:
                cids_seen.append(cid)
        for k, vals in als.items():
            dst = aliases_seen.setdefault(k, [])
            for v in vals:
                if v not in dst:
                    dst.append(v)
        return text

    @tool("load_skill")
    def load_skill_tool(name: str) -> str:
        """按需展开 SKILL.md 策略正文（可选：deep_search / verify_entity）。"""
        content = skills.load_skill(name)
        emitter.emit(
            "skill_load",
            span_id=f"{span_id}_skill_{name}",
            parent_id=span_id,
            agent=agent_label,
            title=f"按需加载 SKILL: {name}",
            status="ok" if content else "warn",
            data={"skill": name, "loaded": bool(content)},
        )
        return content or f"未找到技能：{name}"

    worker_tools = strip_task_tool([web_search_tool, academic_search_tool, load_skill_tool])
    llm_with_tools = flash_llm.bind_tools(worker_tools)
    tool_map = {t.name: t for t in worker_tools}

    sys_base = EXPLORER_SYSTEM if agent_type == "explorer" else VERIFIER_SYSTEM
    sys_prompt = f"{sys_base}\n\n{skills.render_index_prompt()}"

    verified_hyps = [
        f"- [{h.id}] {h.claim} ({','.join(h.citation_ids)})"
        for h in brief.hypotheses
        if h.status == "verified" and not h.needs_relevance_check and not h.review_required
    ]
    # v0.8.12 (PC-3): 同题恒定项全部前移以共享跨隔间 Prefix Cache，易变项沉底
    context_lines = [
        f"原始问题：{question}",
        f"硬约束（只读铁律）：{'；'.join(brief.hard_constraints) or '详见原题'}",
    ]
    if brief.target_ref or brief.entities:
        context_lines.append(
            "原题实体槽位与回指："
            + json.dumps({"entities": brief.entities, "target_ref": brief.target_ref}, ensure_ascii=False, sort_keys=True)
        )
    if re.search(r"[\u4e00-\u9fff]", question):
        context_lines.append("【语种平衡提示】：原题包含非英文表述，请勿仅用单一外文连续检索，保留原题语种的并行查询。")
    if verified_hyps:
        context_lines.append("已核实事实（可放心引用）：\n" + "\n".join(verified_hyps))
    if rejected_clues:
        dead_lines = [
            f"- {rc.get('pattern', '')}（原因：{str(rc.get('reason', ''))[:80]}，引用：{','.join(rc.get('citation_ids') or [])}）"
            for rc in rejected_clues[:16]
        ]
        context_lines.append(
            "【已证伪死胡同清单 — 均已有确凿冲突证据，禁止再重复搜索这些组合/方向】：\n" + "\n".join(dead_lines)
        )
    if avoid_scope:
        context_lines.append(
            "【本轮临时避让范围 — 以下猜测本轮已有 verifier 核验，请探索它们之外的盲区/独立约束（≠永久拉黑）】：\n"
            + "\n".join(f"- {a}" for a in avoid_scope)
        )
    if focus_entity:
        context_lines.append(f"重点核验对象：{focus_entity}")
    context_lines.append(f"当前子任务：{instruction}")
    if context_mode == "snapshot":
        if snapshot_summary.strip():
            context_lines.append(f"阶段精简快照（snapshot）：\n{snapshot_summary.strip()}")
        if known_aliases:
            context_lines.append(f"已知实证别名：{json.dumps(known_aliases, ensure_ascii=False, sort_keys=True)}")

    messages: list[Any] = [SystemMessage(content=sys_prompt), HumanMessage(content="\n".join(context_lines))]
    max_turns = 5 if agent_type == "explorer" else 4
    timeout_s = min(cfg.guardrails.subagent_timeout_s, budget.remaining_seconds())

    async def _loop() -> SubagentResult:
        nonlocal messages
        final_text = ""
        ended_with_tools = False
        for turn in range(1, max_turns + 1):
            if cancel_event is not None and cancel_event.is_set():
                raise asyncio.CancelledError("user_stopped")
            ok, reason = budget.check()
            if not ok:
                return SubagentResult(
                    task_id=task_id,
                    agent_type=agent_type,
                    instruction=instruction,
                    context_mode=context_mode,
                    status="budget_blocked",
                    summary=f"总预算触发熔断：{reason}",
                    citation_ids=cids_seen,
                    source_errors=source_errors_acc,
                    tool_calls=local_tool_calls,
                    executed_queries=list(executed_queries),
                    tokens=local_tokens,
                    elapsed_ms=int((time.perf_counter() - t0) * 1000),
                )

            messages, _ = repair_dangling_tool_calls(
                messages, emitter=emitter, agent=agent_label, parent_id=span_id
            )
            resp = await llm_with_tools.ainvoke(messages)
            _local_sink(extract_token_usage(resp))
            if is_content_filtered(resp):
                transcript_log.append({"turn": turn, "content_filter": True})
                return SubagentResult(
                    task_id=task_id,
                    agent_type=agent_type,
                    instruction=instruction,
                    context_mode=context_mode,
                    status="error",
                    summary="模型服务端触发 content_filter（输出被清空）",
                    citation_ids=cids_seen,
                    source_errors={**source_errors_acc, "content_filter": "finish_reason=content_filter"},
                    tool_calls=local_tool_calls,
                    executed_queries=list(executed_queries),
                    tokens=local_tokens,
                    elapsed_ms=int((time.perf_counter() - t0) * 1000),
                    error="CONTENT_FILTERED",
                )
            messages.append(resp)
            final_text = str(getattr(resp, "content", "") or "").strip()
            tcs = getattr(resp, "tool_calls", None) or []
            transcript_log.append(
                {
                    "turn": turn,
                    "content": final_text[:1200],
                    "tool_calls": [{"name": tc.get("name"), "args": tc.get("args")} for tc in tcs],
                }
            )
            if not tcs:
                ended_with_tools = False
                break

            ended_with_tools = True
            for tc in tcs:
                name = str(tc.get("name") or "")
                tc_id = str(tc.get("id") or f"{task_id}_{turn}_{name}")
                args = tc.get("args") or {}
                if name not in tool_map:
                    messages.append(
                        ToolMessage(
                            tool_call_id=tc_id,
                            name=name,
                            content=f"[middleware:SubagentLimit] 工具 `{name}` 在子代理隔间内不可用（禁止递归派生或未知工具）。",
                        )
                    )
                    continue
                try:
                    out = await tool_map[name].ainvoke(args)
                except Exception as exc:
                    out = json.dumps({"error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False)
                messages.append(ToolMessage(tool_call_id=tc_id, name=name, content=str(out)))
            if local_tool_calls >= search_cap:
                break

        if ended_with_tools or not final_text:
            messages, _ = repair_dangling_tool_calls(
                messages, emitter=emitter, agent=agent_label, parent_id=span_id
            )
            messages.append(
                HumanMessage(
                    content=(
                        "已达到本隔间检索上限。请立即停止调用任何工具，仅基于上面已拿到的真实证据与引用 ID，"
                        "严格输出最终 JSON 对象（不要 markdown 代码块）。"
                    )
                )
            )
            try:
                final_resp = await flash_llm.ainvoke(messages)
                _local_sink(extract_token_usage(final_resp))
                if is_content_filtered(final_resp):
                    transcript_log.append({"turn": max_turns + 1, "forced_summary": True, "content_filter": True})
                    return SubagentResult(
                        task_id=task_id,
                        agent_type=agent_type,
                        instruction=instruction,
                        context_mode=context_mode,
                        status="error",
                        summary="模型服务端触发 content_filter（输出被清空）",
                        citation_ids=cids_seen,
                        source_errors={**source_errors_acc, "content_filter": "finish_reason=content_filter"},
                        tool_calls=local_tool_calls,
                        executed_queries=list(executed_queries),
                        tokens=local_tokens,
                        elapsed_ms=int((time.perf_counter() - t0) * 1000),
                        error="CONTENT_FILTERED",
                    )
                final_text = str(getattr(final_resp, "content", "") or "").strip()
                transcript_log.append({"turn": max_turns + 1, "forced_summary": True, "content": final_text[:1200]})
            except Exception as exc:
                final_text = ""
                transcript_log.append({"turn": max_turns + 1, "forced_summary_error": str(exc)[:160]})

        obj = _parse_json_dict(final_text) or {}
        candidates = [str(c).strip() for c in (obj.get("candidates") or []) if str(c).strip()]
        raw_aliases = obj.get("aliases") or {}
        if isinstance(raw_aliases, dict):
            for k, v in raw_aliases.items():
                vals = [str(x).strip() for x in (v if isinstance(v, list) else [v]) if str(x).strip()]
                if vals:
                    dst = aliases_seen.setdefault(str(k).strip(), [])
                    for item in vals:
                        if item not in dst:
                            dst.append(item)

        extra_meta["conflict_confirmed"] = bool(obj.get("conflict_confirmed", False))
        extra_meta["rejected_pattern"] = str(obj.get("rejected_pattern") or "").strip()[:120]
        extra_meta["rewrite_queries"] = [str(q).strip() for q in (obj.get("rewrite_queries") or []) if str(q).strip()][:3]
        extra_meta["confirmed_subclaim"] = str(obj.get("confirmed_subclaim") or "").strip()[:200]
        extra_meta["remaining_subclaim"] = str(obj.get("remaining_subclaim") or "").strip()[:200]

        verdict = obj.get("verdict")
        if agent_type == "verifier":
            if verdict not in ("supported", "rejected", "insufficient"):
                verdict = "insufficient"
            if verdict == "supported":
                citations.mark_verified([str(x) for x in (obj.get("citation_ids") or cids_seen)])
        else:
            verdict = None

        raw_cids = [str(x).strip() for x in (obj.get("citation_ids") or []) if str(x).strip()]
        merged_cids = list(dict.fromkeys(raw_cids + cids_seen))
        summary = str(obj.get("summary") or final_text[:600]).strip()
        if not summary and merged_cids:
            summary = f"已收集 {len(merged_cids)} 条相关引用（{', '.join(merged_cids[:6])}），待汇总核验。"
        status = "ok" if (summary or candidates or merged_cids) else "no_evidence"
        return SubagentResult(
            task_id=task_id,
            agent_type=agent_type,
            instruction=instruction,
            context_mode=context_mode,
            status=status,
            summary=summary,
            candidates=candidates,
            aliases=aliases_seen,
            verdict=verdict,
            citation_ids=merged_cids,
            source_errors=source_errors_acc,
            tool_calls=local_tool_calls,
            executed_queries=list(executed_queries),
            tokens=local_tokens,
            elapsed_ms=int((time.perf_counter() - t0) * 1000),
        )

    try:
        result = await asyncio.wait_for(_loop(), timeout=timeout_s)
    except asyncio.TimeoutError:
        result = SubagentResult(
            task_id=task_id,
            agent_type=agent_type,
            instruction=instruction,
            context_mode=context_mode,
            status="timed_out",
            summary=f"子代理超时（>{timeout_s:.0f}s），已安全隔离并保留同批其他成果。",
            citation_ids=cids_seen,
            source_errors=source_errors_acc,
            tool_calls=local_tool_calls,
            executed_queries=list(executed_queries),
            tokens=local_tokens,
            elapsed_ms=int((time.perf_counter() - t0) * 1000),
            error="TIMED_OUT",
        )
    except asyncio.CancelledError:
        result = SubagentResult(
            task_id=task_id,
            agent_type=agent_type,
            instruction=instruction,
            context_mode=context_mode,
            status="error",
            summary="用户已停止任务。",
            citation_ids=cids_seen,
            source_errors=source_errors_acc,
            tool_calls=local_tool_calls,
            executed_queries=list(executed_queries),
            tokens=local_tokens,
            elapsed_ms=int((time.perf_counter() - t0) * 1000),
            error="STOPPED",
        )
    except Exception as exc:
        result = SubagentResult(
            task_id=task_id,
            agent_type=agent_type,
            instruction=instruction,
            context_mode=context_mode,
            status="error",
            summary=f"子代理异常：{type(exc).__name__}: {str(exc)[:200]}",
            citation_ids=cids_seen,
            source_errors=source_errors_acc,
            tool_calls=local_tool_calls,
            executed_queries=list(executed_queries),
            tokens=local_tokens,
            elapsed_ms=int((time.perf_counter() - t0) * 1000),
            error=f"{type(exc).__name__}: {exc}",
        )

    workspace.save_subagent_artifact(
        task_id,
        {"result": result.model_dump(), "extra": extra_meta, "transcript": transcript_log},
    )
    if not is_hyp_mode:
        emitter.emit(
            "subagent_end",
            span_id=span_id,
            parent_id="lead",
            agent=agent_label,
            title=f"完成 {agent_type} [{result.status}]" + (f" · {result.verdict}" if result.verdict else ""),
            status="ok" if result.status == "ok" else ("warn" if result.status in ("timed_out", "no_evidence", "budget_blocked") else "error"),
            elapsed_ms=result.elapsed_ms,
            data=result.model_dump(),
        )
    return result, extra_meta


HYPOTHESIS_VERIFY_SYSTEM = (
    "你是轻量猜测核验员，仅依据本轮检索证据裁决原子猜测。\n"
    + VERIFY_CORE_RULES
    + "\n只输出合法 JSON：\n"
    '{"verdict": "supported|rejected|insufficient", "conflict_confirmed": false, "rejected_pattern": "", "confirmed_subclaim": "", "remaining_subclaim": "", "summary": "≤120字依据", "citation_ids": ["C1"], "rewrite_queries": []}'
)

HYPOTHESIS_VERIFY_USER = """原题：{question}
猜测 ({hid})：{claim} | 对应约束：{mapped_constraint} | 次数：{attempts}/{max_attempts}
证据：{evidence_json}"""

HYPOTHESIS_VERIFY_PROMPT = HYPOTHESIS_VERIFY_SYSTEM.replace("{", "{{").replace("}", "}}") + "\n\n" + HYPOTHESIS_VERIFY_USER


async def verify_hypothesis_item(
    *,
    hypothesis: HypothesisItem,
    query: str,
    question: str,
    brief: ResearchBrief,
    snapshot_summary: str,
    known_aliases: dict[str, list[str]],
    cfg: FlowConfig,
    flash_llm: Any,
    searcher: MultiSourceSearcher,
    fetcher: HybridFetcher | SimpleFetcher | JinaReaderFetcher,
    skills: SkillRegistry,
    citations: CitationRegistry,
    workspace: RunWorkspace,
    emitter: TraceEmitter,
    budget: BudgetGuard,
    token_sink: Callable[[dict[str, int]], None],
    rejected_clues: Optional[list[dict[str, Any]]] = None,
    cancel_event: Optional[asyncio.Event] = None,
    dead_urls: Optional[set[tuple[str, str]]] = None,
    url_cache: Optional[dict[str, Document]] = None,
    compress_cache: Optional[dict[tuple[str, str, str], CompressedEvidence]] = None,
    seen_queries: Optional[set[str]] = None,
) -> tuple[HypothesisItem, dict[str, str], dict[str, list[str]], Optional[dict[str, Any]], Optional[dict[str, Any]]]:
    """阶梯式猜测核验（B 组）：前 2 次轻量快查；仅无网络报错仍未决且达最终次时自动升档为深度 verifier。"""
    t0 = time.perf_counter()
    new_attempts = hypothesis.attempts + 1
    task_id = f"hyp_{hypothesis.id}_a{new_attempts}"
    agent_label = f"hyp:{hypothesis.id}"
    hint = (query or hypothesis.suggested_query or hypothesis.claim).strip()
    seen_urls: set[str] = set()
    source_errors_acc: dict[str, str] = {}
    als: dict[str, list[str]] = {}

    should_escalate = (
        bool(cfg.retrieval.hyp_escalate_to_verifier)
        and new_attempts >= hypothesis.max_attempts
        and not hypothesis.retry_priority
    )

    verdict = "insufficient"
    conflict_confirmed = False
    rejected_pattern = ""
    rewrite_queries: list[str] = []
    confirmed_sub = ""
    remaining_sub = ""
    out_cids: list[str] = []
    evidence_note = ""
    mode = "escalated_verifier" if should_escalate else "lightweight_fast_check"
    elapsed_ms_override: Optional[int] = None

    if should_escalate:
        emitter.emit(
            "hypothesis_escalated",
            span_id=f"sub_{task_id}_esc",
            parent_id="lead",
            agent=agent_label,
            title=f"升档深查 {hypothesis.id} [{new_attempts}/{hypothesis.max_attempts}]：前序无源报错未决 → 切入 verifier",
            status="warn",
            data={"hypothesis_id": hypothesis.id, "attempt": new_attempts, "max_attempts": hypothesis.max_attempts, "query": hint},
        )
        instruction = (
            f"请对前序轻量快查未决的猜测 {hypothesis.id} 做最后 1 次深度核验：{hypothesis.claim}\n"
            f"- 对应硬约束：{hypothesis.mapped_constraint or '详见原题'}\n"
            f"- 尝试次数：{new_attempts}/{hypothesis.max_attempts}（阶梯升档 · 深度 verifier）\n"
            + (f"- 建议优先方向/改写：{hint}\n" if hint else "")
            + (f"- 历史改写建议：{' / '.join(hypothesis.rewrite_queries)}\n" if hypothesis.rewrite_queries else "")
            + "请重点尝试反向别名/多源交叉核验。只有原文确凿反驳时才可判 rejected 并设 conflict_confirmed=true；若仍未找到，请判 insufficient 并给出 rewrite_queries。"
        )
        res, extra = await run_subagent(
            task_id=task_id,
            agent_type="verifier",
            instruction=instruction,
            context_mode="snapshot" if snapshot_summary.strip() else "isolated",
            focus_entity=hypothesis.claim[:48],
            question=question,
            brief=brief,
            snapshot_summary=snapshot_summary,
            known_aliases=known_aliases,
            cfg=cfg,
            flash_llm=flash_llm,
            searcher=searcher,
            fetcher=fetcher,
            skills=skills,
            citations=citations,
            workspace=workspace,
            emitter=emitter,
            budget=budget,
            token_sink=token_sink,
            rejected_clues=rejected_clues,
            agent_label_override=agent_label,
            cancel_event=cancel_event,
            dead_urls=dead_urls,
            url_cache=url_cache,
            compress_cache=compress_cache,
            seen_queries=seen_queries,
        )
        verdict = res.verdict or "insufficient"
        conflict_confirmed = bool(extra.get("conflict_confirmed", False))
        rejected_pattern = str(extra.get("rejected_pattern") or "").strip()[:120]
        confirmed_sub = str(extra.get("confirmed_subclaim") or "").strip()[:200]
        remaining_sub = str(extra.get("remaining_subclaim") or "").strip()[:200]
        rewrite_queries = [str(q).strip() for q in (extra.get("rewrite_queries") or []) if str(q).strip()][:3]
        evidence_note = (res.summary or "").strip()[:240]
        out_cids = list(dict.fromkeys(res.citation_ids or []))
        source_errors_acc = dict(res.source_errors or {})
        als = dict(res.aliases or {})
        elapsed_ms_override = res.elapsed_ms
    else:
        q_sem = _query_semantic_key(hint)
        if seen_queries is not None and q_sem:
            seen_queries.add(q_sem)
        budget.consume_tools(1)
        ev_json, cids, als = await execute_search_pipeline(
            query=hint,
            objective=f"轻量快查 {hypothesis.id}：{hypothesis.claim}",
            question=question,
            agent_label=agent_label,
            parent_span_id=f"sub_{task_id}",
            cfg=cfg,
            searcher=searcher,
            fetcher=fetcher,
            flash_llm=flash_llm,
            citations=citations,
            workspace=workspace,
            emitter=emitter,
            token_sink=token_sink,
            budget=budget,
            seen_urls=seen_urls,
            source_errors_acc=source_errors_acc,
            dead_urls=dead_urls,
            url_cache=url_cache,
            compress_cache=compress_cache,
        )
        out_cids = list(cids)
        try:
            user_prompt = HYPOTHESIS_VERIFY_USER.format(
                question=question,
                hid=hypothesis.id,
                claim=hypothesis.claim,
                mapped_constraint=hypothesis.mapped_constraint or "无",
                attempts=new_attempts,
                max_attempts=hypothesis.max_attempts,
                evidence_json=ev_json[:4500],
            )
            resp = await flash_llm.ainvoke([SystemMessage(content=HYPOTHESIS_VERIFY_SYSTEM), HumanMessage(content=user_prompt)])
            token_sink(extract_token_usage(resp))
            if is_content_filtered(resp):
                verdict = "insufficient"
                evidence_note = "模型服务端触发 content_filter（输出被清空）"
                source_errors_acc["content_filter"] = "finish_reason=content_filter"
            else:
                obj = _parse_json_dict(str(getattr(resp, "content", "") or "")) or {}
                raw_v = str(obj.get("verdict") or obj.get("status") or "insufficient").strip().lower()
                if raw_v in ("verified", "supported"):
                    verdict = "supported"
                elif raw_v in ("discarded", "rejected"):
                    verdict = "rejected"
                else:
                    verdict = "insufficient"
                conflict_confirmed = bool(obj.get("conflict_confirmed", False))
                rejected_pattern = str(obj.get("rejected_pattern") or "").strip()[:120]
                confirmed_sub = str(obj.get("confirmed_subclaim") or "").strip()[:200]
                remaining_sub = str(obj.get("remaining_subclaim") or "").strip()[:200]
                evidence_note = str(obj.get("summary") or obj.get("evidence") or "").strip()[:240]
                raw_cids = [str(x).strip() for x in (obj.get("citation_ids") or []) if str(x).strip()]
                out_cids = list(dict.fromkeys(raw_cids or cids))
                rewrite_queries = [str(q).strip() for q in (obj.get("rewrite_queries") or []) if str(q).strip()][:3]
        except Exception as exc:
            verdict = "insufficient"
            evidence_note = f"快查裁决异常：{type(exc).__name__}"

    has_source_error = bool(source_errors_acc)
    deferred_child: Optional[dict[str, Any]] = None
    updated_claim = hypothesis.claim

    if verdict == "supported" and citations.has_valid_citations(out_cids):
        status: Literal["pending", "verified", "discarded", "stale", "deferred"] = "verified"
        citations.mark_verified(out_cids)
        rewrite_queries = []
    elif verdict == "rejected" and conflict_confirmed and citations.has_valid_citations(out_cids):
        status = "discarded"
        citations.mark_verified(out_cids)
        rewrite_queries = []
    elif verdict == "insufficient" and confirmed_sub and remaining_sub and citations.has_valid_citations(out_cids):
        status = "verified"
        updated_claim = confirmed_sub
        citations.mark_verified(out_cids)
        evidence_note = (f"已落口证实：{confirmed_sub}（剩余部分已拆出暂放待唤起）").strip()[:240]
        deferred_child = {
            "parent_id": hypothesis.id,
            "claim": remaining_sub,
            "mapped_constraint": hypothesis.mapped_constraint,
            "suggested_query": rewrite_queries[0] if rewrite_queries else remaining_sub,
            "status": "deferred",
            "rewrite_queries": rewrite_queries,
            "evidence": f"拆自 {hypothesis.id} 未证实部分，遇新线索可唤起重验",
            "citation_ids": [],
        }
        rewrite_queries = []
    else:
        status = "pending"
        if verdict == "rejected":
            evidence_note = (evidence_note + "（未拿到确凿冲突反证，门禁拦截删除，转为 pending 待改写扩展）").strip()
        elif verdict == "supported":
            evidence_note = (evidence_note + "（缺少有效引用，暂维持 pending）").strip()

    retry_priority = False
    if status == "pending":
        if new_attempts >= hypothesis.max_attempts:
            status = "stale"
            evidence_note = (evidence_note + f"（已{'升档深查' if should_escalate else '快查'} {new_attempts}/{hypothesis.max_attempts} 次未决，暂搁置 stale ≠ 证伪）").strip()
        else:
            retry_priority = has_source_error
            if not rewrite_queries and hint:
                rewrite_queries = [hint] if has_source_error else []

    rejected_entry: Optional[dict[str, Any]] = None
    if status == "discarded":
        rejected_entry = {
            "pattern": rejected_pattern or hypothesis.claim[:80],
            "reason": evidence_note,
            "citation_ids": out_cids,
            "source": hypothesis.id,
        }

    elapsed_ms = elapsed_ms_override if elapsed_ms_override is not None else int((time.perf_counter() - t0) * 1000)
    mode_label = "升档深查(verifier)" if should_escalate else "轻量快查"
    updated = hypothesis.model_copy(
        update={
            "claim": updated_claim,
            "status": status,
            "attempts": new_attempts,
            "retry_priority": retry_priority,
            "rewrite_queries": rewrite_queries,
            "evidence": evidence_note,
            "citation_ids": out_cids if status in ("verified", "discarded") else out_cids[:4],
        }
    )
    emitter.emit(
        "hypothesis_verified",
        span_id=f"sub_{task_id}",
        parent_id="lead",
        agent=agent_label,
        title=f"{mode_label} {updated.id} [{updated.status}" + ("·部分落口" if deferred_child else "") + f" · {new_attempts}/{updated.max_attempts}]：{updated.claim[:30]}",
        status="ok" if status == "verified" else ("warn" if status == "pending" else ("err" if status == "discarded" else "muted")),
        elapsed_ms=elapsed_ms,
        data={
            **updated.model_dump(),
            "query": hint,
            "mode": mode,
            "escalated": should_escalate,
            "partial_split": bool(deferred_child),
            "counts_as_subagent": False,
            "conflict_confirmed": conflict_confirmed if status == "discarded" else False,
            "rejected_entry": rejected_entry,
            "source_errors": source_errors_acc,
        },
    )
    return updated, source_errors_acc, als, rejected_entry, deferred_child
