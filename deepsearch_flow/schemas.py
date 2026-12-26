# -*- coding: utf-8 -*-
"""核心 Pydantic 数据契约：显式区分报错/零结果、重排打分、实证别名、事务式简报副本与证据链门禁。"""
from __future__ import annotations

from typing import Any, Literal, Optional

from pydantic import BaseModel, Field


class SearchResult(BaseModel):
    title: str
    url: str
    snippet: Optional[str] = None
    source: str = ""


class RankedSearchResult(BaseModel):
    title: str
    url: str
    snippet: str = ""
    source: str = ""
    score: float = 0.0
    reason: str = ""
    kept: bool = True


class SearchBatch(BaseModel):
    """一次多源搜索的完整回执（绝不把搜索源报错静默吞成空列表）。"""
    query: str
    results: list[SearchResult] = Field(default_factory=list)
    source_counts: dict[str, int] = Field(default_factory=dict)
    source_errors: dict[str, str] = Field(default_factory=dict)
    empty_reason: Literal["ok", "no_results", "all_sources_failed", "partial_failure_empty"] = "ok"
    from_cache: bool = False
    elapsed_ms: int = 0


class Document(BaseModel):
    url: str
    title: str = ""
    content: str = ""
    fetcher: str = ""
    quality: str = "ok"


class CitationRecord(BaseModel):
    """可核验引用表中的一条凭证。"""
    id: str  # 例如 "C1"
    url: str
    title: str = ""
    quote: str = ""
    claim_hint: str = ""
    source_agent: str = ""
    verified: bool = False


class CompressedEvidence(BaseModel):
    url: str
    title: str = ""
    bullets: list[str] = Field(default_factory=list)
    aliases: list[str] = Field(default_factory=list)
    quotes: list[str] = Field(default_factory=list)
    relevant: bool = True


class BriefDraft(BaseModel):
    """临时简报副本：多次尝试或出现冲突时派生，经实证验证通过才写回主简报，否则丢弃。"""
    draft_id: str
    target_assumption: str
    new_hypothesis: str
    reason: str = ""
    status: Literal["testing", "committed", "discarded"] = "testing"
    evidence_cids: list[str] = Field(default_factory=list)
    resolution: str = ""


class ConstraintCheck(BaseModel):
    """证据链完备性门禁中的单条硬约束核对记录。"""
    constraint: str
    status: Literal["verified", "unverified"] = "unverified"
    evidence: str = ""
    citation_id: str = ""


class ResearchBrief(BaseModel):
    """带版本号的可质疑研究简报（仅当临时副本取得实证后才写回升级版本）。"""
    version: int = 1
    core_question: str = ""
    answer_format: str = "短客观答案"
    hard_constraints: list[str] = Field(default_factory=list)
    initial_clues: list[str] = Field(default_factory=list)
    plan_steps: list[str] = Field(default_factory=list)
    done_criteria: list[str] = Field(default_factory=list)
    revision_history: list[dict[str, Any]] = Field(default_factory=list)


class SubagentResult(BaseModel):
    """子代理隔离隔间返回给 Lead Agent 的简洁结构化成果。"""
    task_id: str
    agent_type: Literal["explorer", "verifier"]
    instruction: str
    context_mode: Literal["isolated", "snapshot"] = "isolated"
    draft_id: str = ""
    status: Literal["ok", "timed_out", "error", "no_evidence", "budget_blocked"] = "ok"
    summary: str = ""
    candidates: list[str] = Field(default_factory=list)
    aliases: dict[str, list[str]] = Field(default_factory=dict)
    verdict: Optional[Literal["supported", "rejected", "insufficient", "premise_conflict"]] = None
    citation_ids: list[str] = Field(default_factory=list)
    source_errors: dict[str, str] = Field(default_factory=dict)
    tool_calls: int = 0
    tokens: int = 0
    elapsed_ms: int = 0
    error: str = ""


class TokenTotals(BaseModel):
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0

    def add(self, usage: dict[str, int]) -> None:
        self.input_tokens += int(usage.get("input_tokens") or 0)
        self.output_tokens += int(usage.get("output_tokens") or 0)
        self.total_tokens += int(usage.get("total_tokens") or 0)


class RunSummary(BaseModel):
    run_id: str
    question: str
    question_id: str = ""
    ground_truth: str = ""
    status: Literal["queued", "running", "completed", "failed", "stopped", "budget_exhausted"] = "queued"
    final_answer: str = ""
    rationale: str = ""
    citation_ids: list[str] = Field(default_factory=list)
    chain_complete: Optional[bool] = None
    constraint_checklist: list[dict[str, Any]] = Field(default_factory=list)
    brief_version: int = 1
    committed_revisions: int = 0
    exact_match: Optional[bool] = None
    citation_ok: Optional[bool] = None
    failure_category: str = ""
    lead_steps: int = 0
    total_tool_calls: int = 0
    subagent_runs: int = 0
    dangling_repairs: int = 0
    source_error_events: int = 0
    tokens: TokenTotals = Field(default_factory=TokenTotals)
    elapsed_ms: int = 0
    created_at: str = ""
    finished_at: str = ""
    parent_run_id: str = ""
    resumed_from_step: str = ""
    error: str = ""
    extra: dict[str, Any] = Field(default_factory=dict)
