from __future__ import annotations

import shutil
from types import SimpleNamespace
from datetime import datetime

import pytest
from pathlib import Path

from fastapi.testclient import TestClient

import deepsearch_flow.runner as runner
import web.server as srv
from deepsearch_flow.config import FlowConfig, ModelSpec
from deepsearch_flow.events import TraceEmitter
from deepsearch_flow.runner import infer_run_version
from deepsearch_flow.schemas import RunSummary
from deepsearch_flow.workspace import RunWorkspace


@pytest.fixture
def sample_data(tmp_path):
    # Isolate tests from private datasets in the local checkout.
    data = tmp_path / "data"
    data.mkdir()
    shutil.copy(Path(__file__).resolve().parents[1] / "data" / "blind_10_20261227.jsonl", data)
    return data


def test_web_ui_and_api_smoke(tmp_path: Path, monkeypatch, sample_data):
    tmp_cfg = FlowConfig(
        lead_model=ModelSpec(model="qwen3.5-plus", api_key="k", base_url="http://x"),
        flash_model=ModelSpec(model="qwen-flash", api_key="k", base_url="http://x"),
        runs_dir=tmp_path / "runs",
        skills_dir=Path(__file__).resolve().parents[1] / "skills",
        data_dir=sample_data,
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
            ground_truth="demo",
            status="completed",
            final_answer="demo",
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
    assert body["stats"]["total_questions"] == 10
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


def test_selected_eval_queues_only_requested_questions_once(monkeypatch, sample_data):
    (sample_data / "validation.jsonl").write_text('{"question":"example","answer":"demo"}\n' * 11, encoding="utf-8")
    model = ModelSpec(model="fake", api_key="offline", base_url="http://x")
    cfg = FlowConfig(lead_model=model, flash_model=model, data_dir=sample_data)
    monkeypatch.setattr(srv, "load_config", lambda **kwargs: cfg)
    monkeypatch.setattr(srv.manager, "cfg", cfg)
    jobs = []
    seen_conc = []
    monkeypatch.setattr(srv.manager, "start_jobs", lambda batch, label, concurrency=1: (seen_conc.append(concurrency), jobs.extend(batch))[1] or {"label": label, "concurrency": concurrency})
    client = TestClient(srv.app)
    for bad in ([], ["Q1", "q1"], ["Q99"]):
        assert client.post("/api/eval", json={"question_ids": bad}).status_code == 422
    assert not jobs
    selected = ["Q1", "Q5", "Q7", "Q11"]
    response = client.post("/api/eval", json={"question_ids": selected, "max_total_steps": 36,
                                               "max_total_tool_calls": 90})
    assert response.status_code == 200
    assert [j["question_id"] for j in jobs] == selected
    assert all(j["max_total_steps"] == 36 and j["max_total_tool_calls"] == 90 for j in jobs)

    # 验证自定义 blind 数据集与非法路径拦截
    assert client.post("/api/eval", json={"dataset": "../validation"}).status_code == 422
    jobs.clear()
    r_blind = client.post("/api/eval", json={"dataset": "blind_10_20261227", "limit": 10})
    assert r_blind.status_code == 200
    assert [j["question_id"] for j in jobs] == [f"B{i}" for i in range(1, 11)]
    assert all(j["extra"] == {"dataset": "blind_10_20261227"} for j in jobs)


def test_mark_stale_running_runs(tmp_path: Path):
    runs_dir = tmp_path / "runs"
    ws_stale = RunWorkspace(runs_dir, "stale_r1")
    ws_stale.write_upload_readonly("question.txt", "q1")
    ws_stale.save_meta(RunSummary(run_id="stale_r1", question="q1", status="running"))
    ws_int = RunWorkspace(runs_dir, "int_r1b")
    ws_int.save_meta(RunSummary(run_id="int_r1b", question="q1b", status="interrupted"))
    ws_parent = RunWorkspace(runs_dir, "parent_stale")
    ws_parent.save_meta(RunSummary(run_id="parent_stale", question="qp", status="running"))
    ws_child = RunWorkspace(runs_dir, "child_r")
    ws_child.save_meta(RunSummary(run_id="child_r", question="qc", status="completed", parent_run_id="parent_stale"))
    ws_active = RunWorkspace(runs_dir, "active_r2")
    ws_active.save_meta(RunSummary(run_id="active_r2", question="q2", status="running"))
    ws_done = RunWorkspace(runs_dir, "done_r3")
    ws_done.save_meta(RunSummary(run_id="done_r3", question="q3", status="completed"))
    ws_stop = RunWorkspace(runs_dir, "stop_r4")
    ws_stop.save_meta(RunSummary(run_id="stop_r4", question="q4", status="stopped"))

    changed = srv.mark_stale_running_runs(runs_dir, active_run_id="active_r2")
    assert changed == 3
    assert not ws_stale.root.exists()
    assert not ws_int.root.exists()
    assert ws_parent.root.exists() and ws_parent.load_meta().status == "interrupted"
    assert ws_active.load_meta().status == "running"
    assert ws_done.load_meta().status == "completed"
    assert ws_stop.load_meta().status == "stopped"


def test_version_grouping_inference_and_overview(tmp_path: Path, monkeypatch, sample_data):
    timeline = [
        (datetime.fromisoformat("2026-12-26T17:26:25+08:00"), "v0.1.0"),
        (datetime.fromisoformat("2026-12-26T23:41:32+08:00"), "v0.7.2"),
        (datetime.fromisoformat("2026-12-27T00:15:43+08:00"), "v0.7.3"),
    ]
    assert infer_run_version("2026-12-26T17:00:00+08:00", timeline=timeline) == "v0.1.0"
    assert infer_run_version("2026-12-26T23:45:00+08:00", timeline=timeline) == "v0.7.2"
    assert infer_run_version("2026-12-27T00:16:17+08:00", timeline=timeline) == "v0.7.3"
    assert infer_run_version("2026-12-27T00:16:17+08:00", explicit_version="v0.9.9", timeline=timeline) == "v0.9.9"

    tmp_cfg = FlowConfig(
        lead_model=ModelSpec(model="deepseek-chat", api_key="k", base_url="http://x"),
        flash_model=ModelSpec(model="deepseek-chat", api_key="k", base_url="http://x"),
        runs_dir=tmp_path / "runs",
        skills_dir=Path(__file__).resolve().parents[1] / "skills",
        data_dir=sample_data,
    )
    monkeypatch.setattr(srv, "cfg", tmp_cfg)
    monkeypatch.setattr(srv.manager, "cfg", tmp_cfg)
    monkeypatch.setattr(runner, "load_version_timeline", lambda: timeline)
    ws_old = RunWorkspace(tmp_cfg.runs_dir, "old_r")
    ws_old.save_meta(RunSummary(run_id="old_r", question="q_old", question_id="Q1", created_at="2026-12-26T23:45:00+08:00", status="completed"))
    ws_new = RunWorkspace(tmp_cfg.runs_dir, "new_r")
    ws_new.save_meta(RunSummary(run_id="new_r", question="q_new", question_id="Q5", created_at="2026-12-27T00:16:17+08:00", app_version="v0.7.3", status="running"))

    client = TestClient(srv.app)
    body = client.get("/api/overview").json()
    assert body["current_version"].startswith("v")
    by_id = {r["run_id"]: r["app_version"] for r in body["runs"]}
    assert by_id["old_r"] == "v0.7.2"
    assert by_id["new_r"] == "v0.7.3"


def test_lineage_endpoint_and_resume_edges(tmp_path: Path, monkeypatch, sample_data):
    # Supply a deterministic git log even in a source archive or shallow clone.
    tags = ["v0.3.0", "v0.6.5", "v0.6.6", "v0.6.7", "v0.6.8",
            "v0.7.1", "v0.7.2", "v0.7.3", "v0.7.4", "v0.7.5"]
    log = "\n".join(
        f"{i}|{i-1 if i else ''}|{i}|2026-12-27T00:00:00+08:00|tag: {tag}|release"
        for i, tag in enumerate(tags)
    )
    monkeypatch.setattr(runner, "_GRAPH_CACHE", {"ts": 0})
    with monkeypatch.context() as git:
        git.setattr(runner, "subprocess", SimpleNamespace(
            run=lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout=log)
        ))
        runner._load_git_tag_graph(force_refresh=True)
    tmp_cfg = FlowConfig(
        lead_model=ModelSpec(model="deepseek-chat", api_key="k", base_url="http://x"),
        flash_model=ModelSpec(model="deepseek-chat", api_key="k", base_url="http://x"),
        runs_dir=tmp_path / "runs",
        skills_dir=Path(__file__).resolve().parents[1] / "skills",
        data_dir=sample_data,
    )
    monkeypatch.setattr(srv, "cfg", tmp_cfg)
    monkeypatch.setattr(srv.manager, "cfg", tmp_cfg)
    RunWorkspace(tmp_cfg.runs_dir, "p_r1").save_meta(
        RunSummary(run_id="p_r1", question="q1", question_id="Q1", app_version="v0.6.7", status="budget_exhausted")
    )
    RunWorkspace(tmp_cfg.runs_dir, "c_r2").save_meta(
        RunSummary(
            run_id="c_r2",
            question="q1",
            question_id="Q1",
            app_version="v0.6.8",
            parent_run_id="p_r1",
            resumed_from_step="03_after_lead_r3",
            status="completed",
            exact_match=True,
        )
    )

    client = TestClient(srv.app)
    r = client.get("/api/lineage")
    assert r.status_code == 200
    body = r.json()
    assert body["total_versions"] >= 10
    assert body["nodes"][0]["version"] == body["latest_version"]
    assert any(e["from"] == "v0.7.2" and e["to"] == "v0.7.3" for e in body["edges"])
    assert body["resume_edges"] and body["resume_edges"][0]["parent_version"] == "v0.6.7"
    assert body["resume_edges"][0]["child_version"] == "v0.6.8"
    n_map = {n["version"]: n for n in body["nodes"]}
    assert n_map["v0.6.8"]["run_count"] == 1 and n_map["v0.6.8"]["passed"] == 1
    assert n_map["v0.6.8"]["resumed_from_versions"] == ["v0.6.7"]
    # 验证血缘图全部版本标题已中文化且可展开详细说明
    for ver in ("v0.3.0", "v0.7.1", "v0.7.3", "v0.7.4", "v0.7.5"):
        assert ver in n_map
        assert any("\u4e00" <= ch <= "\u9fff" for ch in n_map[ver]["title"]), f"{ver} title not Chinese: {n_map[ver]['title']}"
        assert len(n_map[ver]["details"]) >= 1, f"{ver} missing details"


def test_run_detail_includes_metrics_and_caches_ragas_eval(tmp_path: Path, monkeypatch, sample_data):
    import json as _json
    from deepsearch_flow.schemas import CitationRecord, TokenTotals

    tmp_cfg = FlowConfig(
        lead_model=ModelSpec(model="fake", api_key="offline", base_url="http://x"),
        flash_model=ModelSpec(model="fake", api_key="offline", base_url="http://x"),
        runs_dir=tmp_path / "runs",
        skills_dir=Path(__file__).resolve().parents[1] / "skills",
        data_dir=sample_data,
    )
    monkeypatch.setattr(srv, "cfg", tmp_cfg)
    monkeypatch.setattr(srv.manager, "cfg", tmp_cfg)
    monkeypatch.setattr(srv, "load_config", lambda **kwargs: tmp_cfg)

    ws = RunWorkspace(tmp_cfg.runs_dir, "m_r1")
    ws.save_outputs(
        summary=RunSummary(
            run_id="m_r1",
            question="Who wrote X?",
            question_id="G1",
            ground_truth="Alice",
            status="completed",
            final_answer="Alice",
            rationale="Alice wrote X.",
            citation_ids=["C1"],
            exact_match=True,
            citation_ok=True,
            lead_steps=2,
            total_tool_calls=5,
            tokens=TokenTotals(input_tokens=1000, output_tokens=200, total_tokens=1200, cache_read_tokens=400),
            elapsed_ms=12300,
        ),
        citations=[CitationRecord(id="C1", url="https://example.com", title="T", quote="Alice wrote X.", source_agent="exp")],
    )
    em = TraceEmitter(ws.trace_path, "m_r1")
    em.emit("lead_turn", agent="lead", title="R1", status="ok", data={"round": 1})
    em.emit("fetch_compress", agent="exp:r1", title="fc", status="ok", data={"url": "https://example.com", "relevant": True, "bullets": ["Alice wrote X."], "quotes": []})
    em.emit("run_end", agent="system", title="end", status="ok", data={"run_id": "m_r1"})

    class _FakeLLM:
        async def ainvoke(self, msgs):
            txt = msgs[0].content
            if "Context Recall" in txt:
                body = _json.dumps({"requirements": [{"req": "Author of X", "supported": True, "reason": "ok"}]})
            else:
                body = _json.dumps({"claims": [{"claim": "Alice wrote X", "supported": True, "reason": "ok"}]})
            return SimpleNamespace(content=body, usage_metadata={"input_tokens": 50, "output_tokens": 20, "total_tokens": 70}, response_metadata={})

    monkeypatch.setattr(srv, "build_chat_llm", lambda spec: _FakeLLM())

    client = TestClient(srv.app)
    r1 = client.get("/api/runs/m_r1")
    assert r1.status_code == 200
    m1 = r1.json()["metrics"]
    assert m1["cost"]["exact"] is True
    assert m1["rc_llm"] is None
    assert m1["cp_ap"] == 1.0

    r2 = client.post("/api/runs/m_r1/eval-metrics")
    assert r2.status_code == 200
    m2 = r2.json()["metrics"]
    assert m2["rc_llm"] == 1.0
    assert m2["faith"] == 1.0
    assert (ws.workspace_dir / "eval_metrics.json").exists()

    # Re-fetch confirms cached judge results persist automatically
    r3 = client.get("/api/runs/m_r1")
    assert r3.json()["metrics"]["faith"] == 1.0
    assert any("Faithfulness" in x["text"] for x in r3.json()["metrics"]["analysis"])
