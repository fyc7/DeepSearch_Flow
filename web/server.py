# -*- coding: utf-8 -*-
"""FastAPI + SSE 三栏 Trace 工作台后端（默认仅绑定 127.0.0.1）。"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import re
import shutil
import stat
from typing import Optional

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from deepsearch_flow.config import PROJECT_ROOT, build_chat_llm, load_config
from deepsearch_flow.evaluator import load_old_baseline_summary
from deepsearch_flow.events import load_trace_events
from deepsearch_flow.events import TraceEmitter, utc_now_iso
from deepsearch_flow.metrics import extract_run_metrics, run_and_cache_judge
from deepsearch_flow.runner import BatchManager, infer_run_version, load_questions, load_version_lineage, resolve_app_version
from deepsearch_flow.workspace import RunWorkspace

STATIC_DIR = Path(__file__).resolve().parent / "static"
OLD_BASELINE_RUNS = PROJECT_ROOT.parent / "DeepSearch_Agent" / "runs"

cfg = load_config(require_api_key=False)
manager = BatchManager(cfg)


def _rmtree_force(path: Path) -> None:
    """Windows 下删除含只读上传文件（uploads/question.txt）的运行目录。"""
    def _on_exc(func, target, _exc):
        os.chmod(target, stat.S_IWRITE)
        func(target)

    shutil.rmtree(path, onexc=_on_exc)


def mark_stale_running_runs(runs_dir: Path, active_run_id: str = "") -> int:
    """服务启动时自动删除已中断（interrupted）或进程已退出的遗留 running 目录；若被子运行引用为 parent_run_id 则保留并标 interrupted。"""
    if not runs_dir.exists():
        return 0
    parent_ids: set[str] = set()
    entries: list[tuple[Path, object]] = []
    for p in sorted(runs_dir.iterdir()):
        if not p.is_dir():
            continue
        ws = RunWorkspace(runs_dir, p.name)
        meta = ws.load_meta()
        if meta is None:
            continue
        entries.append((p, meta))
        if meta.parent_run_id:
            parent_ids.add(meta.parent_run_id)
    changed = 0
    for p, meta in entries:
        if p.name == active_run_id or meta.status not in ("running", "interrupted"):
            continue
        if p.name in parent_ids:
            if meta.status == "running":
                ws = RunWorkspace(runs_dir, p.name)
                ws.save_meta(
                    meta.model_copy(
                        update={
                            "status": "interrupted",
                            "error": meta.error or "服务重启或进程退出，运行已中断（被子运行引用，保留断点）",
                            "finished_at": meta.finished_at or utc_now_iso(),
                        }
                    )
                )
                changed += 1
            continue
        _rmtree_force(p)
        changed += 1
    return changed


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    mark_stale_running_runs(cfg.runs_dir, active_run_id=manager.active_run_id or "")
    yield


app = FastAPI(title="DeepSearch_Flow Trace Workbench", version=resolve_app_version(), lifespan=_lifespan)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


class RunRequest(BaseModel):
    question_id: str = ""
    question: str = ""
    repeat: int = Field(default=1, ge=1, le=20)
    max_total_steps: Optional[int] = Field(default=None, ge=1, le=200)
    max_total_tool_calls: Optional[int] = Field(default=None, ge=1, le=500)
    max_total_seconds: Optional[float] = Field(default=None, ge=30, le=3600)


class EvalRequest(BaseModel):
    limit: int = Field(default=11, ge=1, le=100)
    dataset: str = ""
    question_ids: Optional[list[str]] = Field(default=None, min_length=1, max_length=100)
    max_total_steps: Optional[int] = Field(default=None, ge=1, le=200)
    max_total_tool_calls: Optional[int] = Field(default=None, ge=1, le=500)
    max_total_seconds: Optional[float] = Field(default=None, ge=30, le=3600)
    concurrency: int = Field(default=1, ge=1, le=4)


class ResumeRequest(BaseModel):
    parent_run_id: str
    checkpoint_step: str
    max_total_steps: Optional[int] = Field(default=None, ge=1, le=200)
    max_total_tool_calls: Optional[int] = Field(default=None, ge=1, le=500)
    max_total_seconds: Optional[float] = Field(default=None, ge=30, le=3600)


@app.get("/")
async def index():
    return FileResponse(str(STATIC_DIR / "index.html"))


@app.get("/api/overview")
async def api_overview():
    questions = load_questions(cfg)
    runs = manager.list_runs()
    latest_by_qid: dict[str, dict] = {}
    for r in runs:
        qid = r.get("question_id") or ""
        if qid and qid not in latest_by_qid:
            latest_by_qid[qid] = r

    matrix = []
    for q in questions:
        latest = latest_by_qid.get(q["question_id"])
        matrix.append(
            {
                "question_id": q["question_id"],
                "question": q["question"],
                "answer": q["answer"],
                "latest": latest,
            }
        )
    scored = [m["latest"] for m in matrix if m["latest"] and m["latest"].get("exact_match") is not None]
    passed = sum(1 for r in scored if r.get("exact_match") is True)
    cit_ok = sum(1 for r in scored if r.get("citation_ok") is True)
    return {
        "current_version": resolve_app_version(),
        "models": {
            "lead": cfg.lead_model.active_model,
            "flash": cfg.flash_model.active_model,
        },
        "guardrails": {
            "max_subagent_concurrency": cfg.guardrails.max_subagent_concurrency,
            "subagent_timeout_s": cfg.guardrails.subagent_timeout_s,
            "max_total_steps": cfg.guardrails.max_total_steps,
            "max_total_tool_calls": cfg.guardrails.max_total_tool_calls,
            "max_total_seconds": cfg.guardrails.max_total_seconds,
        },
        "batch": manager.batch_info,
        "runs": runs,
        "matrix": matrix,
        "stats": {
            "total_questions": len(questions),
            "evaluated": len(scored),
            "passed": passed,
            "citation_ok": cit_ok,
        },
        "baseline": load_old_baseline_summary(OLD_BASELINE_RUNS),
    }


@app.get("/api/lineage")
async def api_lineage():
    return load_version_lineage(manager.list_runs())


@app.get("/api/runs/{run_id}")
async def api_run_detail(run_id: str):
    ws = RunWorkspace(cfg.runs_dir, run_id)
    meta = ws.load_meta()
    if meta is None:
        raise HTTPException(status_code=404, detail="run not found")
    citations = []
    if ws.citations_path.exists():
        citations = json.loads(ws.citations_path.read_text(encoding="utf-8"))
    subagents = {}
    if ws.subagents_dir.exists():
        for p in sorted(ws.subagents_dir.glob("*.json")):
            try:
                subagents[p.stem] = json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                continue
    meta_dict = meta.model_dump()
    meta_dict["app_version"] = infer_run_version(meta.created_at, meta.app_version)
    return {
        "meta": meta_dict,
        "events": load_trace_events(ws.trace_path),
        "citations": citations,
        "checkpoints": ws.list_checkpoints(),
        "uploads": ws.list_uploads(),
        "subagents": subagents,
        "metrics": extract_run_metrics(ws.root),
    }


@app.post("/api/runs/{run_id}/eval-metrics")
async def api_run_eval_metrics(run_id: str):
    ws = RunWorkspace(cfg.runs_dir, run_id)
    if ws.load_meta() is None:
        raise HTTPException(status_code=404, detail="run not found")
    runtime_cfg = load_config(require_api_key=False)
    if not runtime_cfg.flash_model.api_key:
        raise HTTPException(status_code=400, detail="缺少 DASHSCOPE_API_KEY，无法运行 RAGAS 核查")
    llm = build_chat_llm(runtime_cfg.flash_model)
    metrics = await run_and_cache_judge(ws.root, llm)
    return {"metrics": metrics}


@app.get("/api/runs/{run_id}/stream")
async def api_run_stream(run_id: str):
    ws = RunWorkspace(cfg.runs_dir, run_id)
    if ws.load_meta() is None:
        raise HTTPException(status_code=404, detail="run not found")

    async def _gen():
        existing = load_trace_events(ws.trace_path)
        last_seq = 0
        for ev in existing:
            last_seq = max(last_seq, int(ev.get("seq") or 0))
            yield f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"

        # 若不是当前活跃运行，回放完毕直接结束流
        if manager.active_run_id != ws.run_id or manager.active_emitter is None:
            yield "event: end\ndata: {}\n\n"
            return

        sub = manager.active_emitter.subscribe()
        try:
            while True:
                try:
                    ev = await asyncio.wait_for(sub[1].get(), timeout=15.0)
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
                    if not manager.is_running():
                        yield "event: end\ndata: {}\n\n"
                        break
                    continue
                if int(ev.get("seq") or 0) <= last_seq:
                    continue
                last_seq = int(ev.get("seq") or 0)
                yield f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"
                if ev.get("type") == "run_end":
                    yield "event: end\ndata: {}\n\n"
                    break
        finally:
            if manager.active_emitter is not None:
                manager.active_emitter.unsubscribe(sub)

    return StreamingResponse(
        _gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/api/run")
async def api_start_run(req: RunRequest):
    runtime_cfg = load_config(require_api_key=False)
    if not (runtime_cfg.lead_model.api_key):
        raise HTTPException(status_code=400, detail="缺少 DASHSCOPE_API_KEY，请先配置 DeepSearch_Flow/.env")
    manager.cfg = runtime_cfg
    questions = {q["question_id"]: q for q in load_questions(runtime_cfg)}
    if req.question.strip():
        job_base = {
            "question_id": "custom",
            "question": req.question.strip(),
            "ground_truth": "",
            "max_total_steps": req.max_total_steps,
            "max_total_tool_calls": req.max_total_tool_calls,
            "max_total_seconds": req.max_total_seconds,
        }
    else:
        qid = (req.question_id or "Q4").upper()
        row = questions.get(qid)
        if row is None:
            raise HTTPException(status_code=404, detail=f"未找到题号 {qid}")
        job_base = {
            "question_id": row["question_id"],
            "question": row["question"],
            "ground_truth": row["answer"],
            "max_total_steps": req.max_total_steps,
            "max_total_tool_calls": req.max_total_tool_calls,
            "max_total_seconds": req.max_total_seconds,
        }
    jobs = [dict(job_base) for _ in range(req.repeat)]
    try:
        info = manager.start_jobs(jobs, label=f"{job_base['question_id']} ×{req.repeat}")
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return info


@app.post("/api/eval")
async def api_start_eval(req: EvalRequest):
    runtime_cfg = load_config(require_api_key=False)
    if not runtime_cfg.lead_model.api_key:
        raise HTTPException(status_code=400, detail="缺少 DASHSCOPE_API_KEY，请先配置 DeepSearch_Flow/.env")
    manager.cfg = runtime_cfg
    ds_name = req.dataset.strip()
    if ds_name:
        if not re.fullmatch(r"[A-Za-z0-9_-]+", ds_name):
            raise HTTPException(status_code=422, detail="非法数据集名称")
        ds_path = runtime_cfg.data_dir / f"{ds_name}.jsonl"
        if not ds_path.exists():
            raise HTTPException(status_code=404, detail=f"未找到数据集: {ds_name}")
        rows = []
        for idx, line in enumerate(ds_path.read_text(encoding="utf-8").splitlines(), start=1):
            line = line.strip()
            if not line:
                continue
            obj = json.loads(line)
            rows.append(
                {
                    "question_id": str(obj.get("question_id") or f"Q{idx}").strip().upper(),
                    "question": str(obj.get("question") or ""),
                    "answer": str(obj.get("answer") or ""),
                }
            )
    else:
        rows = load_questions(runtime_cfg)
    if req.question_ids is not None:
        selected = [qid.strip().upper() for qid in req.question_ids]
        by_id = {q["question_id"]: q for q in rows}
        if len(selected) != len(set(selected)) or any(qid not in by_id for qid in selected):
            raise HTTPException(status_code=422, detail="题号重复或不存在")
        rows = [by_id[qid] for qid in selected]
    else:
        rows = rows[: req.limit]
    jobs = [
        {
            "question_id": r["question_id"],
            "question": r["question"],
            "ground_truth": r["answer"],
            "max_total_steps": req.max_total_steps,
            "max_total_tool_calls": req.max_total_tool_calls,
            "max_total_seconds": req.max_total_seconds,
            "extra": {"dataset": ds_name} if ds_name else {},
        }
        for r in rows
    ]
    try:
        prefix = f"[{ds_name}] " if ds_name else ""
        label = prefix + ("复测 " + " / ".join(selected) if req.question_ids else f"验收 {len(jobs)} 题")
        info = manager.start_jobs(jobs, label=label, concurrency=req.concurrency)
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return info


@app.post("/api/resume")
async def api_resume_run(req: ResumeRequest):
    runtime_cfg = load_config(require_api_key=False)
    if not runtime_cfg.lead_model.api_key:
        raise HTTPException(status_code=400, detail="缺少 DASHSCOPE_API_KEY，请先配置 DeepSearch_Flow/.env")
    manager.cfg = runtime_cfg
    parent_ws = RunWorkspace(runtime_cfg.runs_dir, req.parent_run_id)
    meta = parent_ws.load_meta()
    if meta is None:
        raise HTTPException(status_code=404, detail="找不到源运行记录")
    if parent_ws.load_checkpoint(req.checkpoint_step) is None:
        raise HTTPException(status_code=404, detail="找不到指定断点文件")
    job = {
        "question_id": meta.question_id,
        "question": meta.question,
        "ground_truth": meta.ground_truth,
        "parent_run_id": meta.run_id,
        "resume_checkpoint_step": req.checkpoint_step,
        "max_total_steps": req.max_total_steps,
        "max_total_tool_calls": req.max_total_tool_calls,
        "max_total_seconds": req.max_total_seconds,
    }
    try:
        info = manager.start_jobs([job], label=f"续跑 {meta.question_id or meta.run_id} ({req.checkpoint_step})")
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return info


@app.post("/api/stop")
async def api_stop():
    stopped = manager.stop()
    return {"stopped": stopped, "batch": manager.batch_info}
