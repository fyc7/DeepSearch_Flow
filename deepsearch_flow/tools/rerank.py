# -*- coding: utf-8 -*-
"""抓取前轻量重排漏斗（快模型 snippet 相关性打分）：
挡掉同名不同义噪音页（如查腾讯手游《星桥纪》时混入《激战 2》星桥纪职业页），
同时保留每条的 score / reason 供三栏 Trace UI 直观审校。
"""
from __future__ import annotations

import json
import re
from typing import Any, Optional

from langchain_core.messages import HumanMessage

from ..config import extract_token_usage
from ..schemas import RankedSearchResult, SearchResult

RERANK_PROMPT = """你是搜索结果重排过滤器。在抓取网页正文前，请根据“研究问题 + 当前任务目标 + 查询词”，给每条候选网页打相关性分（0~10 分）。

研究问题：{question}
当前任务：{objective}
查询词：{query}

候选列表：
{candidates}

打分标准：
- 8~10：高度可能直接包含目标实体、硬约束或别名对应关系（如百科、官网、权威资料）
- 5~7：可能提供线索或交叉锚点
- 0~4：明显无关、同名不同义噪音（例如同一词汇指向完全不同的游戏/领域/人物）、纯广告或无关聚合页

严格只输出 JSON 数组，每个元素格式如下（不要解释，不要 markdown 代码块）：
[{{"index": 1, "score": 9, "reason": "简短中文理由"}}]"""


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
        snip = (r.snippet or "").replace("\n", " ")[:220]
        lines.append(f"{i}. [{r.source}] {r.title}\n   URL: {r.url}\n   Snippet: {snip}")

    scored_map: dict[int, tuple[float, str]] = {}
    if flash_llm is not None:
        prompt = RERANK_PROMPT.format(
            question=question,
            objective=objective,
            query=query,
            candidates="\n".join(lines),
        )
        try:
            resp = await flash_llm.ainvoke([HumanMessage(content=prompt)])
            if token_sink is not None:
                token_sink(extract_token_usage(resp))
            arr = _extract_json_array(str(getattr(resp, "content", "") or ""))
            if arr:
                for row in arr:
                    idx = int(row.get("index", 0))
                    score = float(row.get("score", 0.0))
                    reason = str(row.get("reason") or "").strip()[:120]
                    if 1 <= idx <= len(results):
                        scored_map[idx] = (max(0.0, min(10.0, score)), reason)
        except Exception:
            scored_map = {}

    ranked: list[RankedSearchResult] = []
    for i, r in enumerate(results, start=1):
        if i in scored_map:
            sc, reason = scored_map[i]
        else:
            sc, reason = _heuristic_score(query, objective, r)
        ranked.append(
            RankedSearchResult(
                title=r.title,
                url=r.url,
                snippet=(r.snippet or "")[:280],
                source=r.source,
                score=round(sc, 1),
                reason=reason,
                kept=False,
            )
        )

    ranked.sort(key=lambda x: x.score, reverse=True)
    for idx, item in enumerate(ranked):
        # 只要在前 top_k 且不是极低分（至少保留第 1 条保底，防误杀）就保留抓取
        if idx == 0 or (idx < top_k and item.score >= 3.0):
            item.kept = True
    return ranked
