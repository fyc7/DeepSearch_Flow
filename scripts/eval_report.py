# -*- coding: utf-8 -*-
"""5 层主流 DeepSearch 指标离线评估与跨版本对照报表脚本（复用 deepsearch_flow.metrics）。"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any, Optional

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from deepsearch_flow.metrics import (
    context_precision_ap,
    count_verdicts,
    estimate_cost_rmb,
    extract_run_metrics,
    f1_score,
    run_and_cache_judge,
)


def aggregate_rows(rows: list[dict[str, Any]]) -> dict[str, Any]:
    n = len(rows)
    if n == 0:
        return {"count": 0}
    em_vals = [1.0 if r["em"] else 0.0 for r in rows if r["em"] is not None]
    sem_vals = [1.0 if r["sem"] else 0.0 for r in rows if r["sem"] is not None]
    rc_str_mean = sum(r["rc_str"] for r in rows) / n
    rc_llm_vals = [r["rc_llm"] for r in rows if r["rc_llm"] is not None]
    rc_llm_strict_vals = [r["rc_llm_strict"] for r in rows if r["rc_llm_strict"] is not None]
    cp_ap_mean = sum(r["cp_ap"] for r in rows) / n
    cp_rate_mean = sum(r["cp_rate"] for r in rows) / n
    faith_vals = [r["faith"] for r in rows if r["faith"] is not None]
    faith_sup = sum((r["faith_detail"] or {}).get("supported", 0) for r in rows if r["faith_detail"])
    faith_tot = sum((r["faith_detail"] or {}).get("total", 0) for r in rows if r["faith_detail"])

    rc_primary = (sum(rc_llm_vals) / len(rc_llm_vals)) if rc_llm_vals else rc_str_mean
    exact_cost_all = all(r["cost"]["exact"] for r in rows)
    kv_rows = [
        r for r in rows
        if r.get("cache_read_tokens") is not None and int(r.get("input_tokens") or 0) > 0
    ]
    kv_rates = [
        max(0, min(int(r["cache_read_tokens"]), int(r["input_tokens"]))) / int(r["input_tokens"])
        for r in kv_rows
    ]
    kv_tot_hit = sum(max(0, min(int(r["cache_read_tokens"]), int(r["input_tokens"]))) for r in kv_rows)
    kv_tot_in = sum(int(r["input_tokens"]) for r in kv_rows)
    return {
        "count": n,
        "em_mean": round(sum(em_vals) / len(em_vals), 4) if em_vals else None,
        "sem_mean": round(sum(sem_vals) / len(sem_vals), 4) if sem_vals else None,
        "abstain_rate": round(sum(1 for r in rows if r["abstained"]) / n, 4),
        "rc_str_mean": round(rc_str_mean, 4),
        "rc_llm_mean": round(sum(rc_llm_vals) / len(rc_llm_vals), 4) if rc_llm_vals else None,
        "rc_llm_strict_mean": round(sum(rc_llm_strict_vals) / len(rc_llm_strict_vals), 4) if rc_llm_strict_vals else None,
        "cp_ap_mean": round(cp_ap_mean, 4),
        "cp_rate_mean": round(cp_rate_mean, 4),
        "f1_dataset": round(f1_score(rc_primary, cp_ap_mean) or 0.0, 4),
        "faith_macro": round(sum(faith_vals) / len(faith_vals), 4) if faith_vals else None,
        "faith_micro": round(faith_sup / faith_tot, 4) if faith_tot else None,
        "faith_sup": faith_sup,
        "faith_tot": faith_tot,
        "completed_em_rate": round(sum(1 for r in rows if r["status"] == "completed" and r["em"] is True) / n, 4),
        "budget_exhausted_rate": round(sum(1 for r in rows if r["status"] == "budget_exhausted") / n, 4),
        "overshoot_rate": round(sum(1 for r in rows if r["overshoot"]) / n, 4),
        "avg_steps": round(sum(r["lead_steps"] for r in rows) / n, 2),
        "avg_tools": round(sum(r["total_tool_calls"] for r in rows) / n, 2),
        "avg_subagents": round(sum(r["sub_cnt"] for r in rows) / n, 2),
        "avg_sub_tok_pct": round(sum(r["sub_tok_pct"] for r in rows) / n, 4),
        "avg_cache_hits": round(sum(r["cache_hits"] for r in rows) / n, 2),
        "avg_latency_s": round(sum(r["elapsed_s"] for r in rows) / n, 2),
        "total_latency_s": round(sum(r["elapsed_s"] for r in rows), 2),
        "avg_tokens": round(sum(r["total_tokens"] for r in rows) / n, 1),
        "kv_cache_count": len(kv_rows),
        "kv_cache_macro": round(sum(kv_rates) / len(kv_rates), 4) if kv_rates else None,
        "kv_cache_micro": round(kv_tot_hit / kv_tot_in, 4) if kv_tot_in else None,
        "avg_cache_read_tokens": round(kv_tot_hit / len(kv_rows), 1) if kv_rows else None,
        "cost_exact_all": exact_cost_all,
        "avg_cost_low_rmb": round(sum(r["cost"]["rmb_low"] for r in rows) / n, 4),
        "avg_cost_high_rmb": round(sum(r["cost"]["rmb_high"] for r in rows) / n, 4),
    }


def select_runs(
    runs_dir: Path,
    *,
    dataset: str = "",
    version: str = "",
    latest_per_qid: bool = False,
) -> list[Path]:
    matched: list[tuple[str, str, Path]] = []
    for p in sorted(runs_dir.iterdir()):
        if not p.is_dir():
            continue
        mp = p / "meta.json"
        if not mp.exists():
            continue
        try:
            m = json.loads(mp.read_text(encoding="utf-8"))
        except Exception:
            continue
        if m.get("status") not in ("completed", "budget_exhausted"):
            continue
        ds = str((m.get("extra") or {}).get("dataset") or "")
        ver = str(m.get("app_version") or "untagged")
        if dataset and ds != dataset:
            continue
        if version and ver != version:
            continue
        matched.append((str(m.get("question_id") or p.name), p.name, p))
    if not latest_per_qid:
        return [x[2] for x in matched]
    latest: dict[str, tuple[str, Path]] = {}
    for qid, name, p in matched:
        if qid not in latest or name > latest[qid][0]:
            latest[qid] = (name, p)
    return [latest[k][1] for k in sorted(latest.keys())]


def format_markdown_summary(agg: dict[str, Any], *, label: str) -> str:
    def pct(v: Optional[float]) -> str:
        return "N/A" if v is None else f"{v * 100:.1f}%"

    def f3(v: Optional[float]) -> str:
        return "N/A" if v is None else f"{v:.3f}"

    cost_txt = (
        f"¥{agg['avg_cost_low_rmb']:.3f}/题（实测缓存计价，闲时）"
        if agg["cost_exact_all"]
        else f"¥{agg['avg_cost_low_rmb']:.3f}~{agg['avg_cost_high_rmb']:.3f}/题（闲时估算，缺 cache_read）"
    )
    return "\n".join(
        [
            f"### {label}（N={agg['count']}）",
            "",
            "| 层级 | 核心指标 | 数据集平均值 |",
            "|---|---|---|",
            f"| 1. 终局 | **EM**（附：Semantic / 拒答率） | **{pct(agg['em_mean'])}**（`{pct(agg['sem_mean'])}` / 拒答 `{pct(agg['abstain_rate'])}`） |",
            f"| 2. 检索 | **RC**（LLM 充分性 / 严格全达 / 字符串代理） | **{f3(agg['rc_llm_mean'])}**（全达 `{pct(agg['rc_llm_strict_mean'])}` / 字符串 `{pct(agg['rc_str_mean'])}`） |",
            f"| 2. 检索 | **Context Precision**（AP / 原始命中率） | **{f3(agg['cp_ap_mean'])}**（`{pct(agg['cp_rate_mean'])}`） |",
            f"| 2. 检索 | **F1**（数据集汇总） | **{f3(agg['f1_dataset'])}** |",
            f"| 3. 忠实度 | **Faithfulness**（宏均 / 微均） | **{f3(agg['faith_macro'])}**（`{agg['faith_sup']}/{agg['faith_tot']} = {f3(agg['faith_micro'])}`） |",
            f"| 4. 轨迹 | **Correct Stopping**（答对即停 / 耗尽 / 过冲） | `{pct(agg['completed_em_rate'])}` / `{pct(agg['budget_exhausted_rate'])}` / `{pct(agg['overshoot_rate'])}` |",
            f"| 4. 轨迹 | **Utility & Compactness**（轮 / 工具 / 子代理 / 子Tok% / url_cache） | `{agg['avg_steps']}` / `{agg['avg_tools']}` / `{agg['avg_subagents']}` / `{pct(agg['avg_sub_tok_pct'])}` / `{agg['avg_cache_hits']}` |",
            f"| 5. 效率 | **延迟**（均 / 总） | **{agg['avg_latency_s']:.1f}s**（总 `{agg['total_latency_s']:.1f}s`） |",
            f"| 5. 效率 | **成本**（均 Token / 均单价） | `{agg['avg_tokens']:,.0f}` / **{cost_txt}** |",
            (
                f"| 5. 效率 | **KV Cache**（宏均 / 微均 / 均命中 Token） | **{pct(agg['kv_cache_macro'])}**（微均 `{pct(agg['kv_cache_micro'])}` / 均 `{agg['avg_cache_read_tokens']:,.0f}` tok, `n={agg['kv_cache_count']}`） |"
                if agg.get("kv_cache_macro") is not None
                else "| 5. 效率 | **KV Cache**（宏均 / 微均 / 均命中 Token） | `N/A`（缺 `cache_read_tokens`） |"
            ),
        ]
    )


async def run_report(args: argparse.Namespace) -> dict[str, Any]:
    run_dirs = select_runs(
        REPO_ROOT / "runs",
        dataset=args.dataset,
        version=args.version,
        latest_per_qid=args.latest_per_qid,
    )
    rows: list[dict[str, Any]] = []
    judge_tokens = 0
    llm = None
    if args.judge and run_dirs:
        from deepsearch_flow.config import build_chat_llm, load_config

        cfg = load_config()
        llm = build_chat_llm(cfg.flash_model)

    for d in run_dirs:
        if llm is not None:
            row = extract_run_metrics(d)
            if args.force_judge or row.get("rc_llm") is None or row.get("faith") is None:
                row = await run_and_cache_judge(d, llm)
                judge_tokens += int(row.get("judge_tokens") or 0)
        else:
            row = extract_run_metrics(d)
        rows.append(row)

    agg = aggregate_rows(rows)
    label = f"dataset={args.dataset or 'all'} version={args.version or ('latest' if args.latest_per_qid else 'all')}"
    print(format_markdown_summary(agg, label=label))
    if args.judge:
        print(f"\n（本次新增离线判分消耗 Token：{judge_tokens:,}；单题结果已缓存至各运行 workspace/eval_metrics.json）")

    payload = {"label": label, "judge_tokens": judge_tokens, "aggregate": agg, "rows": rows}
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"已保存：{out_path}")
    return payload


def main() -> None:
    parser = argparse.ArgumentParser(description="5 层主流 DeepSearch 指标离线报表")
    parser.add_argument("--dataset", default="", help="筛选 meta.extra.dataset（如 gaia_val_5）")
    parser.add_argument("--version", default="", help="筛选 app_version（如 v0.8.8）")
    parser.add_argument("--latest-per-qid", action="store_true", help="每题只取最新一次运行")
    parser.add_argument("--judge", action="store_true", help="补算并缓存 RAGAS Context Recall 与 Faithfulness")
    parser.add_argument("--force-judge", action="store_true", help="忽略已有缓存重新跑 Judge")
    parser.add_argument("--out", default="", help="导出 JSON 结果路径")
    args = parser.parse_args()
    asyncio.run(run_report(args))


if __name__ == "__main__":
    main()
