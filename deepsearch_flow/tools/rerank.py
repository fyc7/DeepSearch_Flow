# -*- coding: utf-8 -*-
"""抓取前轻量重排漏斗（快模型 snippet 相关性打分）：
挡掉同名不同义噪音页（如查某家现代企业时混入同名的历史典故或无关作品页），
同时保留每条的 score / reason 供三栏 Trace UI 直观审校。
"""
from __future__ import annotations

import json
import re
from typing import Any, Optional

from langchain_core.messages import HumanMessage, SystemMessage

from ..config import extract_token_usage
from ..schemas import RankedSearchResult, SearchResult

RERANK_SYSTEM = """你是搜索结果重排过滤器。先硬分类，再按刻度打 0~10 分。

硬分类：
- `page_type`：`article/official/paper/wiki`（实质页）或 `catalog/shop/homepage/ad`（目录/商城/首页/广告）。
- `coverage`：`both`（有望连两端或含答案）/ `single`（仅单端）/ `none`（无关/同名噪音）。
刻度：8~10=`both`实质页高概率命中；5~7=实质页有较明确线索；3~4=`single`或`catalog/homepage`；0~2=`none`或`shop/ad`。
只输出 JSON 数组：
[{"index": 1, "page_type": "article", "coverage": "both", "score": 8, "reason": "简短理由"}]"""

RERANK_USER = """问题：{question}
任务：{objective} | 查询：{query}
候选：
{candidates}"""

RERANK_PROMPT = RERANK_SYSTEM.replace("{", "{{").replace("}", "}}") + "\n\n" + RERANK_USER

_LOW_VALUE_PAGE_TYPES = {"shop", "catalog", "homepage", "ad"}


def _apply_classification_cap(score: float, page_type: str, coverage: str) -> float:
    capped = max(0.0, min(10.0, float(score)))
    pt = (page_type or "").strip().lower()
    cov = (coverage or "").strip().lower()
    if cov == "none":
        capped = min(capped, 2.0)
    elif cov == "single":
        capped = min(capped, 4.0)
    if pt in _LOW_VALUE_PAGE_TYPES:
        capped = min(capped, 3.0)
    return round(capped, 1)


def _extract_json_array(text: str) -> Optional[list[dict]]:
    cleaned = (text or "").strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, list):
            return parsed
    except Exception:
        pass
    m = re.search(r"\[.*\]", cleaned, flags=re.DOTALL)
    if not m:
        return None
    try:
        parsed = json.loads(m.group(0))
        return parsed if isinstance(parsed, list) else None
    except Exception:
        return None


def _heuristic_score(query: str, objective: str, r: SearchResult) -> tuple[float, str]:
    blob = f"{r.title} {r.snippet or ''} {r.url}".lower()
    terms = [t.strip().lower() for t in re.split(r"[\s,;，。！？:：()\[\]{}\"'`]+", f"{query} {objective}") if len(t.strip()) >= 2]
    if not terms:
        return 5.0, "fallback:no_terms"
    hits = sum(1 for t in set(terms) if t in blob)
    score = min(10.0, 2.0 + hits * 1.5)
    return round(score, 1), f"fallback:keyword_hits={hits}"


async def rerank_search_results(
    flash_llm: Any,
    *,
    question: str,
    objective: str,
    query: str,
    results: list[SearchResult],
    top_k: int = 4,
    token_sink: Optional[Any] = None,
) -> list[RankedSearchResult]:
    """用快模型给 snippet 打分并按分数降序标出 kept=True/False（全部结果都保留进 Trace 方便核查）。"""
    if not results:
        return []
    top_k = max(1, min(top_k, len(results)))
    lines = []
    for i, r in enumerate(results, start=1):
        snip = (r.snippet or "").replace("\n", " ")[:500]
        lines.append(f"{i}. [{r.source}] {r.title}\n   URL: {r.url}\n   Snippet: {snip}")

    scored_map: dict[int, tuple[float, str, str, str]] = {}
    if flash_llm is not None:
        user_prompt = RERANK_USER.format(
            question=question,
            objective=objective,
            query=query,
            candidates="\n".join(lines),
        )
        try:
            resp = await flash_llm.ainvoke([SystemMessage(content=RERANK_SYSTEM), HumanMessage(content=user_prompt)])
            if token_sink is not None:
                token_sink(extract_token_usage(resp))
            arr = _extract_json_array(str(getattr(resp, "content", "") or ""))
            if arr:
                for row in arr:
                    idx = int(row.get("index", 0))
                    pt = str(row.get("page_type") or "").strip().lower()[:24]
                    cov = str(row.get("coverage") or "").strip().lower()[:16]
                    raw_score = float(row.get("score", 0.0))
                    score = _apply_classification_cap(raw_score, pt, cov)
                    reason = str(row.get("reason") or "").strip()[:120]
                    if 1 <= idx <= len(results):
                        scored_map[idx] = (score, reason, pt, cov)
        except Exception:
            scored_map = {}

    ranked: list[RankedSearchResult] = []
    for i, r in enumerate(results, start=1):
        if i in scored_map:
            sc, reason, pt, cov = scored_map[i]
        else:
            sc, reason = _heuristic_score(query, objective, r)
            pt, cov = "", ""
        ranked.append(
            RankedSearchResult(
                title=r.title,
                url=r.url,
                snippet=(r.snippet or ""),
                source=r.source,
                page_type=pt,
                coverage=cov,
                score=round(sc, 1),
                reason=reason,
                kept=False,
            )
        )

    ranked.sort(key=lambda x: x.score, reverse=True)
    for idx, item in enumerate(ranked):
        # 与 Prompt 刻度对齐（0~4 明显无关，5~7 可能提供线索，8~10 高度相关）；仅第 1 名 ≥4.0 才保底，剔除 0~3 分纯噪音
        if (idx == 0 and item.score >= 4.0) or (idx < top_k and item.score >= 5.0):
            item.kept = True
    return ranked
