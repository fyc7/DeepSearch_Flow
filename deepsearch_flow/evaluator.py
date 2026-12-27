# -*- coding: utf-8 -*-
"""准精确匹配评分（GAIA 风格规范化）+ 引用链核查 + 错误归因 + 旧基线对照读取。"""
from __future__ import annotations

import json
import re
import string
from pathlib import Path
from typing import Any, Optional

from .schemas import RunSummary
from .tools.citations import CitationRegistry

_ZH_PUNCT = "，。！？；：、“”‘’（）【】《》·—…"
_ALL_PUNCT = string.punctuation + _ZH_PUNCT


def normalize_number(s: str) -> Optional[float]:
    cleaned = (s or "").strip()
    for ch in ("$", "%", ",", "￥", "元", "年"):
        cleaned = cleaned.replace(ch, "")
    cleaned = cleaned.strip().rstrip(".")
    try:
        return float(cleaned)
    except ValueError:
        return None


def normalize_text(s: str) -> str:
    txt = re.sub(r"\s+", "", (s or "").strip())
    table = str.maketrans("", "", _ALL_PUNCT)
    return txt.lower().translate(table)


def quasi_exact_match(pred: str, ground_truth: str) -> bool:
    gt = (ground_truth or "").strip()
    pr = (pred or "").strip()
    if not gt:
        return False
    gt_num = normalize_number(gt)
    if gt_num is not None and re.fullmatch(r"[\d.,$%￥\s-]+", gt):
        pr_num = normalize_number(pr)
        return pr_num is not None and pr_num == gt_num
    return normalize_text(pr) == normalize_text(gt)


def strip_gloss_and_wrappers(s: str) -> str:
    """去除末尾/行内括号注释（如译名、拉丁学名、出版说明）与外层书名号/引号，保留主体答案。"""
    txt = (s or "").strip()
    txt = re.sub(r"（[^）]*）", "", txt)
    txt = re.sub(r"\([^)]*\)", "", txt)
    txt = txt.strip().strip("《》「」『』\"'“”‘’")
    return txt.strip()


def normalized_answer_match(pred: str, ground_truth: str) -> bool:
    """归一化匹配：兼容书名号、引号、中英文括号注释与数字标点差异（不改变严格 exact_match）。"""
    if quasi_exact_match(pred, ground_truth):
        return True
    p_core = strip_gloss_and_wrappers(pred)
    g_core = strip_gloss_and_wrappers(ground_truth)
    if not p_core or not g_core:
        return False
    return quasi_exact_match(p_core, g_core)


async def judge_semantic_match(
    flash_llm: Any,
    *,
    question: str,
    pred: str,
    ground_truth: str,
    token_sink: Optional[Any] = None,
) -> bool:
    """轻量语义等效判分：处理跨语种译名/简称等价（如外文原名 vs 中文标准译名）；失败时回退归一化匹配。"""
    if normalized_answer_match(pred, ground_truth):
        return True
    if not (pred or "").strip() or not (ground_truth or "").strip() or flash_llm is None:
        return False
    from langchain_core.messages import HumanMessage
    from .config import extract_token_usage

    prompt = (
        "你是客观问答判分员。请判断「模型答案」与「参考答案」在针对原题时是否指向同一个实体/数值/结论"
        "（允许中英文译名、全简称、书名号/括号注释差异；但若缺关键组成部分、实体不同或答非所问必须判 false）。\n"
        f"原题：{question}\n"
        f"参考答案：{ground_truth}\n"
        f"模型答案：{pred}\n"
        '严格只输出 JSON：{"match": true}'
    )
    try:
        resp = await flash_llm.ainvoke([HumanMessage(content=prompt)])
        if token_sink is not None:
            token_sink(extract_token_usage(resp))
        raw = str(getattr(resp, "content", "") or "").strip()
        m = re.search(r"\{.*\}", raw, flags=re.DOTALL)
        if not m:
            return False
        obj = json.loads(m.group(0))
        return bool(obj.get("match", False))
    except Exception:
        return False


def classify_failure(
    *,
    summary: RunSummary,
    citations: CitationRegistry,
) -> str:
    if summary.status == "stopped":
        return "stopped"
    if summary.status == "budget_exhausted":
        return "budget_exhausted"
    if summary.status == "failed":
        if "content_filter" in (summary.error or "").lower():
            return "content_filter"
        return "runtime_error"
    if summary.exact_match is True or summary.semantic_match is True:
        return "" if summary.citation_ok else "missing_citation"
    if summary.source_error_events > 0 and not summary.final_answer:
        return "source_error"
    if not citations.all_records():
        return "no_evidence"
    if not summary.final_answer:
        return "empty_answer"
    return "wrong_answer"


def load_validation_set(data_path: Path) -> list[dict[str, str]]:
    if not data_path.exists():
        return []
    rows: list[dict[str, str]] = []
    for idx, line in enumerate(data_path.read_text(encoding="utf-8").splitlines(), start=1):
        line = line.strip()
        if not line:
            continue
        obj = json.loads(line)
        rows.append(
            {
                "question_id": f"Q{idx}",
                "question": str(obj.get("question") or ""),
                "answer": str(obj.get("answer") or ""),
            }
        )
    return rows


def load_old_baseline_summary(old_runs_dir: Path) -> dict[str, Any]:
    """只读读取旧 DeepSearch_Agent 的 runs 元数据（如不存在或字段缺失一律返回 None，绝不编造）。"""
    if not old_runs_dir.exists():
        return {"available": False, "path": str(old_runs_dir), "runs": []}
    runs: list[dict[str, Any]] = []
    for p in sorted(old_runs_dir.glob("*.meta.json"), key=lambda x: x.stat().st_mtime, reverse=True)[:30]:
        try:
            obj = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        runs.append(
            {
                "name": p.stem.replace(".meta", ""),
                "status": obj.get("status"),
                "elapsed_s": obj.get("elapsed_s"),
                "question": str(obj.get("question") or "")[:120],
                "mode": obj.get("mode") or "baseline_dag",
            }
        )
    return {"available": bool(runs), "path": str(old_runs_dir), "runs": runs}
