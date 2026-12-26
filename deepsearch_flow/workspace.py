# -*- coding: utf-8 -*-
"""本地隔离三抽屉工作区（uploads 只读 / workspace 草稿与快照 / outputs 成品）+ JSON 断点存取。"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any, Optional

from .schemas import CitationRecord, RunSummary, SearchBatch


def _safe_id(raw: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9._-]+", "_", raw.strip())
    return cleaned[:80] or "run"


def query_cache_key(query: str) -> str:
    return hashlib.sha1((query or "").strip().lower().encode("utf-8")).hexdigest()[:16]


class RunWorkspace:
    """一次运行独占一个本地三抽屉目录，彻底隔离过程垃圾与最终交付。"""

    def __init__(self, runs_dir: Path, run_id: str):
        self.run_id = _safe_id(run_id)
        self.root = Path(runs_dir) / self.run_id
        self.uploads_dir = self.root / "uploads"
        self.workspace_dir = self.root / "workspace"
        self.outputs_dir = self.root / "outputs"
        self.checkpoints_dir = self.workspace_dir / "checkpoints"
        self.search_cache_dir = self.workspace_dir / "search_snapshots"
        self.subagents_dir = self.workspace_dir / "subagents"
        self.trace_path = self.workspace_dir / "trace.jsonl"
        self.meta_path = self.root / "meta.json"
        self.citations_path = self.outputs_dir / "citations.json"
        self.answer_path = self.outputs_dir / "answer.json"
        self.report_path = self.outputs_dir / "answer.md"
        self._init_dirs()

    def _init_dirs(self) -> None:
        for d in (
            self.uploads_dir,
            self.workspace_dir,
            self.outputs_dir,
            self.checkpoints_dir,
            self.search_cache_dir,
            self.subagents_dir,
        ):
            d.mkdir(parents=True, exist_ok=True)

    # ── 只读 uploads 抽屉 ──
    def write_upload_readonly(self, filename: str, content: str) -> Path:
        """写入题目输入原件并尽量标为只读（模拟 uploads 只读契约）。"""
        target = self.uploads_dir / _safe_id(filename)
        if target.exists():
            return target
        target.write_text(content, encoding="utf-8")
        try:
            target.chmod(0o444)
        except OSError:
            pass
        return target

    def list_uploads(self) -> list[str]:
        return sorted(p.name for p in self.uploads_dir.iterdir() if p.is_file())

    # ── workspace 抽屉：搜索快照（支持可复现回放与断点续跑）──
    def save_search_snapshot(self, batch: SearchBatch) -> Path:
        path = self.search_cache_dir / f"{query_cache_key(batch.query)}.json"
        path.write_text(batch.model_dump_json(indent=2), encoding="utf-8")
        return path

    def load_search_snapshot(self, query: str) -> Optional[SearchBatch]:
        path = self.search_cache_dir / f"{query_cache_key(query)}.json"
        if not path.exists():
            return None
        try:
            batch = SearchBatch.model_validate_json(path.read_text(encoding="utf-8"))
            batch.from_cache = True
            return batch
        except Exception:
            return None

    def copy_snapshots_from(self, source_workspace: "RunWorkspace") -> int:
        """断点续跑时复制前序运行的搜索快照与已有检查点，原运行目录保持不动。"""
        copied = 0
        if source_workspace.search_cache_dir.exists():
            for src in source_workspace.search_cache_dir.glob("*.json"):
                dst = self.search_cache_dir / src.name
                dst.write_bytes(src.read_bytes())
                copied += 1
        return copied

    def save_subagent_artifact(self, task_id: str, payload: dict[str, Any]) -> Path:
        path = self.subagents_dir / f"{_safe_id(task_id)}.json"
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return path

    def load_subagent_artifact(self, task_id: str) -> Optional[dict[str, Any]]:
        path = self.subagents_dir / f"{_safe_id(task_id)}.json"
        if not path.exists():
            return None
        return json.loads(path.read_text(encoding="utf-8"))

    # ── 检查点（分层 JSON 断点）──
    def save_checkpoint(self, step_name: str, state_payload: dict[str, Any]) -> Path:
        path = self.checkpoints_dir / f"{_safe_id(step_name)}.json"
        path.write_text(json.dumps(state_payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return path

    def list_checkpoints(self) -> list[str]:
        return sorted(p.stem for p in self.checkpoints_dir.glob("*.json"))

    def load_checkpoint(self, step_name: str) -> Optional[dict[str, Any]]:
        path = self.checkpoints_dir / f"{_safe_id(step_name)}.json"
        if not path.exists():
            return None
        return json.loads(path.read_text(encoding="utf-8"))

    # ── 元数据与 outputs 成品抽屉 ──
    def save_meta(self, summary: RunSummary) -> None:
        self.meta_path.write_text(summary.model_dump_json(indent=2), encoding="utf-8")

    def load_meta(self) -> Optional[RunSummary]:
        if not self.meta_path.exists():
            return None
        return RunSummary.model_validate_json(self.meta_path.read_text(encoding="utf-8"))

    def save_outputs(
        self,
        *,
        summary: RunSummary,
        citations: list[CitationRecord],
    ) -> None:
        self.citations_path.write_text(
            json.dumps([c.model_dump() for c in citations], ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        self.answer_path.write_text(
            json.dumps(
                {
                    "run_id": summary.run_id,
                    "question": summary.question,
                    "final_answer": summary.final_answer,
                    "rationale": summary.rationale,
                    "citation_ids": summary.citation_ids,
                    "chain_complete": summary.chain_complete,
                    "constraint_checklist": summary.constraint_checklist,
                    "hypotheses": summary.hypotheses,
                    "rejected_clues": summary.rejected_clues,
                    "hypothesis_checks": summary.hypothesis_checks,
                    "exact_match": summary.exact_match,
                    "citation_ok": summary.citation_ok,
                    "failure_category": summary.failure_category,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        chain_label = "完整闭环 ✓" if summary.chain_complete else ("存在断链 ⚠" if summary.chain_complete is False else "—")
        lines = [
            f"# {summary.question_id or summary.run_id}",
            "",
            f"**问题**：{summary.question}",
            "",
            f"**最终答案**：{summary.final_answer or '（空）'}（证据链：{chain_label}｜猜测核验：{summary.hypothesis_checks}次）",
            "",
            f"**推理与核验依据**：{summary.rationale or '—'}",
            "",
            "## 硬约束核对表",
            "",
        ]
        if summary.constraint_checklist:
            for item in summary.constraint_checklist:
                st = "✓" if item.get("status") == "verified" else "✗"
                cid = f" [{item.get('citation_id')}]" if item.get("citation_id") else ""
                lines.append(f"- {st} **{item.get('constraint', '')}**{cid}：{item.get('evidence', '')}")
        else:
            lines.append("- （无核对表）")
        lines.extend(["", "## 可核验引用", ""])
        if citations:
            for c in citations:
                flag = "✓" if c.verified else "·"
                lines.append(f"- **[{c.id}]** {flag} [{c.title or c.url}]({c.url}) — {c.quote[:240]}")
        else:
            lines.append("- （无引用记录）")
        self.report_path.write_text("\n".join(lines), encoding="utf-8")
        self.save_meta(summary)
