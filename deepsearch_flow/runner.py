# -*- coding: utf-8 -*-
"""统一运行与批处理控制器（供 CLI 与 FastAPI Trace 工作台共用）：
- 单题运行 / 全量 11 题验收 / 按次数反复重跑 / 从任意旧运行断点续跑（不覆盖原存档）/ 停止整批
"""
from __future__ import annotations

import asyncio
import dataclasses
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional

from .config import FlowConfig, build_chat_llm
from .evaluator import classify_failure, judge_semantic_match, load_validation_set, normalized_answer_match, quasi_exact_match
from .events import TraceEmitter, utc_now_iso
from .graph import build_flow_runtime, restore_state_from_checkpoint
from .schemas import RunSummary, TokenTotals
from .skills import SkillRegistry
from .tools.citations import CitationRegistry
from .tools.fetch_tool import build_fetcher
from .tools.search_tool import build_multi_searcher
from .workspace import RunWorkspace


def _new_run_id(prefix: str) -> str:
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    return f"{stamp}_{prefix}_{uuid.uuid4().hex[:6]}"


async def execute_run(
    *,
    cfg: FlowConfig,
    question: str,
    question_id: str = "",
    ground_truth: str = "",
    run_id: Optional[str] = None,
    parent_run_id: str = "",
    resume_checkpoint_step: str = "",
    max_total_steps: Optional[int] = None,
    max_total_tool_calls: Optional[int] = None,
    lead_llm: Optional[Any] = None,
    flash_llm: Optional[Any] = None,
    mentor_llm: Optional[Any] = None,
    searcher: Optional[Any] = None,
    fetcher: Optional[Any] = None,
    cancel_event: Optional[asyncio.Event] = None,
    on_emitter: Optional[Callable[[TraceEmitter], None]] = None,
) -> RunSummary:
    rid = run_id or _new_run_id(question_id or "custom")
    ws = RunWorkspace(cfg.runs_dir, rid)
    ws.write_upload_readonly("question.txt", question)

    emitter = TraceEmitter(ws.trace_path, rid)
    if on_emitter is not None:
        on_emitter(emitter)

    summary = RunSummary(
        run_id=ws.run_id,
        question=question,
        question_id=question_id,
        ground_truth=ground_truth,
        status="running",
        created_at=utc_now_iso(),
        parent_run_id=parent_run_id,
        resumed_from_step=resume_checkpoint_step,
    )
    ws.save_meta(summary)
    emitter.emit(
        "run_start",
        span_id="run",
        agent="system",
        title=f"启动运行 {question_id or ws.run_id}" + (f" (续跑自 {resume_checkpoint_step})" if resume_checkpoint_step else ""),
        status="running",
        data={
            "question_id": question_id,
            "question": question,
            "parent_run_id": parent_run_id,
            "resumed_from_step": resume_checkpoint_step,
            "lead_model": cfg.lead_model.model,
            "flash_model": cfg.flash_model.model,
        },
    )

    from .middlewares import BudgetGuard

    guardrails_eff = cfg.guardrails
    if max_total_steps is not None or max_total_tool_calls is not None:
        guardrails_eff = dataclasses.replace(
            cfg.guardrails,
            max_total_steps=max(1, int(max_total_steps)) if max_total_steps is not None else cfg.guardrails.max_total_steps,
            max_total_tool_calls=max(1, int(max_total_tool_calls)) if max_total_tool_calls is not None else cfg.guardrails.max_total_tool_calls,
        )
    run_cfg = dataclasses.replace(cfg, guardrails=guardrails_eff)

    t0 = time.perf_counter()
    citations = CitationRegistry()
    tokens = TokenTotals()
    budget = BudgetGuard(run_cfg.guardrails, start_perf=t0)
    resume_node = "brief_plan"
    initial_state: dict[str, Any] = {"question": question}
    initial_hyp_checks = 0

    if parent_run_id and resume_checkpoint_step:
        parent_ws = RunWorkspace(cfg.runs_dir, parent_run_id)
        cp = parent_ws.load_checkpoint(resume_checkpoint_step)
        if cp is None:
            raise FileNotFoundError(f"找不到断点：{parent_run_id}/{resume_checkpoint_step}")
        copied = ws.copy_snapshots_from(parent_ws)
        citations = CitationRegistry(cp.get("citations") or [])
        tokens = TokenTotals.model_validate(cp.get("tokens") or {})
        budget_cp = cp.get("budget") or {}
        budget.lead_steps = int(budget_cp.get("lead_steps") or 0)
        budget.tool_calls = int(budget_cp.get("tool_calls") or 0)
        initial_hyp_checks = int(cp.get("hypothesis_checks") or 0)
        resume_node = str(cp.get("next_node") or "lead_agent")
        initial_state = dict(restore_state_from_checkpoint(cp))
        emitter.emit(
            "checkpoint_restored",
            parent_id="run",
            agent="system",
            title=f"已从 {parent_run_id}/{resume_checkpoint_step} 恢复（复制 {copied} 份搜索快照）",
            status="ok",
            data={"next_node": resume_node, "copied_snapshots": copied, "restored_citations": len(citations.all_records())},
        )

    try:
        lead_model = lead_llm or build_chat_llm(cfg.lead_model)
        flash_model = flash_llm or build_chat_llm(cfg.flash_model)
        mentor_model = mentor_llm or (
            lead_model
            if (cfg.mentor_model is None or cfg.mentor_model == cfg.lead_model)
            else build_chat_llm(cfg.mentor_model)
        )
        multi_searcher = searcher or build_multi_searcher(cfg.retrieval)
        doc_fetcher = fetcher or build_fetcher(cfg.retrieval)
        skills = SkillRegistry(cfg.skills_dir)

        graph, metrics = build_flow_runtime(
            cfg=run_cfg,
            lead_llm=lead_model,
            flash_llm=flash_model,
            mentor_llm=mentor_model,
            searcher=multi_searcher,
            fetcher=doc_fetcher,
            skills=skills,
            citations=citations,
            workspace=ws,
            emitter=emitter,
            budget=budget,
            tokens=tokens,
            cancel_event=cancel_event,
            resume_from_node=resume_node,
            initial_hypothesis_checks=initial_hyp_checks,
        )
        final_state = await graph.ainvoke(initial_state)

        summary.final_answer = str(final_state.get("final_answer") or "").strip()
        summary.rationale = str(final_state.get("rationale") or "").strip()
        summary.citation_ids = list(final_state.get("citation_ids") or [])
        summary.constraint_checklist = list(final_state.get("constraint_checklist") or [])
        summary.hypotheses = list(final_state.get("hypotheses") or [])
        summary.rejected_clues = list(final_state.get("rejected_clues") or [])
        summary.revision_log = list(final_state.get("revision_log") or [])
        summary.mentor_reviews = list(final_state.get("mentor_reviews") or [])
        summary.hypothesis_checks = int(metrics.get("hypothesis_checks") or 0)
        summary.chain_complete = bool(final_state.get("chain_complete", False))
        summary.status = "budget_exhausted" if final_state.get("budget_reason") else "completed"
        summary.lead_steps = budget.lead_steps
        summary.total_tool_calls = budget.tool_calls
        summary.subagent_runs = metrics["subagent_runs"]
        summary.dangling_repairs = metrics["dangling_repairs"]
        summary.source_error_events = metrics["source_error_events"]
        summary.tokens = tokens
        if ground_truth:
            summary.exact_match = quasi_exact_match(summary.final_answer, ground_truth)
            summary.normalized_match = normalized_answer_match(summary.final_answer, ground_truth)
            if summary.exact_match or summary.normalized_match:
                summary.semantic_match = True
            else:
                summary.semantic_match = await judge_semantic_match(
                    flash_model,
                    question=question,
                    pred=summary.final_answer,
                    ground_truth=ground_truth,
                    token_sink=tokens.add,
                )
        summary.citation_ok = citations.has_valid_citations(summary.citation_ids)
        summary.failure_category = classify_failure(summary=summary, citations=citations)
    except asyncio.CancelledError:
        summary.status = "stopped"
        summary.error = "stopped_by_user"
        summary.failure_category = "stopped"
    except Exception as exc:
        summary.status = "failed"
        summary.error = f"{type(exc).__name__}: {exc}"
        summary.failure_category = "runtime_error"

    summary.elapsed_ms = int((time.perf_counter() - t0) * 1000)
    summary.finished_at = utc_now_iso()
    ws.save_outputs(summary=summary, citations=citations.all_records())
    emitter.emit(
        "run_end",
        span_id="run",
        agent="system",
        title=f"结束 [{summary.status}]" + (f" · 答案: {summary.final_answer[:32]}" if summary.final_answer else ""),
        status="ok" if summary.status == "completed" else ("warn" if summary.status in ("stopped", "budget_exhausted") else "error"),
        elapsed_ms=summary.elapsed_ms,
        data=summary.model_dump(),
    )
    return summary


class BatchManager:
    """后台任务调度器：保证不重叠提交、支持按次数重跑 / 11 题批跑 / 断点续跑 / 一键停止。"""

    def __init__(self, cfg: FlowConfig):
        self.cfg = cfg
        self._lock = threading.Lock()
        self.active_task: Optional[asyncio.Task] = None
        self.cancel_event: Optional[asyncio.Event] = None
        self.active_run_id: str = ""
        self.active_emitter: Optional[TraceEmitter] = None
        self.batch_info: dict[str, Any] = {"running": False, "queued": 0, "done": 0, "total": 0, "label": ""}

    def is_running(self) -> bool:
        return self.active_task is not None and not self.active_task.done()

    def stop(self) -> bool:
        if self.cancel_event is not None:
            self.cancel_event.set()
        if self.active_task is not None and not self.active_task.done():
            self.active_task.cancel()
            return True
        return False

    def list_runs(self) -> list[dict[str, Any]]:
        if not self.cfg.runs_dir.exists():
            return []
        rows: list[dict[str, Any]] = []
        for meta_path in sorted(self.cfg.runs_dir.glob("*/meta.json"), key=lambda p: p.stat().st_mtime, reverse=True):
            try:
                summary = RunSummary.model_validate_json(meta_path.read_text(encoding="utf-8"))
                ws = RunWorkspace(self.cfg.runs_dir, summary.run_id)
                row = summary.model_dump()
                row["checkpoints"] = ws.list_checkpoints()
                rows.append(row)
            except Exception:
                continue
        return rows

    def start_jobs(self, jobs: list[dict[str, Any]], label: str = "") -> dict[str, Any]:
        if self.is_running():
            raise RuntimeError("当前已有批次正在运行，请先停止或等待结束。")
        self.cancel_event = asyncio.Event()
        self.batch_info = {"running": True, "done": 0, "total": len(jobs), "label": label, "run_ids": []}

        async def _worker() -> None:
            try:
                for job in jobs:
                    if self.cancel_event is not None and self.cancel_event.is_set():
                        break
                    def _hook(em: TraceEmitter) -> None:
                        self.active_run_id = em.run_id
                        self.active_emitter = em

                    summary = await execute_run(
                        cfg=self.cfg,
                        question=job["question"],
                        question_id=job.get("question_id", ""),
                        ground_truth=job.get("ground_truth", ""),
                        parent_run_id=job.get("parent_run_id", ""),
                        resume_checkpoint_step=job.get("resume_checkpoint_step", ""),
                        max_total_steps=job.get("max_total_steps"),
                        max_total_tool_calls=job.get("max_total_tool_calls"),
                        cancel_event=self.cancel_event,
                        on_emitter=_hook,
                    )
                    self.batch_info["done"] += 1
                    self.batch_info["run_ids"].append(summary.run_id)
            finally:
                self.batch_info["running"] = False

        self.active_task = asyncio.create_task(_worker())
        return dict(self.batch_info)


def load_questions(cfg: FlowConfig) -> list[dict[str, str]]:
    return load_validation_set(cfg.data_dir / "validation.jsonl")
