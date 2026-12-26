from __future__ import annotations

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from deepsearch_flow.config import GuardrailConfig
from deepsearch_flow.middlewares import (
    BudgetGuard,
    enforce_subagent_limit,
    maybe_summarize_messages,
    repair_dangling_tool_calls,
    strip_task_tool,
)


def test_repair_dangling_tool_calls():
    msgs = [
        HumanMessage(content="hi"),
        AIMessage(
            content="",
            tool_calls=[
                {"id": "c1", "name": "task", "args": {}},
                {"id": "c2", "name": "task", "args": {}},
            ],
        ),
        ToolMessage(tool_call_id="c1", name="task", content="ok"),
        HumanMessage(content="next"),
    ]
    repaired, count = repair_dangling_tool_calls(msgs)
    assert count == 1
    assert isinstance(repaired[3], ToolMessage)
    assert repaired[3].tool_call_id == "c2"
    assert "DanglingToolCall" in repaired[3].content


def test_subagent_limit_caps_and_blocks_recursion():
    tcs = [{"id": f"t{i}", "name": "task", "args": {}} for i in range(5)]
    tcs.append({"id": "sk1", "name": "load_skill", "args": {"name": "deep_search"}})

    res = enforce_subagent_limit(tcs, max_concurrency=3, allow_task_tool=True)
    assert len(res.kept_task_calls) == 3
    assert len(res.dropped_task_calls) == 2
    assert len(res.other_calls) == 1

    blocked = enforce_subagent_limit(tcs, max_concurrency=3, allow_task_tool=False)
    assert blocked.kept_task_calls == []
    assert len(blocked.dropped_task_calls) == 5

    class _FakeTool:
        def __init__(self, name: str):
            self.name = name

    stripped = strip_task_tool([_FakeTool("task"), _FakeTool("web_search"), _FakeTool("load_skill")])
    assert [t.name for t in stripped] == ["web_search", "load_skill"]


async def test_summarization_preserves_tool_pairs():
    class _FakeFlash:
        async def ainvoke(self, messages):
            return AIMessage(content="- 已确认母公司：腾讯\n- 已实证别名：Bucky / 雄鹿 / 重炮 [C1]")

    msgs = [
        HumanMessage(content="q"),
        AIMessage(content="", tool_calls=[{"id": "a1", "name": "task", "args": {}}]),
        ToolMessage(tool_call_id="a1", name="task", content="result 1"),
        AIMessage(content="", tool_calls=[{"id": "a2", "name": "task", "args": {}}]),
        ToolMessage(tool_call_id="a2", name="task", content="result 2"),
        HumanMessage(content="keep me"),
    ]
    cfg = GuardrailConfig(summarize_trigger_messages=4, summarize_keep_recent=2)
    recent, summary, triggered = await maybe_summarize_messages(
        msgs, existing_summary="", cfg=cfg, flash_llm=_FakeFlash()
    )
    assert triggered is True
    assert "雄鹿" in summary
    # 绝不以孤立 ToolMessage 开头
    assert not isinstance(recent[0], ToolMessage)


def test_budget_guard_limits():
    g = BudgetGuard(GuardrailConfig(max_total_steps=2, max_total_tool_calls=3, max_total_seconds=60.0))
    assert g.check()[0] is True
    g.consume_step()
    g.consume_step()
    ok, reason = g.check()
    assert ok is False and "lead_steps_exceeded" in reason
