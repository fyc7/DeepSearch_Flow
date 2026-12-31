# -*- coding: utf-8 -*-
"""核心 Pydantic 数据契约（v0.4.0）：
- 只读硬约束（hard_constraints）与待验猜测（hypotheses）彻底分离
- 去掉复杂的“临时简报副本/质疑机制”，改为轻量猜测核验（pending → verified / discarded）
- 保留：SearchBatch 报错透传、重排打分、实证别名、可核验引用与证据链完备性门禁
"""
from __future__ import annotations

from typing import Any, Literal, Optional

from pydantic import BaseModel, Field, PrivateAttr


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
    page_type: str = ""   # article / official / paper / wiki / catalog / shop / homepage / ad
    coverage: str = ""    # both / single / none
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
    _source_ref: str = PrivateAttr(default="")


class CitationRecord(BaseModel):
    """可核验引用表中的一条凭证。"""
    id: str  # 例如 "C1"
    url: str
    title: str = ""
    quote: str = ""
    claim_hint: str = ""
    source_agent: str = ""
    verified: bool = False
    fetcher: str = ""
    quality: str = "ok"


class CompressedEvidence(BaseModel):
    _model_text: str = PrivateAttr(default="")
    url: str
    title: str = ""
    bullets: list[str] = Field(default_factory=list)
    aliases: list[str] = Field(default_factory=list)
    quotes: list[str] = Field(default_factory=list)
    relevant: bool = True


class HypothesisItem(BaseModel):
    """模型给出的待验猜测（方案 B）：核验前不算事实，严禁当成下游前提。
    - verified：拿到直接原文 [C#] 证实
    - discarded：拿到确凿冲突原文 [C#] 证伪（否则代码禁止标 discarded）
    - pending：未证实也无确凿反证，附 rewrite_queries 供改写扩展重试
    - deferred：复合猜测拆分后暂放的未证实子项（≠ 证伪），遇新线索可自动唤起
    - stale：达到核验上限（3 次）仍未决，暂停追查但不等于证伪
    """
    id: str  # 例如 "H1"
    claim: str
    parent_id: str = ""
    depends_on: list[str] = Field(default_factory=list)  # 结论实际依赖的前提，区别于拆分来源 parent_id
    review_required: bool = False  # 上游有变，等待关联复核
    needs_relevance_check: bool = False  # 事实成立，与本题的关联仍待核对
    proposed_by: Literal["lead", "mentor"] = "lead"
    mapped_constraint: str = ""
    suggested_query: str = ""
    confidence: int = 3       # 1~5 把握度
    scope_reduction: int = 3  # 1~5 消元力（验证后能排除多少候选范围）
    verifiability: int = 3    # 1~5 可验证性（是否有明确可搜锚点/易枚举）
    score_reason: str = ""
    demote_count: int = 0     # 被老师标疑降级的累计次数（>=2 自动搁置 stale 防反复拉扯）
    status: Literal["pending", "verified", "discarded", "stale", "deferred"] = "pending"
    attempts: int = 0
    max_attempts: int = 3
    retry_priority: bool = False
    rewrite_queries: list[str] = Field(default_factory=list)
    evidence: str = ""
    citation_ids: list[str] = Field(default_factory=list)


class ConstraintCheck(BaseModel):
    """证据链完备性门禁中的单条硬约束核对记录。"""
    constraint: str
    status: Literal["verified", "unverified"] = "unverified"
    evidence: str = ""
    citation_id: str = ""


class ResearchBrief(BaseModel):
    """硬约束与猜测彻底分家：hard_constraints 为只读铁律，hypotheses 默认 pending 待验。"""
    core_question: str = ""
    answer_format: str = "短客观答案"
    target_ref: str = ""
    entities: list[dict[str, str]] = Field(default_factory=list)
    hard_constraints: list[str] = Field(default_factory=list)
    hypotheses: list[HypothesisItem] = Field(default_factory=list)
    plan_steps: list[str] = Field(default_factory=list)
    done_criteria: list[str] = Field(default_factory=list)


class SubagentResult(BaseModel):
    """子代理隔离隔间返回给 Lead Agent 的简洁结构化成果。"""
    task_id: str
    agent_type: Literal["explorer", "verifier"]
    instruction: str
    context_mode: Literal["isolated", "snapshot"] = "isolated"
    status: Literal["ok", "timed_out", "error", "no_evidence", "budget_blocked"] = "ok"
    summary: str = ""
    candidates: list[str] = Field(default_factory=list)
    aliases: dict[str, list[str]] = Field(default_factory=dict)
    verdict: Optional[Literal["supported", "rejected", "insufficient"]] = None
    citation_ids: list[str] = Field(default_factory=list)
    source_errors: dict[str, str] = Field(default_factory=dict)
    tool_calls: int = 0
    executed_queries: list[str] = Field(default_factory=list)
    tokens: int = 0
    elapsed_ms: int = 0
    error: str = ""


class TokenTotals(BaseModel):
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    cache_read_tokens: int = 0

    def add(self, usage: dict[str, int]) -> None:
        self.input_tokens += int(usage.get("input_tokens") or 0)
        self.output_tokens += int(usage.get("output_tokens") or 0)
        self.total_tokens += int(usage.get("total_tokens") or 0)
        self.cache_read_tokens += int(usage.get("cache_read_tokens") or 0)


class RunSummary(BaseModel):
    run_id: str
    question: str
    question_id: str = ""
    ground_truth: str = ""
    status: Literal["queued", "running", "completed", "failed", "stopped", "budget_exhausted", "interrupted"] = "queued"
    final_answer: str = ""
    rationale: str = ""
    citation_ids: list[str] = Field(default_factory=list)
    chain_complete: Optional[bool] = None
    constraint_checklist: list[dict[str, Any]] = Field(default_factory=list)
    hypotheses: list[dict[str, Any]] = Field(default_factory=list)
    rejected_clues: list[dict[str, Any]] = Field(default_factory=list)
    revision_log: list[dict[str, Any]] = Field(default_factory=list)
    mentor_reviews: list[dict[str, Any]] = Field(default_factory=list)
    hypothesis_checks: int = 0
    exact_match: Optional[bool] = None
    normalized_match: Optional[bool] = None
    semantic_match: Optional[bool] = None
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
    app_version: str = ""
    error: str = ""
    extra: dict[str, Any] = Field(default_factory=dict)
