# -*- coding: utf-8 -*-
"""升级版单文档压缩提取器：
提取结构化 JSON —— 关键事实要点 + 实证别名（aliases）+ 可核验原文短引句（quotes）。
"""
from __future__ import annotations

import asyncio
import json
import re
from typing import Any, Optional

from langchain_core.messages import HumanMessage

from ..config import extract_token_usage
from ..schemas import CompressedEvidence, Document

COMPRESS_PROMPT = """你是严谨的事实提取专家。请根据“原始问题 + 当前任务目标”，从下面网页正文中提取直接相关证据。

原始问题：{question}
当前任务：{objective}
来源标题：{title}
来源 URL：{url}

正文：
{content}

规则：
1) 只提取正文中真实出现、与任务直接相关的事实、名称、年份、关系，严禁推测或补全。
2) **实证别名保留**：如果正文明确给出同一实体的其他正式名称/港台或早期译名/英文原名/简称，必须放进 `aliases`。
3) **可核验短引句**：放进 `quotes` 的句子必须忠实摘自正文（每条 ≤120 字）。
4) 若正文与任务完全无关（或讲的是同名不同义对象），把 `relevant` 设为 false。

严格只输出 JSON 对象（不要解释，不要 markdown 代码块）：
{{"relevant": true, "bullets": ["..."], "aliases": ["实体名: 别名1 / 别名2"], "quotes": ["原文关键短句"]}}"""


def _parse_json_obj(raw: str) -> Optional[dict]:
    cleaned = (raw or "").strip()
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


async def compress_document(
    flash_llm: Any,
    *,
    question: str,
    objective: str,
    doc: Document,
    max_doc_chars: int = 3200,
    timeout_s: float = 35.0,
    token_sink: Optional[Any] = None,
) -> CompressedEvidence:
    content = (doc.content or "").strip()
    if not content:
        return CompressedEvidence(url=doc.url, title=doc.title, relevant=False)
    if len(content) > max_doc_chars:
        content = content[:max_doc_chars]

    quality_note = (
        "\n【来源质量提示】：正文抓取失败，下方仅是搜索引擎预览摘要（snippet_only，未读全文）。"
        "请保守提取摘要中明确写出的事实，严禁补全未出现的上下文或细节。\n"
        if (getattr(doc, "quality", "") or "") == "snippet_only"
        else ""
    )
    prompt = COMPRESS_PROMPT.format(
        question=question,
        objective=objective,
        title=doc.title or doc.url,
        url=doc.url,
        content=f"{quality_note}{content}",
    )
    try:
        resp = await asyncio.wait_for(flash_llm.ainvoke([HumanMessage(content=prompt)]), timeout=timeout_s)
        if token_sink is not None:
            token_sink(extract_token_usage(resp))
        raw = str(getattr(resp, "content", "") or "").strip()
    except Exception:
        return CompressedEvidence(url=doc.url, title=doc.title, relevant=False)

    obj = _parse_json_obj(raw)
    if obj is None:
        if raw and raw != "无关":
            return CompressedEvidence(
                url=doc.url,
                title=doc.title,
                bullets=[raw[:300]],
                quotes=[content[:160]],
                relevant=True,
            )
        return CompressedEvidence(url=doc.url, title=doc.title, relevant=False)

    relevant = bool(obj.get("relevant", False))
    bullets = [str(x).strip() for x in (obj.get("bullets") or []) if str(x).strip()]
    aliases = [str(x).strip() for x in (obj.get("aliases") or []) if str(x).strip()]
    quotes = [str(x).strip()[:200] for x in (obj.get("quotes") or []) if str(x).strip()]
    if relevant and not bullets and not quotes:
        relevant = False
    return CompressedEvidence(
        url=doc.url,
        title=doc.title,
        bullets=bullets[:8],
        aliases=aliases[:8],
        quotes=quotes[:4],
        relevant=relevant,
    )
