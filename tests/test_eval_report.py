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
