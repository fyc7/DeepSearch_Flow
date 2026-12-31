# -*- coding: utf-8 -*-
"""命令行入口：支持单题运行、题集验收、按次数重跑、断点续跑与启动 Web Trace 工作台。"""
from __future__ import annotations

import argparse
import asyncio
import json

import uvicorn

from .config import load_config
from .runner import execute_run, load_questions


def main() -> None:
    parser = argparse.ArgumentParser(description="DeepSearch_Flow CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_ui = sub.add_parser("ui", help="启动 FastAPI + SSE 三栏 Trace 工作台")
    p_ui.add_argument("--host", default="")
    p_ui.add_argument("--port", type=int, default=0)

    p_run = sub.add_parser("run", help="运行单题（按 题号 或自定义问题）")
    p_run.add_argument("--qid", default="Q4", help="当前题集题号，如 Q4")
    p_run.add_argument("--question", default="", help="自定义问题（优先级高于 --qid）")
    p_run.add_argument("--repeat", type=int, default=1, help="连续重跑次数")

    p_resume = sub.add_parser("resume", help="从历史运行断点续跑（不覆盖原存档）")
    p_resume.add_argument("--parent", required=True, help="源 run_id")
    p_resume.add_argument("--step", required=True, help="断点名，如 01_after_brief")

    p_eval = sub.add_parser("eval", help="运行当前题集，默认最多 11 题")
    p_eval.add_argument("--limit", type=int, default=11)

    args = parser.parse_args()

    if args.cmd == "ui":
        cfg = load_config(require_api_key=False)
        host = args.host or cfg.ui_host
        port = args.port or cfg.ui_port
        uvicorn.run("web.server:app", host=host, port=port, reload=False)
        return

    cfg = load_config(require_api_key=True)
    questions = load_questions(cfg)
    qmap = {q["question_id"]: q for q in questions}

    if args.cmd == "run":
        if args.question:
            q_id, q_text, gt = "custom", args.question, ""
        else:
            row = qmap.get(args.qid.upper())
            if not row:
                raise SystemExit(f"找不到题号: {args.qid}")
            q_id, q_text, gt = row["question_id"], row["question"], row["answer"]

        async def _go():
            for i in range(max(1, args.repeat)):
                res = await execute_run(cfg=cfg, question=q_text, question_id=q_id, ground_truth=gt)
                print(json.dumps(res.model_dump(), ensure_ascii=False, indent=2))

        asyncio.run(_go())
    elif args.cmd == "resume":
        from .workspace import RunWorkspace

        parent_meta = RunWorkspace(cfg.runs_dir, args.parent).load_meta()
        if parent_meta is None:
            raise SystemExit(f"找不到源运行: {args.parent}")

        async def _go_resume():
            res = await execute_run(
                cfg=cfg,
                question=parent_meta.question,
                question_id=parent_meta.question_id,
                ground_truth=parent_meta.ground_truth,
                parent_run_id=args.parent,
                resume_checkpoint_step=args.step,
            )
            print(json.dumps(res.model_dump(), ensure_ascii=False, indent=2))

        asyncio.run(_go_resume())
    elif args.cmd == "eval":
        async def _go_eval():
            out = []
            for row in questions[: max(1, args.limit)]:
                res = await execute_run(
                    cfg=cfg,
                    question=row["question"],
                    question_id=row["question_id"],
                    ground_truth=row["answer"],
                )
                out.append(res.model_dump())
            scored = [r for r in out if r.get("exact_match") is not None]
            passed = sum(r["exact_match"] is True for r in scored)
            em = f"{passed}/{len(scored)}" if scored else "无可评分答案"
            print(f"\n完成 {len(out)} 题 | 准精确匹配: {em}")

        asyncio.run(_go_eval())


if __name__ == "__main__":
    main()
