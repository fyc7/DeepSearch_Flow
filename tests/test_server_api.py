from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

import web.server as srv
from deepsearch_flow.config import FlowConfig, ModelSpec
from deepsearch_flow.events import TraceEmitter
from deepsearch_flow.schemas import RunSummary
from deepsearch_flow.workspace import RunWorkspace


def test_web_ui_and_api_smoke(tmp_path: Path, monkeypatch):
    tmp_cfg = FlowConfig(
        lead_model=ModelSpec(model="qwen3.5-plus", api_key="k", base_url="http://x"),
        flash_model=ModelSpec(model="qwen-flash", api_key="k", base_url="http://x"),
        runs_dir=tmp_path / "runs",
        skills_dir=Path(__file__).resolve().parents[1] / "skills",
        data_dir=Path(__file__).resolve().parents[1] / "data",
    )
    monkeypatch.setattr(srv, "cfg", tmp_cfg)
    monkeypatch.setattr(srv.manager, "cfg", tmp_cfg)

    ws = RunWorkspace(tmp_cfg.runs_dir, "demo_r1")
    ws.write_upload_readonly("question.txt", "demo q")
    ws.save_checkpoint("01_after_brief", {"next_node": "lead_agent", "question": "demo q"})
    ws.save_outputs(
        summary=RunSummary(
            run_id="demo_r1",
            question="demo q",
            question_id="Q4",
            ground_truth="星桥纪",
            status="completed",
            final_answer="星桥纪",
            exact_match=True,
            citation_ok=True,
        ),
        citations=[],
    )
    em = TraceEmitter(ws.trace_path, "demo_r1")
    em.emit("rerank", agent="explorer:r1_s1", title="重排测试", status="ok", data={"query": "q", "ranked": []})

    client = TestClient(srv.app)
    r_home = client.get("/")
    assert r_home.status_code == 200
    assert "DeepSearch_Flow" in r_home.text
    assert client.get("/static/styles.css").status_code == 200
    assert client.get("/static/app.js").status_code == 200

    r_ov = client.get("/api/overview")
    assert r_ov.status_code == 200
    body = r_ov.json()
    assert body["stats"]["total_questions"] == 11
    assert body["stats"]["passed"] == 1

    r_det = client.get("/api/runs/demo_r1")
    assert r_det.status_code == 200
    assert "01_after_brief" in r_det.json()["checkpoints"]

    r_sse = client.get("/api/runs/demo_r1/stream")
    assert r_sse.status_code == 200
    assert "重排测试" in r_sse.text
    assert "event: end" in r_sse.text

    r_stop = client.post("/api/stop")
    assert r_stop.status_code == 200

    # 验证手动预算覆盖字段校验（非法负数/0 返回 422）
    assert client.post("/api/run", json={"question_id": "Q4", "max_total_steps": 0}).status_code == 422
    assert client.post("/api/run", json={"question_id": "Q4", "max_total_tool_calls": 9999}).status_code == 422


def test_mark_stale_running_runs(tmp_path: Path):
    runs_dir = tmp_path / "runs"
    ws_stale = RunWorkspace(runs_dir, "stale_r1")
    ws_stale.save_meta(RunSummary(run_id="stale_r1", question="q1", status="running"))
    ws_active = RunWorkspace(runs_dir, "active_r2")
    ws_active.save_meta(RunSummary(run_id="active_r2", question="q2", status="running"))
    ws_done = RunWorkspace(runs_dir, "done_r3")
    ws_done.save_meta(RunSummary(run_id="done_r3", question="q3", status="completed"))

    changed = srv.mark_stale_running_runs(runs_dir, active_run_id="active_r2")
    assert changed == 1
    assert ws_stale.load_meta().status == "interrupted"
    assert "中断" in ws_stale.load_meta().error
    assert ws_active.load_meta().status == "running"
    assert ws_done.load_meta().status == "completed"
