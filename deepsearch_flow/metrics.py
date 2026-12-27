# -*- coding: utf-8 -*-
"""5 层主流 DeepSearch 指标计算、诊断分析与离线 RAGAS Judge 共用模块（零侵入推理流程）。"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Optional

# DeepSeek Flash 官方闲时单价（元 / 百万 Token）；工作日高峰时段（09:00-12:00 / 14:00-18:00）×2
PRICE_MISS_PER_M = 1.00
PRICE_HIT_PER_M = 0.02
PRICE_OUT_PER_M = 4.00


def norm_text(s: str) -> str:
    return re.sub(r"[^a-z0-9\u4e00-\u9fff]+", " ", (s or "").lower()).strip()


def context_precision_ap(flags: list[bool]) -> float:
    """RAGAS Context Precision (rank-weighted Average Precision)."""
    rel_so_far = 0
    weighted = 0.0
    for k, v in enumerate(flags, start=1):
        if v:
            rel_so_far += 1
            weighted += rel_so_far / k
    return weighted / rel_so_far if rel_so_far else 0.0


def f1_score(recall: Optional[float], precision: Optional[float]) -> Optional[float]:
    if recall is None or precision is None:
        return None
    if recall + precision <= 0:
        return 0.0
    return 2.0 * recall * precision / (recall + precision)


def count_verdicts(items: list[dict[str, Any]], key: str = "supported") -> tuple[int, int]:
    """由 Python 对 Judge 返回的逐条布尔数组精确计数，避免 LLM 自数 ±1 误差。"""
    valid = [it for it in items if isinstance(it, dict) and key in it]
    sup = sum(1 for it in valid if bool(it.get(key)))
    return sup, len(valid)


def estimate_cost_rmb(
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: Optional[int] = None,
    *,
    fallback_cache_ratio: float = 0.5,
) -> dict[str, Any]:
    """按 DeepSeek Flash 闲时官方单价计算精确或估算成本。"""
    inp = max(0, int(input_tokens or 0))
    out = max(0, int(output_tokens or 0))
    if cache_read_tokens is not None:
        hit = max(0, min(int(cache_read_tokens), inp))
        miss = inp - hit
        rmb = (miss * PRICE_MISS_PER_M + hit * PRICE_HIT_PER_M + out * PRICE_OUT_PER_M) / 1e6
        return {
            "exact": True,
            "rmb": round(rmb, 6),
            "rmb_low": round(rmb, 6),
            "rmb_high": round(rmb, 6),
            "cache_hit_rate": round(hit / inp, 4) if inp else 0.0,
        }
    hit_est = inp * fallback_cache_ratio
    miss_est = inp - hit_est
    rmb_mid = (miss_est * PRICE_MISS_PER_M + hit_est * PRICE_HIT_PER_M + out * PRICE_OUT_PER_M) / 1e6
    rmb_high = (inp * PRICE_MISS_PER_M + out * PRICE_OUT_PER_M) / 1e6
    return {
        "exact": False,
        "rmb": round(rmb_mid, 6),
        "rmb_low": round(rmb_mid, 6),
        "rmb_high": round(rmb_high, 6),
        "cache_hit_rate": None,
    }


def _extract_json_obj(raw: str) -> Optional[dict[str, Any]]:
    m = re.search(r"\{.*\}", raw or "", flags=re.S)
    if not m:
        return None
    try:
        obj = json.loads(m.group(0), strict=False)
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def eval_metrics_cache_path(run_dir: Path) -> Path:
    return run_dir / "workspace" / "eval_metrics.json"


def load_cached_judge_metrics(run_dir: Path) -> dict[str, Any]:
    p = eval_metrics_cache_path(run_dir)
    if not p.exists():
        return {}
    try:
        obj = json.loads(p.read_text(encoding="utf-8"))
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def save_cached_judge_metrics(run_dir: Path, payload: dict[str, Any]) -> None:
    p = eval_metrics_cache_path(run_dir)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def load_cited_evidence(run_dir: Path, citation_ids: list[str], *, max_chars: int = 12000) -> tuple[str, int]:
    cit_path = run_dir / "outputs" / "citations.json"
    if not cit_path.exists():
        return "", 0
    raw = json.loads(cit_path.read_text(encoding="utf-8"))
    items = raw if isinstance(raw, list) else (raw.get("citations") or list(raw.values()))
    by_id = {str(it.get("id")): it for it in items if isinstance(it, dict)}
    lines: list[str] = []
    found = 0
    total_len = 0
    for cid in citation_ids:
        rec = by_id.get(str(cid))
        if not rec:
            continue
        found += 1
        title = str(rec.get("title") or "").strip()
        url = str(rec.get("url") or "").strip()
        quote = str(rec.get("quote") or "").strip()[:600]
        hint = str(rec.get("claim_hint") or "").strip()[:300]
        chunk = f"[{cid}] {title} | {url}\n  quote: {quote}\n  hint: {hint}"
        if total_len + len(chunk) > max_chars:
            break
        lines.append(chunk)
        total_len += len(chunk)
    return "\n".join(lines), found


def collect_retrieved_evidence(run_dir: Path, *, max_chars: int = 32000) -> tuple[str, bool]:
    trace_path = run_dir / "workspace" / "trace.jsonl"
    if not trace_path.exists():
        return "", False
    rel_blocks: list[str] = []
    other_blocks: list[str] = []
    seen_sigs: set[str] = set()
    for ln in trace_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        try:
            ev = json.loads(ln)
        except Exception:
            continue
        if ev.get("type") != "fetch_compress":
            continue
        d = ev.get("data") or {}
        url = str(d.get("url") or "")
        bullets = [str(x).strip() for x in (d.get("bullets") or []) if str(x).strip()]
        quotes = [str(x).strip() for x in (d.get("quotes") or []) if str(x).strip()]
        if not bullets and not quotes:
            continue
        sig = f"{url}|{'|'.join(b[:60] for b in bullets[:3])}"
        if sig in seen_sigs:
            continue
        seen_sigs.add(sig)
        block = f"URL: {url}\n" + "\n".join(f"- {b[:360]}" for b in bullets[:8])
        if quotes:
            block += "\n" + "\n".join(f'  "{q[:260]}"' for q in quotes[:2])
        if d.get("relevant"):
            rel_blocks.append(block)
        else:
            other_blocks.append(block)
    chunks: list[str] = []
    cur = 0
    truncated = False
    for b in rel_blocks + other_blocks:
        if cur + len(b) > max_chars:
            truncated = True
            break
        chunks.append(b)
        cur += len(b)
    return "\n\n".join(chunks), truncated


async def judge_context_recall(
    llm: Any,
    question: str,
    ground_truth: str,
    evidence_text: str,
    token_sink: Any,
) -> dict[str, Any]:
    """RAGAS Context Recall：逐条列出推出标准答案所需的证据要点并判是否被检索上下文支持。"""
    from langchain_core.messages import HumanMessage
    from .config import extract_token_usage

    if not ground_truth.strip():
        return {"supported": 0, "total": 0, "score": None, "strict": None, "missing": [], "requirements": []}
    if not evidence_text.strip():
        return {
            "supported": 0,
            "total": 1,
            "score": 0.0,
            "strict": 0.0,
            "missing": ["EMPTY_RETRIEVED_CONTEXT"],
            "requirements": [{"req": "检索上下文", "supported": False, "reason": "未抓取到有效证据"}],
        }

    prompt = (
        "你是严格按 RAGAS Context Recall 标准执行的证据召回核查员。\n"
        "任务：\n"
        "1. 结合原题与标准答案，列出从原题逻辑推出该标准答案所必需的证据要点（单跳查证题通常 1 条；多跳或多源交集题列出每一条必需事实/来源，最多 6 条）。\n"
        "2. 仅依据下方「已检索证据」逐条判断该要点是否被明确支撑（禁止使用外部记忆脑补；若题目要求多个来源共同出现某信息，缺失任一来源均判 false）。\n"
        "3. 严格只输出合法 JSON（双引号内勿含未转义引号，reason 不超过 25 字），由外部程序统计比例：\n"
        '{"requirements": [{"req": "要点简述", "supported": true, "reason": "简短依据或缺失"}]}'
        f"\n\n原题：{question}\n标准答案：{ground_truth}\n\n已检索证据：\n{evidence_text}"
    )
    resp = await llm.ainvoke([HumanMessage(content=prompt)])
    token_sink(extract_token_usage(resp))
    obj = _extract_json_obj(str(getattr(resp, "content", "") or ""))
    reqs = (obj or {}).get("requirements") if isinstance((obj or {}).get("requirements"), list) else []
    sup, tot = count_verdicts(reqs, "supported")
    if tot == 0:
        return {"supported": 0, "total": 0, "score": None, "strict": None, "missing": ["PARSE_ERR"], "requirements": []}
    missing = [str(it.get("req") or "") for it in reqs if isinstance(it, dict) and not bool(it.get("supported"))]
    return {
        "supported": sup,
        "total": tot,
        "score": round(sup / tot, 4),
        "strict": 1.0 if sup == tot else 0.0,
        "missing": missing,
        "requirements": [
            {"req": str(it.get("req") or ""), "supported": bool(it.get("supported")), "reason": str(it.get("reason") or "")}
            for it in reqs
            if isinstance(it, dict)
        ],
    }


async def judge_faithfulness(
    llm: Any,
    question: str,
    final_answer: str,
    rationale: str,
    evidence_text: str,
    token_sink: Any,
) -> dict[str, Any]:
    """RAGAS Faithfulness：输出原子陈述逐条判定数组，由 Python 精确计数。"""
    from langchain_core.messages import HumanMessage
    from .config import extract_token_usage

    if not final_answer.strip() and not rationale.strip():
        return {"supported": 0, "total": 0, "score": None, "unsupported": [], "claims": []}
    if not evidence_text.strip():
        return {
            "supported": 0,
            "total": 1,
            "score": 0.0,
            "unsupported": ["NO_CITED_EVIDENCE"],
            "claims": [{"claim": "最终回答与理由", "supported": False, "reason": "未登记任何引用证据"}],
        }

    ans_block = final_answer.strip() if final_answer.strip() else "（模型诚实留空，无最终答案）"
    prompt = (
        "你是严格按 RAGAS Faithfulness 标准执行的忠实度核查员。\n"
        "任务：\n"
        "1. 将下面的「最终答案 + 理由」拆成独立的原子事实陈述（跳过“未闭环缺口”“尚无法确认”“因此留空”等诚实声明或元说明，只提取断言客观事实成立的陈述）。\n"
        "2. 仅依据下方「已引用证据列表」逐条判断该事实陈述是否能被证据直接支持或合理推出（不得使用外部记忆脑补）。\n"
        "3. 严格只输出合法 JSON（双引号内勿含未转义引号，claims 最多 12 条，reason 不超过 25 字），由外部程序统计比例：\n"
        '{"claims": [{"claim": "原子陈述简述", "supported": true, "reason": "简短依据或越界点"}]}'
        f"\n\n原题：{question}\n最终答案：{ans_block}\n理由：{rationale[:3000]}\n\n已引用证据列表：\n{evidence_text}"
    )
    resp = await llm.ainvoke([HumanMessage(content=prompt)])
    token_sink(extract_token_usage(resp))
    obj = _extract_json_obj(str(getattr(resp, "content", "") or ""))
    claims = (obj or {}).get("claims") if isinstance((obj or {}).get("claims"), list) else []
    sup, tot = count_verdicts(claims, "supported")
    if tot == 0:
        return {"supported": 0, "total": 0, "score": None, "unsupported": ["PARSE_ERR"], "claims": []}
    unsup = [str(it.get("claim") or "") for it in claims if isinstance(it, dict) and not bool(it.get("supported"))]
    return {
        "supported": sup,
        "total": tot,
        "score": round(sup / tot, 4),
        "unsupported": unsup,
        "claims": [
            {"claim": str(it.get("claim") or ""), "supported": bool(it.get("supported")), "reason": str(it.get("reason") or "")}
            for it in claims
            if isinstance(it, dict)
        ],
    }


def build_run_analysis(m: dict[str, Any]) -> list[dict[str, str]]:
    """根据真实收集的 5 层指标生成简明客观中文诊断条目（零编造）。"""
    notes: list[dict[str, str]] = []
    em = m.get("em")
    sem = m.get("sem")
    abstained = m.get("abstained")
    status = m.get("status")
    rc_llm = m.get("rc_llm")
    rc_str = m.get("rc_str")
    cp_ap = float(m.get("cp_ap") or 0.0)
    faith = m.get("faith")
    first_round = m.get("first_hit_round")
    steps = int(m.get("lead_steps") or 0)
    overshoot = bool(m.get("overshoot"))
    cache_hits = int(m.get("cache_hits") or 0)
    sub_pct = float(m.get("sub_tok_pct") or 0.0)

    if em is True:
        notes.append({"level": "ok", "text": "终局结果：准精确匹配（EM ✓）。"})
    elif sem is True:
        notes.append({"level": "warn", "text": "终局结果：严格 EM 未中，但语义等效匹配（写法/译名差异）。"})
    elif abstained:
        notes.append({"level": "warn", "text": "终局结果：答案留空（拒答），未编造错误答案。"})
    elif em is False:
        notes.append({"level": "err", "text": "终局结果：EM 未匹配（与参考答案不一致）。"})

    if rc_llm is not None:
        if rc_llm < 1.0 and rc_str == 1.0:
            notes.append({"level": "err", "text": f"检索缺口：字符串代理误判命中，但 RAGAS Context Recall 仅 {rc_llm:.2f}——证据链未完整支撑真值。"})
        elif rc_llm < 1.0:
            notes.append({"level": "err", "text": f"检索缺口：RAGAS Context Recall 为 {rc_llm:.2f}，关键证据尚未找齐。"})
        else:
            notes.append({"level": "ok", "text": "检索召回：RAGAS Context Recall 达 1.00，已抓齐推出真值所需证据。"})
    elif rc_str == 0.0 and m.get("has_ground_truth"):
        notes.append({"level": "warn", "text": "检索提示：压缩证据中未见真值字面串，建议点下方「运行 RAGAS 核查」确认是否漏抓。"})

    if int(m.get("fc_tot") or 0) >= 5:
        if cp_ap >= 0.8:
            notes.append({"level": "ok", "text": f"抓取纯度高：Context Precision (AP) = {cp_ap:.3f}，前段命中集中。"})
        elif cp_ap < 0.5:
            notes.append({"level": "warn", "text": f"抓取噪音偏多：Context Precision (AP) = {cp_ap:.3f}，前段出现较多无关页面。"})

    if faith is not None:
        fd = m.get("faith_detail") or {}
        if faith < 0.85:
            notes.append({"level": "warn", "text": f"忠实度待收紧：Faithfulness = {fd.get('supported',0)}/{fd.get('total',0)}（{faith:.3f}），存在未完全被引用支撑的陈述。"})
        else:
            notes.append({"level": "ok", "text": f"忠实度良好：Faithfulness = {fd.get('supported',0)}/{fd.get('total',0)}（{faith:.3f}）。"})

    if overshoot:
        notes.append({"level": "warn", "text": f"停止过冲：第 {first_round} 轮已抓到真值，但一直跑到第 {steps} 轮耗尽预算。"})
    elif status == "completed" and em is True:
        notes.append({"level": "ok", "text": f"停止正常：第 {steps} 轮完成核验并主动收工。"})
    elif status == "budget_exhausted" and abstained:
        notes.append({"level": "warn", "text": f"预算耗尽留空：跑满 {steps} 轮 / {m.get('total_tool_calls',0)} 工具仍未闭环。"})

    if cache_hits > 0:
        notes.append({"level": "ok", "text": f"缓存提效：url_cache 免重复抓取 {cache_hits} 次。"})
    if sub_pct >= 0.7:
        notes.append({"level": "warn", "text": f"开销结构：子代理消耗占比 {sub_pct * 100:.1f}%，占主导。"})

    return notes


def extract_run_metrics(run_dir: Path, *, include_meta: bool = False) -> dict[str, Any]:
    meta_path = run_dir / "meta.json"
    if not meta_path.exists():
        return {}
    m = json.loads(meta_path.read_text(encoding="utf-8"))
    trace_path = run_dir / "workspace" / "trace.jsonl"
    gt = str(m.get("ground_truth") or "")
    gt_n = norm_text(gt)
    fc_flags: list[bool] = []
    first_fc_hit: Optional[int] = None
    first_hit_round: Optional[int] = None
    hit_urls: set[str] = set()
    round_num = 0
    fc_idx = 0
    sub_cnt = 0
    sub_tok = 0
    cache_hits = 0
    ctx_chars = 0

    if trace_path.exists():
        for ln in trace_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            try:
                ev = json.loads(ln)
            except Exception:
                continue
            t = ev.get("type")
            d = ev.get("data") or {}
            if t == "lead_turn":
                round_num = int(d.get("round") or round_num)
            elif t == "fetch":
                if str(d.get("fetcher") or "").startswith("cache:"):
                    cache_hits += 1
            elif t == "fetch_compress":
                fc_idx += 1
                fc_flags.append(bool(d.get("relevant")))
                blob = (
                    " ".join(map(str, d.get("bullets") or []))
                    + " "
                    + " ".join(map(str, d.get("quotes") or []))
                    + " "
                    + " ".join(map(str, d.get("aliases") or []))
                )
                ctx_chars += len(blob)
                if gt_n and gt_n in norm_text(blob):
                    hit_urls.add(str(d.get("url") or ""))
                    if first_fc_hit is None:
                        first_fc_hit = fc_idx
                        first_hit_round = round_num
            elif t == "subagent_end":
                sub_cnt += 1
                sub_tok += int(d.get("tokens") or 0)

    tok = m.get("tokens") or {}
    in_tok = int(tok.get("input_tokens") or 0)
    out_tok = int(tok.get("output_tokens") or 0)
    tot_tok = int(tok.get("total_tokens") or (in_tok + out_tok))
    cache_read = int(tok["cache_read_tokens"]) if "cache_read_tokens" in tok else None
    cost = estimate_cost_rmb(in_tok, out_tok, cache_read)

    cached_j = load_cached_judge_metrics(run_dir)
    rc_detail = cached_j.get("rc_detail")
    faith_detail = cached_j.get("faith_detail")
    rc_llm = rc_detail.get("score") if isinstance(rc_detail, dict) else None
    rc_llm_strict = rc_detail.get("strict") if isinstance(rc_detail, dict) else None
    faith = faith_detail.get("score") if isinstance(faith_detail, dict) else None
    cp_ap = round(context_precision_ap(fc_flags), 4)
    cp_rate = round(sum(fc_flags) / max(1, len(fc_flags)), 4)

    status = str(m.get("status") or "")
    em = bool(m.get("exact_match")) if m.get("exact_match") is not None else None
    sem = bool(m.get("semantic_match")) if m.get("semantic_match") is not None else None
    abstained = not str(m.get("final_answer") or "").strip()
    overshoot = bool(status == "budget_exhausted" and first_fc_hit is not None and em is True)
    lead_steps = int(m.get("lead_steps") or 0)
    rc_for_f1 = rc_llm if rc_llm is not None else (1.0 if first_fc_hit is not None else 0.0)

    row: dict[str, Any] = {
        "run_id": run_dir.name,
        "dataset": str((m.get("extra") or {}).get("dataset") or ""),
        "question_id": str(m.get("question_id") or ""),
        "version": str(m.get("app_version") or "untagged"),
        "has_ground_truth": bool(gt.strip()),
        "status": status,
        "em": em,
        "sem": sem,
        "abstained": abstained,
        "citation_ok": m.get("citation_ok"),
        "chain_complete": m.get("chain_complete"),
        "rc_str": 1.0 if first_fc_hit is not None else 0.0,
        "hit_unique_urls": len(hit_urls),
        "rc_llm": rc_llm,
        "rc_llm_strict": rc_llm_strict,
        "rc_detail": rc_detail,
        "cp_ap": cp_ap,
        "cp_rate": cp_rate,
        "fc_rel": sum(fc_flags),
        "fc_tot": len(fc_flags),
        "f1": round(f1_score(rc_for_f1, cp_ap) or 0.0, 4) if gt.strip() else None,
        "faith": faith,
        "faith_detail": faith_detail,
        "judge_tokens": int(cached_j.get("judge_tokens") or 0),
        "first_fc_hit": first_fc_hit,
        "first_hit_round": first_hit_round,
        "overshoot": overshoot,
        "lead_steps": lead_steps,
        "total_tool_calls": int(m.get("total_tool_calls") or 0),
        "sub_cnt": sub_cnt,
        "sub_tok": sub_tok,
        "sub_tok_pct": round(sub_tok / max(1, tot_tok), 4),
        "ctx_chars": ctx_chars,
        "cache_hits": cache_hits,
        "elapsed_s": round(float(m.get("elapsed_ms") or 0) / 1000.0, 2),
        "input_tokens": in_tok,
        "output_tokens": out_tok,
        "total_tokens": tot_tok,
        "cache_read_tokens": cache_read,
        "cost": cost,
        "final_answer": str(m.get("final_answer") or ""),
        "ground_truth": gt,
        "rationale": str(m.get("rationale") or ""),
    }
    row["analysis"] = build_run_analysis(row)
    if include_meta:
        row["_meta"] = m
    return row


async def run_and_cache_judge(run_dir: Path, llm: Any) -> dict[str, Any]:
    """对单次运行执行 RAGAS Context Recall + Faithfulness 核查并写入 workspace/eval_metrics.json。"""
    m = json.loads((run_dir / "meta.json").read_text(encoding="utf-8"))
    judge_tokens = 0

    def _sink(usage: dict[str, int]) -> None:
        nonlocal judge_tokens
        judge_tokens += int(usage.get("total_tokens") or 0)

    ev_rc, truncated = collect_retrieved_evidence(run_dir)
    rc_detail = await judge_context_recall(
        llm,
        str(m.get("question") or ""),
        str(m.get("ground_truth") or ""),
        ev_rc,
        _sink,
    )
    rc_detail["truncated"] = truncated

    ev_f, _ = load_cited_evidence(run_dir, m.get("citation_ids") or [])
    faith_detail = await judge_faithfulness(
        llm,
        str(m.get("question") or ""),
        str(m.get("final_answer") or ""),
        str(m.get("rationale") or ""),
        ev_f,
        _sink,
    )
    payload = {
        "rc_detail": rc_detail,
        "faith_detail": faith_detail,
        "judge_tokens": judge_tokens,
    }
    save_cached_judge_metrics(run_dir, payload)
    return extract_run_metrics(run_dir)
