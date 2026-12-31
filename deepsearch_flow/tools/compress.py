# -*- coding: utf-8 -*-
"""升级版单文档压缩提取器：
提取结构化 JSON —— 关键事实要点 + 实证别名（aliases）+ 可核验原文短引句（quotes）。
"""
from __future__ import annotations

from .. import observations as obs

import asyncio
import json
import re
from typing import Any, Optional

from langchain_core.messages import HumanMessage, SystemMessage

from ..config import RetrievalConfig, extract_token_usage
from ..schemas import CompressedEvidence, Document

COMPRESS_SYSTEM = """你是严谨的事实提取专家。请根据“原始问题 + 当前任务目标”，从下面网页正文中提取直接相关证据。

规则：
1) 只提取正文中真实出现、与任务直接相关的事实、名称、年份、关系，严禁推测或补全。
2) **实证别名保留**：如果正文明确给出同一实体的其他正式名称/港台或早期译名/英文原名/简称，必须放进 `aliases`。
3) **可核验短引句**：放进 `quotes` 的句子必须忠实摘自正文（每条 ≤120 字）。
4) 若正文与任务完全无关（或讲的是同名不同义对象），把 `relevant` 设为 false。

严格只输出 JSON 对象（不要解释，不要 markdown 代码块）：
{"relevant": true, "bullets": ["..."], "aliases": ["实体名: 别名1 / 别名2"], "quotes": ["原文关键短句"]}"""

COMPRESS_USER = """原始问题：{question}
当前任务：{objective}
来源标题：{title}
来源 URL：{url}

正文：
{content}"""

COMPRESS_PROMPT = COMPRESS_SYSTEM.replace("{", "{{").replace("}", "}}") + "\n\n" + COMPRESS_USER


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


CHUNK_RERANK_SYSTEM = """你是超长文档分块重排器。下面是同一文档切出的多个文本块（常规超长文档为整块全文，极大文档为首尾预览），请挑出**最可能包含实质证据**的块编号（0-indexed）。

挑选标准（严禁盲目偏爱开头背景段）：
- 优先选含具体实验结果、名单/表格、关键年份/数值、直接或否定性证据的块；
- 仅泛泛介绍背景或重复标题词的块排后面。

严格只输出 JSON 数组（按相关性从高到低，不要解释，不要 markdown 代码块）：
[3, 7]"""

CHUNK_RERANK_USER = """原始问题：{question}
当前任务：{objective}
最多挑选：{top_k} 个

分块列表：
{chunks}"""

CHUNK_RERANK_PROMPT = CHUNK_RERANK_SYSTEM + "\n\n" + CHUNK_RERANK_USER


def _split_doc_chunks(text: str, chunk_size: int = 1200, overlap: int = 150) -> list[str]:
    step = max(200, chunk_size - overlap)
    out: list[str] = []
    for i in range(0, len(text), step):
        out.append(text[i : i + chunk_size])
        if i + chunk_size >= len(text):
            break
    return out


def _head_tail_fallback(content: str, max_doc_chars: int) -> str:
    marker = "\n\n[...中段略...]\n\n"
    usable = max(200, max_doc_chars - len(marker))
    half = usable // 2
    return f"{content[:half]}{marker}{content[-half:]}"


def _parse_index_array(raw: str, max_idx: int) -> list[int]:
    cleaned = (raw or "").strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    candidates = [cleaned]
    m = re.search(r"\[[^\]]*\]", cleaned, flags=re.DOTALL)
    if m:
        candidates.append(m.group(0))
    for cand in candidates:
        try:
            arr = json.loads(cand)
        except Exception:
            continue
        if isinstance(arr, list):
            out: list[int] = []
            for item in arr:
                try:
                    idx = int(item)
                except Exception:
                    continue
                if 0 <= idx < max_idx and idx not in out:
                    out.append(idx)
            if out:
                return out
    return []


async def _select_top_chunks(
    flash_llm: Any,
    *,
    question: str,
    objective: str,
    content: str,
    max_doc_chars: int,
    timeout_s: float,
    token_sink: Optional[Any],
) -> str:
    chunks = _split_doc_chunks(content, chunk_size=1000, overlap=120)
    if len(chunks) <= 2:
        return _head_tail_fallback(content, max_doc_chars)
    max_listed = 20
    need_trim = len(chunks) > max_listed
    if need_trim:
        step = (len(chunks) - 1) / (max_listed - 1)
        sampled_indices = list(dict.fromkeys(round(i * step) for i in range(max_listed)))
        chunks = [chunks[i] for i in sampled_indices]
    top_k = max(2, min(len(chunks), max_doc_chars // 1000))
    previews: list[str] = []
    for idx, ch in enumerate(chunks):
        flat = ch.replace("\n", " ").strip()
        # 常规超长文档（≤~18k字）保留整块全文防“块内中段盲区”；仅极大文档做首尾 500 字预览
        pv = flat if (not need_trim or len(flat) <= 1000) else f"{flat[:500]} ... {flat[-500:]}"
        previews.append(f"[{idx}] {pv}")
    user_prompt = CHUNK_RERANK_USER.format(
        top_k=top_k,
        question=question,
        objective=objective,
        chunks="\n".join(previews),
    )
    try:
        resp = await asyncio.wait_for(
            flash_llm.ainvoke([SystemMessage(content=CHUNK_RERANK_SYSTEM), HumanMessage(content=user_prompt)]),
            timeout=timeout_s,
        )
        if token_sink is not None:
            token_sink(extract_token_usage(resp))
        raw = str(getattr(resp, "content", "") or "").strip()
        picked = _parse_index_array(raw, len(chunks))[:top_k]
    except Exception:
        picked = []
    if not picked:
        return _head_tail_fallback(content, max_doc_chars)
    # 按原文顺序拼接，保证因果语境连贯
    joined = "\n\n...\n\n".join(chunks[i].strip() for i in sorted(picked))
    return joined[:max_doc_chars]


async def compress_document(
    flash_llm: Any,
    *,
    question: str,
    objective: str,
    doc: Document,
    max_doc_chars: int = RetrievalConfig.compress_max_doc_chars,
    timeout_s: float = 35.0,
    token_sink: Optional[Any] = None,
) -> CompressedEvidence:
    content = (doc.content or "").strip()
    if not content:
        return CompressedEvidence(url=doc.url, title=doc.title, relevant=False)
    if len(content) > max_doc_chars:
        content = await _select_top_chunks(
            flash_llm,
            question=question,
            objective=objective,
            content=content,
            max_doc_chars=max_doc_chars,
            timeout_s=timeout_s,
            token_sink=token_sink,
        )

    if obs.enabled():
        obs.compress_input.set(content)
    quality_note = (
        "\n【来源质量提示】：正文抓取失败，下方仅是搜索引擎预览摘要（snippet_only，未读全文）。"
        "请保守提取摘要中明确写出的事实，严禁补全未出现的上下文或细节。\n"
        if (getattr(doc, "quality", "") or "") == "snippet_only"
        else ""
    )
    user_prompt = COMPRESS_USER.format(
        question=question,
        objective=objective,
        title=doc.title or doc.url,
        url=doc.url,
        content=f"{quality_note}{content}",
    )
    try:
        resp = await asyncio.wait_for(
            flash_llm.ainvoke([SystemMessage(content=COMPRESS_SYSTEM), HumanMessage(content=user_prompt)]),
            timeout=timeout_s,
        )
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
