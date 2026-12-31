# -*- coding: utf-8 -*-
"""5 层离线报表与 cache_read_tokens 提取单测。"""
from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace

from deepsearch_flow.config import extract_token_usage
from deepsearch_flow.schemas import TokenTotals

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "eval_report.py"
_SPEC = importlib.util.spec_from_file_location("eval_report", _SCRIPT)
eval_report = importlib.util.module_from_spec(_SPEC)
assert _SPEC and _SPEC.loader
_SPEC.loader.exec_module(eval_report)


def test_extract_token_usage_cache_read_sources() -> None:
    r1 = SimpleNamespace(
        usage_metadata={
            "input_tokens": 100,
            "output_tokens": 20,
            "total_tokens": 120,
            "input_token_details": {"cache_read": 60},
        },
        response_metadata={},
    )
    assert extract_token_usage(r1) == {
        "input_tokens": 100,
        "output_tokens": 20,
        "total_tokens": 120,
        "cache_read_tokens": 60,
    }

    r2 = SimpleNamespace(
        usage_metadata=None,
        response_metadata={
            "token_usage": {
                "prompt_tokens": 200,
                "completion_tokens": 30,
                "total_tokens": 230,
                "prompt_cache_hit_tokens": 250,  # clamped to prompt_tokens
            }
        },
    )
    assert extract_token_usage(r2)["cache_read_tokens"] == 200

    totals = TokenTotals()
    totals.add(extract_token_usage(r1))
    totals.add(extract_token_usage(r2))
    assert totals.cache_read_tokens == 260
    assert totals.input_tokens == 300


def test_eval_report_helpers_and_exact_counts() -> None:
    # [True, False, True] -> (1/1 + 2/3) / 2 = 5/6
    assert abs(eval_report.context_precision_ap([True, False, True]) - (5.0 / 6.0)) < 1e-9
    assert eval_report.context_precision_ap([False, False]) == 0.0
    assert abs(eval_report.f1_score(0.8, 0.8) - 0.8) < 1e-9
    assert eval_report.f1_score(0.0, 0.0) == 0.0

    sup, tot = eval_report.count_verdicts(
        [{"claim": "a", "supported": True}, {"claim": "b", "supported": False}, {"claim": "c", "supported": True}]
    )
    assert (sup, tot) == (2, 3)

    exact = eval_report.estimate_cost_rmb(1_000_000, 100_000, cache_read_tokens=500_000)
    assert exact["exact"] is True
    assert abs(exact["rmb"] - (0.5 * 1.0 + 0.5 * 0.02 + 0.1 * 4.0)) < 1e-9

    est = eval_report.estimate_cost_rmb(1_000_000, 100_000, cache_read_tokens=None)
    assert est["exact"] is False
    assert est["rmb_high"] > est["rmb_low"]


def test_aggregate_rows_kv_cache_macro_and_micro() -> None:
    def _row(inp: int, hit, url_cache: int = 0):
        return {
            "em": True,
            "sem": True,
            "abstained": False,
            "rc_str": 1.0,
            "rc_llm": None,
            "rc_llm_strict": None,
            "cp_ap": 1.0,
            "cp_rate": 1.0,
            "faith": None,
            "faith_detail": None,
            "status": "completed",
            "overshoot": False,
            "lead_steps": 3,
            "total_tool_calls": 10,
            "sub_cnt": 2,
            "sub_tok_pct": 0.5,
            "cache_hits": url_cache,
            "elapsed_s": 10.0,
            "input_tokens": inp,
            "total_tokens": inp + 10,
            "cache_read_tokens": hit,
            "cost": eval_report.estimate_cost_rmb(inp, 10, cache_read_tokens=hit),
        }

    # Row 1: 100/200 = 0.5; Row 2: 200/1000 = 0.2; Row 3: None (ignored)
    agg = eval_report.aggregate_rows([_row(200, 100), _row(1000, 200), _row(500, None)])
    assert agg["kv_cache_count"] == 2
    assert abs(agg["kv_cache_macro"] - 0.35) < 1e-9
    assert abs(agg["kv_cache_micro"] - (300 / 1200)) < 1e-9
    assert abs(agg["avg_cache_read_tokens"] - 150.0) < 1e-9
    md = eval_report.format_markdown_summary(agg, label="kv-test")
    assert "**KV Cache**" in md
    assert "url_cache" in md
