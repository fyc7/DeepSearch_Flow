# -*- coding: utf-8 -*-
"""抓取前轻量重排漏斗（快模型 snippet 相关性打分）：
挡掉同名不同义噪音页（如查某家现代企业时混入同名的历史典故或无关作品页），
同时保留每条的 score / reason 供三栏 Trace UI 直观审校。
"""
from __future__ import annotations

import json
import re
from typing import Any, Optional

from langchain_core.messages import HumanMessage

from ..config import extract_token_usage
from ..schemas import RankedSearchResult, SearchResult

RERANK_PROMPT = """你是搜索结果重排过滤器。在抓取网页正文前，请先对每条候选做**硬分类**，再严格按刻度给相关性分（0~10 分）。

研究问题：{question}
当前任务：{objective}
查询词：{query}

候选列表：
{candidates}

第一步：硬分类
- `page_type`：`article` / `official` / `paper` / `wiki`（实质正文资料页）或 `catalog` / `shop` / `homepage` / `ad`（书目导航/商城/泛首页/广告引流页）
- `coverage`：`both`（摘要或标题显示有望同时连接目标两端或直接含核心答案）/ `single`（仅沾边单端且未见关联另一端）/ `none`（无关或同名不同义噪音）

第二步：按硬刻度打分（禁止“理由说无关却给高分”）
- 8~10：`both` 且为实质资料页，高度可能直接含目标实体、关键数值或交叉关系
- 5~7：实质资料页且有较明确连接线索（`both` 偏弱）
- 3~4：`single`（仅沾边一端）或 `catalog/homepage`，未见交叉证据
- 0~2：`none`、同名不同义噪音、或 `shop/ad` 纯引流页

严格只输出 JSON 数组，每个元素格式如下（不要解释，不要 markdown 代码块）：
[{{"index": 1, "page_type": "article", "coverage": "both", "score": 8, "reason": "简短中文理由"}}]"""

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
                snippet=(r.snippet or "")[:550],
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
        # 与 Prompt 刻度对齐（0~4 明显无关，5~7 可能提供线索，8~10 高度相关）；保留第 1 名作最低保底防整批归零
        if idx == 0 or (idx < top_k and item.score >= 5.0):
            item.kept = True
    return ranked
