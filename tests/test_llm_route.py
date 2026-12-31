"""Exercise real chat serialization and API exceptions with offline HTTP responses."""
import asyncio
import json
from dataclasses import replace
from unittest.mock import Mock

import pytest
from openai import APIStatusError, DefaultAsyncHttpxClient

# Match the OpenAI SDK transport, which can differ from the web search client.
if any(cls.__module__.startswith("httpx2") for cls in DefaultAsyncHttpxClient.__mro__):
    import httpx2 as httpx
else:
    import httpx

from deepsearch_flow import llm_route
from deepsearch_flow.config import build_chat_llm, load_config


@pytest.fixture
def configured(monkeypatch, tmp_path):
    monkeypatch.setattr(llm_route, "STATE_DIR", tmp_path)
    for name, value in {
        "SILICONFLOW_FIRST": "true", "SILICONFLOW_API_KEY": "sf-test",
        "DASHSCOPE_API_KEY": "ds-test", "MENTOR_API_KEY": "ds-test",
        "DEEPRESEARCH_BASE_URL": "https://api.deepseek.com/v1",
        "MENTOR_BASE_URL": "https://api.deepseek.com/v1",
        "DEEPRESEARCH_MODEL": "deepseek-flash", "MENTOR_MODEL": "deepseek-flash",
        "FLASH_MODEL": "deepseek-flash", "ENABLE_THINKING": "false",
    }.items():
        monkeypatch.setenv(name, value)
    return load_config()


@pytest.fixture
def calls(monkeypatch):
    sent = []

    async def send(self, request, **kwargs):
        body = json.loads(request.content)
        sent.append((request.url.host, body))
        if request.url.host == "api.siliconflow.cn":
            assert request.headers["authorization"] == "Bearer sf-test"
            assert body["model"] == llm_route.SF_MODEL
            assert body["enable_thinking"] is False
            error = body["messages"][-1]["content"]
            if error == "empty":
                return httpx.Response(403, request=request, json={"code": 30001, "message": "balance is insufficient"})
            if error == "nested":
                return httpx.Response(402, request=request, json={"error": {"code": "insufficient_balance"}})
            if error == "forbidden":
                return httpx.Response(403, request=request, json={"message": "permission denied"})
        else:
            assert request.url.host == "api.deepseek.com"
            assert request.headers["authorization"] == "Bearer ds-test"
            assert body["model"] == "deepseek-flash"
            assert body["thinking"] == {"type": "disabled"}
        return httpx.Response(200, request=request, json={
            "id": "test", "object": "chat.completion", "model": body["model"], "created": 1,
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": "ok"}}],
        })

    monkeypatch.setattr(DefaultAsyncHttpxClient, "send", send)
    return sent


@pytest.mark.parametrize("reason", ["empty", "nested"])
async def test_retry_bound_request_and_stay_on_backup(configured, calls, reason):
    emitter = Mock()
    lead = build_chat_llm(configured.lead_model, emitter=emitter)
    other = build_chat_llm(configured.flash_model)
    assert (await other.ainvoke("normal")).content == "ok"
    bound = lead.bind_tools([{"name": "lookup", "description": "test",
                              "parameters": {"type": "object", "properties": {}}}])
    assert (await bound.ainvoke(reason)).content == "ok"
    assert calls[1][1]["messages"] == calls[2][1]["messages"]
    assert calls[1][1]["tools"] == calls[2][1]["tools"]
    emitter.emit.assert_called_once()
    assert configured.flash_model.active_model == "deepseek-flash"
    await other.ainvoke("another")
    await build_chat_llm(load_config().mentor_model).ainvoke("new-client")
    assert [host for host, _ in calls] == ["api.siliconflow.cn"] * 2 + ["api.deepseek.com"] * 3
    assert replace(configured.lead_model, siliconflow_key="another").active_model == llm_route.SF_MODEL


async def test_permissions_do_not_spend_backup(configured, calls):
    with pytest.raises(APIStatusError):
        await build_chat_llm(configured.lead_model).ainvoke("forbidden")
    assert len(calls) == 1
    assert configured.lead_model.active_model == llm_route.SF_MODEL


async def test_parallel_exhaustion_once(configured, calls):
    emitter = Mock()
    model = build_chat_llm(configured.lead_model, emitter=emitter)
    results = await asyncio.gather(*(model.ainvoke("empty") for _ in range(3)))
    assert [r.content for r in results] == ["ok"] * 3
    assert sum(host == "api.deepseek.com" for host, _ in calls) == 3
    emitter.emit.assert_called_once()


def test_only_quota_not_rate_limit_or_outage():
    for status, code in [(429, "rate_limit_exceeded"), (503, "server_error"), (401, "invalid_key")]:
        response = httpx.Response(status, request=httpx.Request("POST", "https://example.org"))
        assert not llm_route.balance_error(APIStatusError("error", response=response, body={"code": code}))


def test_opt_out(configured, monkeypatch):
    monkeypatch.setenv("SILICONFLOW_FIRST", "false")
    assert not load_config().flash_model.siliconflow_key
