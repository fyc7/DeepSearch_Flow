# -*- coding: utf-8 -*-
"""统一运行与批处理控制器（供 CLI 与 FastAPI Trace 工作台共用）：
- 单题运行 / 题集验收 / 按次数反复重跑 / 从任意旧运行断点续跑（不覆盖原存档）/ 停止整批
"""
from __future__ import annotations

import asyncio
import dataclasses
import re
import subprocess
import threading
import time
import tomllib
from functools import lru_cache
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional

from .config import ContentFilterError, FlowConfig, PROJECT_ROOT, build_chat_llm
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


_VER_CACHE: dict[str, Any] = {"ts": 0.0, "timeline": [], "latest": "dev"}
_SEMVER_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")


def _parse_iso_dt(raw: str) -> Optional[datetime]:
    txt = str(raw or "").strip()
    if not txt:
        return None
    try:
        dt = datetime.fromisoformat(txt.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.astimezone()
        return dt
    except ValueError:
        return None


def _version_sort_key(ver: str) -> tuple[int, int, int, str]:
    m = _SEMVER_RE.match(str(ver or "").strip())
    if m:
        return (int(m.group(1)), int(m.group(2)), int(m.group(3)), ver)
    return (-1, -1, -1, str(ver or ""))


def load_version_timeline(*, force_refresh: bool = False) -> list[tuple[datetime, str]]:
    """读取 Git 标签创建时间轴（升序），带 10s TTL 缓存，无 Git 环境时安全降级为空。"""
    now = time.monotonic()
    if not force_refresh and _VER_CACHE["ts"] and (now - _VER_CACHE["ts"] < 10.0):
        return list(_VER_CACHE["timeline"])
    timeline: list[tuple[datetime, str]] = []
    try:
        proc = subprocess.run(
            ["git", "tag", "--sort=creatordate", "--format=%(creatordate:iso-strict)|%(refname:short)"],
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=3,
        )
        if proc.returncode == 0:
            for line in proc.stdout.splitlines():
                if "|" not in line:
                    continue
                ts_raw, tag = line.split("|", 1)
                dt = _parse_iso_dt(ts_raw)
                tag = tag.strip()
                if dt is not None and tag:
                    timeline.append((dt, tag))
            timeline.sort(key=lambda pair: (pair[0], _version_sort_key(pair[1])))
    except Exception:
        timeline = []
    latest = max((t for _, t in timeline), key=_version_sort_key) if timeline else "dev"
    _VER_CACHE["ts"] = now
    _VER_CACHE["timeline"] = timeline
    _VER_CACHE["latest"] = latest
    return list(timeline)


@lru_cache(maxsize=1)
def resolve_app_version() -> str:
    """当前源码版本以项目元数据为准，历史运行仍按标签时间推断。"""
    project = PROJECT_ROOT / "pyproject.toml"
    if project.is_file():
        version = tomllib.loads(project.read_text(encoding="utf-8"))["project"]["version"]
        return f"v{version}"
    load_version_timeline()
    return str(_VER_CACHE.get("latest") or "dev")


def infer_run_version(
    created_at: str,
    explicit_version: str = "",
    timeline: Optional[list[tuple[datetime, str]]] = None,
) -> str:
    """优先采用 meta.json 已记录的版本号；历史旧记录按 created_at 映射到当时的 Git 标签。"""
    exp = str(explicit_version or "").strip()
    if exp:
        return exp
    tl = load_version_timeline() if timeline is None else timeline
    if not tl:
        return "untagged"
    dt = _parse_iso_dt(created_at)
    if dt is None:
        return "untagged"
    matched = ""
    for tag_dt, tag in tl:
        if tag_dt <= dt:
            matched = tag
        else:
            break
    # 早于首个标签的开发试跑归入首个发布版本
    return matched or tl[0][1]


_TAG_REF_RE = re.compile(r"tag:\s*([^,)]+)")
_COMMIT_PREFIX_RE = re.compile(r"^(feat|fix|chore|refactor|docs|test|perf)(?:\([^)]*\))?:\s*", re.IGNORECASE)
_COMMIT_VER_RE = re.compile(r"^v?\d+\.\d+\.\d+\s*")
_NOTE_HDR_RE = re.compile(r"^##\s+(v\d+\.\d+\.\d+)\b[^\n]*?[—–]\s*(.+)$")
_GRAPH_CACHE: dict[str, Any] = {"ts": 0.0, "nodes": [], "edges": []}
_NOTES_CACHE: dict[str, Any] = {"ts": 0.0, "notes": {}}


def _parse_md_release_notes(path: Path) -> dict[str, dict[str, Any]]:
    if not path.exists():
        return {}
    out: dict[str, dict[str, Any]] = {}
    cur_ver = ""
    cur_title = ""
    cur_lines: list[str] = []

    def _flush() -> None:
        if not cur_ver:
            return
        details: list[str] = []
        for raw in cur_lines:
            ln = raw.strip()
            if not ln or ln == "---" or ln.startswith("```"):
                continue
            if ln.startswith("### "):
                details.append(f"**{ln[4:].strip()}**")
                continue
            cleaned = re.sub(r"^[-*]\s+", "", ln)
            cleaned = re.sub(r"^\d+\.\s+", "", cleaned)
            if cleaned.startswith("完整精简记录见"):
                continue
            if cleaned:
                details.append(cleaned)
        out[cur_ver] = {"title": cur_title.strip(), "details": details, "source": path.name}

    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        m = _NOTE_HDR_RE.match(line.strip())
        if m:
            _flush()
            cur_ver = m.group(1).strip()
            cur_title = m.group(2).strip()
            cur_lines = []
        elif line.strip() == "---" and cur_ver:
            _flush()
            cur_ver = ""
            cur_title = ""
            cur_lines = []
        elif cur_ver:
            cur_lines.append(line)
    _flush()
    return out


def _load_release_notes(*, force_refresh: bool = False) -> dict[str, dict[str, Any]]:
    """合并 改进日志.md 与 CHANGELOG.md 的中文版本标题与详细改动条（10s 缓存）。"""
    now = time.monotonic()
    if not force_refresh and _NOTES_CACHE["ts"] and (now - _NOTES_CACHE["ts"] < 10.0):
        return dict(_NOTES_CACHE["notes"])
    cl_notes = _parse_md_release_notes(PROJECT_ROOT / "CHANGELOG.md")
    il_path = PROJECT_ROOT / "docs" / "archive" / "改进日志.md"
    if not il_path.is_file():
        il_path = PROJECT_ROOT / "改进日志.md"
    il_notes = _parse_md_release_notes(il_path)
    merged: dict[str, dict[str, Any]] = {}
    for ver in set(cl_notes.keys()) | set(il_notes.keys()):
        il = il_notes.get(ver)
        cl = cl_notes.get(ver)
        if il and cl:
            # 优先采用 改进日志.md 的精炼中文标题与问题/改动/验证结构，并补充 CHANGELOG 独有细节
            title = il["title"] or cl["title"]
            details = list(il["details"])
            seen_norm = {re.sub(r"[\s`*]+", "", d) for d in details}
            if len(details) < 2:
                for d in cl["details"]:
                    k = re.sub(r"[\s`*]+", "", d)
                    if k and k not in seen_norm:
                        details.append(d)
                        seen_norm.add(k)
            merged[ver] = {"title": title, "details": details, "source": "改进日志.md"}
        elif il:
            merged[ver] = il
        elif cl:
            merged[ver] = cl
    _NOTES_CACHE["ts"] = now
    _NOTES_CACHE["notes"] = merged
    return dict(merged)


def _clean_commit_subject(subject: str, tag: str) -> tuple[str, str]:
    txt = str(subject or "").strip()
    kind = "other"
    m = _COMMIT_PREFIX_RE.match(txt)
    if m:
        kind = m.group(1).lower()
        txt = txt[m.end():].strip()
    if tag and txt.lower().startswith(tag.lower()):
        txt = txt[len(tag):].strip(" :-·")
    else:
        txt = _COMMIT_VER_RE.sub("", txt).strip(" :-·")
    return kind, txt or subject


def _load_git_tag_graph(*, force_refresh: bool = False) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """从 Git 提交图提取真实版本节点与父子演化边（支持分叉与合并）。"""
    now = time.monotonic()
    if not force_refresh and _GRAPH_CACHE["ts"] and (now - _GRAPH_CACHE["ts"] < 10.0):
        return list(_GRAPH_CACHE["nodes"]), list(_GRAPH_CACHE["edges"])
    nodes: list[dict[str, Any]] = []
    edges: list[dict[str, str]] = []
    try:
        proc = subprocess.run(
            ["git", "log", "--all", "--format=%H|%P|%h|%aI|%D|%s"],
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=5,
        )
        if proc.returncode != 0:
            raise RuntimeError(proc.stderr)
        commits: dict[str, dict[str, Any]] = {}
        tag_to_sha: dict[str, str] = {}
        sha_to_tags: dict[str, list[str]] = {}
        for line in proc.stdout.splitlines():
            parts = line.split("|", 5)
            if len(parts) < 6:
                continue
            sha, parents_raw, short_sha, iso_dt, refs, subject = parts
            parents = [p.strip() for p in parents_raw.split() if p.strip()]
            commits[sha] = {
                "sha": sha,
                "short_sha": short_sha.strip(),
                "parents": parents,
                "date": iso_dt.strip(),
                "subject": subject.strip(),
            }
            tags = [t.strip() for t in _TAG_REF_RE.findall(refs) if t.strip()]
            if tags:
                tags.sort(key=_version_sort_key, reverse=True)
                sha_to_tags[sha] = tags
                tag_to_sha[tags[0]] = sha

        # 对每个主标签沿父提交链向上追溯最近的已打标祖先，得到真实版本边
        node_map: dict[str, dict[str, Any]] = {}
        for tag, sha in tag_to_sha.items():
            c = commits[sha]
            ancestor_tags: list[str] = []
            seen: set[str] = set()
            stack = list(c["parents"])
            while stack:
                p_sha = stack.pop(0)
                if p_sha in seen or p_sha not in commits:
                    continue
                seen.add(p_sha)
                if p_sha in sha_to_tags:
                    anc = sha_to_tags[p_sha][0]
                    if anc != tag and anc not in ancestor_tags:
                        ancestor_tags.append(anc)
                    continue
                stack.extend(commits[p_sha]["parents"])
            kind, title = _clean_commit_subject(c["subject"], tag)
            node_map[tag] = {
                "version": tag,
                "all_tags": sha_to_tags[sha],
                "sha": c["sha"],
                "short_sha": c["short_sha"],
                "date": c["date"],
                "kind": kind,
                "title": title,
                "raw_subject": c["subject"],
                "parents": ancestor_tags,
                "children": [],
            }
            for anc in ancestor_tags:
                edges.append({"from": anc, "to": tag})

        for e in edges:
            if e["from"] in node_map and e["to"] not in node_map[e["from"]]["children"]:
                node_map[e["from"]]["children"].append(e["to"])

        nodes = sorted(
            node_map.values(),
            key=lambda n: (_version_sort_key(n["version"]), n["date"]),
            reverse=True,
        )
        # 边去重并保持确定顺序
        dedup_edges: list[dict[str, str]] = []
        edge_seen: set[tuple[str, str]] = set()
        for e in edges:
            key = (e["from"], e["to"])
            if key not in edge_seen and e["from"] in node_map and e["to"] in node_map:
                edge_seen.add(key)
                dedup_edges.append(e)
        edges = dedup_edges
    except Exception:
        nodes, edges = [], []

    _GRAPH_CACHE["ts"] = now
    _GRAPH_CACHE["nodes"] = nodes
    _GRAPH_CACHE["edges"] = edges
    return list(nodes), list(edges)


def load_version_lineage(runs: list[dict[str, Any]]) -> dict[str, Any]:
    """合并 Git 版本拓扑与真实运行统计、跨版本续跑血缘。"""
    base_nodes, base_edges = _load_git_tag_graph()
    runs_by_ver: dict[str, list[dict[str, Any]]] = {}
    run_ver_map: dict[str, str] = {}
    for r in runs:
        ver = str(r.get("app_version") or "untagged").strip() or "untagged"
        runs_by_ver.setdefault(ver, []).append(r)
        if r.get("run_id"):
            run_ver_map[str(r["run_id"])] = ver

    resume_edges: list[dict[str, str]] = []
    for r in runs:
        pid = str(r.get("parent_run_id") or "").strip()
        if not pid:
            continue
        resume_edges.append(
            {
                "child_run_id": str(r.get("run_id") or ""),
                "child_qid": str(r.get("question_id") or "custom"),
                "child_version": str(r.get("app_version") or "untagged"),
                "parent_run_id": pid,
                "parent_version": run_ver_map.get(pid, "unknown"),
                "step": str(r.get("resumed_from_step") or ""),
            }
        )

    out_nodes: list[dict[str, Any]] = []
    notes_map = _load_release_notes()
    for n in base_nodes:
        ver = n["version"]
        items = runs_by_ver.get(ver, [])
        passed = sum(1 for r in items if r.get("exact_match") is True or r.get("semantic_match") is True)
        budget_cnt = sum(1 for r in items if r.get("status") == "budget_exhausted")
        running_cnt = sum(1 for r in items if r.get("status") == "running")
        resumed_in = [e for e in resume_edges if e["child_version"] == ver]
        note = notes_map.get(ver) or {}
        zh_title = str(note.get("title") or "").strip()
        zh_details = list(note.get("details") or [])
        out_nodes.append(
            {
                **n,
                "git_subject": n.get("raw_subject", ""),
                "title": zh_title or n["title"],
                "details": zh_details,
                "detail_source": str(note.get("source") or "git"),
                "run_count": len(items),
                "passed": passed,
                "budget_exhausted": budget_cnt,
                "running": running_cnt,
                "resumed_in_count": len(resumed_in),
                "resumed_from_versions": sorted({e["parent_version"] for e in resumed_in if e["parent_version"] not in ("unknown", ver)}),
                "runs_brief": [
                    {
                        "run_id": r.get("run_id"),
                        "question_id": r.get("question_id") or "custom",
                        "status": r.get("status"),
                        "exact_match": r.get("exact_match"),
                        "semantic_match": r.get("semantic_match"),
                        "chain_complete": r.get("chain_complete"),
                        "elapsed_ms": r.get("elapsed_ms") or 0,
                        "parent_run_id": r.get("parent_run_id") or "",
                        "resumed_from_step": r.get("resumed_from_step") or "",
                    }
                    for r in items
                ],
            }
        )

    return {
        "latest_version": out_nodes[0]["version"] if out_nodes else resolve_app_version(),
        "total_versions": len(out_nodes),
        "total_runs": len(runs),
        "nodes": out_nodes,
        "edges": base_edges,
        "resume_edges": resume_edges,
    }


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
    max_total_seconds: Optional[float] = None,
    lead_llm: Optional[Any] = None,
    flash_llm: Optional[Any] = None,
    mentor_llm: Optional[Any] = None,
    searcher: Optional[Any] = None,
    fetcher: Optional[Any] = None,
    cancel_event: Optional[asyncio.Event] = None,
    on_emitter: Optional[Callable[[TraceEmitter], None]] = None,
    extra: Optional[dict[str, Any]] = None,
) -> RunSummary:
    rid = run_id or _new_run_id(question_id or "custom")
    ws = RunWorkspace(cfg.runs_dir, rid)
    ws.write_upload_readonly("question.txt", question)

    emitter = TraceEmitter(ws.trace_path, rid)
    if on_emitter is not None:
        on_emitter(emitter)

    extra_dict = dict(extra or {})
    summary = RunSummary(
        run_id=ws.run_id,
        question=question,
        question_id=question_id,
        ground_truth=ground_truth,
        status="running",
        created_at=utc_now_iso(),
        parent_run_id=parent_run_id,
        resumed_from_step=resume_checkpoint_step,
        app_version=resolve_app_version(),
        extra=extra_dict,
    )
    ws.save_meta(summary)
    guardrails_eff = dataclasses.replace(
        cfg.guardrails,
        max_total_steps=max(1, int(max_total_steps)) if max_total_steps is not None else cfg.guardrails.max_total_steps,
        max_total_tool_calls=max(1, int(max_total_tool_calls)) if max_total_tool_calls is not None else cfg.guardrails.max_total_tool_calls,
        max_total_seconds=max(30.0, float(max_total_seconds)) if max_total_seconds is not None else cfg.guardrails.max_total_seconds,
    )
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
            "lead_model": cfg.lead_model.active_model,
            "flash_model": cfg.flash_model.active_model,
            "app_version": summary.app_version,
            "dataset": str(extra_dict.get("dataset") or ""),
            "max_total_tool_calls": guardrails_eff.max_total_tool_calls,
            "max_total_steps": guardrails_eff.max_total_steps,
            "max_total_seconds": guardrails_eff.max_total_seconds,
        },
    )

    from .middlewares import BudgetGuard

    run_cfg = dataclasses.replace(cfg, guardrails=guardrails_eff)

    t0 = time.perf_counter()
    citations = CitationRegistry()
    tokens = TokenTotals()
    budget = BudgetGuard(run_cfg.guardrails, start_perf=t0)
    resume_node = "brief_plan"
    initial_state: dict[str, Any] = {"question": question}
    initial_hyp_checks = 0
    metrics: dict[str, int] = {
        "dangling_repairs": 0,
        "source_error_events": 0,
        "subagent_runs": 0,
        "hypothesis_checks": 0,
    }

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
        lead_model = lead_llm or build_chat_llm(cfg.lead_model, emitter=emitter)
        flash_model = flash_llm or build_chat_llm(cfg.flash_model, emitter=emitter)
        mentor_model = mentor_llm or (
            lead_model
            if (cfg.mentor_model is None or cfg.mentor_model == cfg.lead_model)
            else build_chat_llm(cfg.mentor_model, emitter=emitter)
        )
        multi_searcher = searcher or build_multi_searcher(cfg.retrieval)
        doc_fetcher = fetcher or build_fetcher(cfg.retrieval)
        open_sess = getattr(doc_fetcher, "open_session", None)
        if callable(open_sess):
            await open_sess()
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
    except ContentFilterError as exc:
        summary.status = "failed"
        summary.error = f"content_filter: {exc}"
        summary.failure_category = "content_filter"
        summary.lead_steps = budget.lead_steps
        summary.total_tool_calls = budget.tool_calls
        summary.subagent_runs = int(metrics.get("subagent_runs") or 0)
        summary.dangling_repairs = int(metrics.get("dangling_repairs") or 0)
        summary.source_error_events = int(metrics.get("source_error_events") or 0)
        summary.hypothesis_checks = int(metrics.get("hypothesis_checks") or 0)
        summary.tokens = tokens
    except Exception as exc:
        summary.status = "failed"
        summary.error = f"{type(exc).__name__}: {exc}"
        summary.failure_category = "runtime_error"
    finally:
        close_sess = getattr(locals().get("doc_fetcher"), "close_session", None)
        if callable(close_sess):
            try:
                await close_sess()
            except Exception:
                pass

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
    """后台任务调度器：保证不重叠提交、支持按次数重跑 / 题集批跑 / 断点续跑 / 一键停止。"""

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
        timeline = load_version_timeline()
        for meta_path in sorted(self.cfg.runs_dir.glob("*/meta.json"), key=lambda p: p.stat().st_mtime, reverse=True):
            try:
                summary = RunSummary.model_validate_json(meta_path.read_text(encoding="utf-8"))
                ws = RunWorkspace(self.cfg.runs_dir, summary.run_id)
                row = summary.model_dump()
                row["app_version"] = infer_run_version(summary.created_at, summary.app_version, timeline=timeline)
                row["checkpoints"] = ws.list_checkpoints()
                rows.append(row)
            except Exception:
                continue
        return rows

    def start_jobs(self, jobs: list[dict[str, Any]], label: str = "", concurrency: int = 1) -> dict[str, Any]:
        if self.is_running():
            raise RuntimeError("当前已有批次正在运行，请先停止或等待结束。")
        conc = max(1, min(4, int(concurrency or 1)))
        self.cancel_event = asyncio.Event()
        self.batch_info = {"running": True, "done": 0, "total": len(jobs), "label": label, "concurrency": conc, "run_ids": []}

        async def _run_one(job: dict[str, Any]) -> None:
            if self.cancel_event is not None and self.cancel_event.is_set():
                return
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
                max_total_seconds=job.get("max_total_seconds"),
                cancel_event=self.cancel_event,
                on_emitter=_hook,
                extra=job.get("extra"),
            )
            self.batch_info["done"] += 1
            self.batch_info["run_ids"].append(summary.run_id)

        async def _worker() -> None:
            try:
                if conc <= 1:
                    for job in jobs:
                        if self.cancel_event is not None and self.cancel_event.is_set():
                            break
                        await _run_one(job)
                else:
                    sem = asyncio.Semaphore(conc)
                    async def _guarded(job: dict[str, Any]) -> None:
                        async with sem:
                            await _run_one(job)
                    await asyncio.gather(*(_guarded(j) for j in jobs))
            finally:
                self.batch_info["running"] = False

        self.active_task = asyncio.create_task(_worker())
        return dict(self.batch_info)


def load_questions(cfg: FlowConfig) -> list[dict[str, str]]:
    val_path = cfg.data_dir / "validation.jsonl"
    if val_path.is_file():
        return load_validation_set(val_path)
    blind_path = cfg.data_dir / "blind_10_20261227.jsonl"
    if blind_path.is_file():
        return load_validation_set(blind_path)
    return []
