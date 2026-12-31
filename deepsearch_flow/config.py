# -*- coding: utf-8 -*-
"""统一配置管理（修复旧版重复定义 create_llm 与 ThinkingLLM 不支持 bind_tools 的隐患）。"""
from __future__ import annotations

import os
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parents[1]
load_dotenv(PROJECT_ROOT / ".env", override=False)


def _env(name: str, default: str = "") -> str:
    val = os.getenv(name)
    return val.strip() if val is not None else default


def _env_int(name: str, default: int) -> int:
    raw = _env(name, str(default))
    try:
        return int(raw)
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    raw = _env(name, str(default))
    try:
        return float(raw)
    except ValueError:
        return default


def _env_bool(name: str, default: bool = False) -> bool:
    raw = _env(name, "true" if default else "false").lower()
    return raw in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class ModelSpec:
    model: str
    api_key: str = field(repr=False)
    base_url: str
    temperature: float = 0.2
    enable_thinking: bool = False
    timeout_s: float = 60.0
    max_tokens: int = 2400
    siliconflow_key: str = field(default="", repr=False)

    @property
    def active_model(self) -> str:
        if self.siliconflow_key:
            from .llm_route import SF_MODEL, exhausted_marker
            if not exhausted_marker(self.siliconflow_key).exists():
                return SF_MODEL
        return self.model


@dataclass(frozen=True)
class GuardrailConfig:
    max_subagent_concurrency: int = 3
    max_explorers_per_round: int = 1
    max_searches_per_explorer: int = 5
    max_searches_per_subagent: int = 8
    subagent_timeout_s: float = 180.0
    max_total_steps: int = 18
    max_total_tool_calls: int = 45
    max_total_seconds: float = 600.0
    summarize_trigger_messages: int = 18
    summarize_keep_recent: int = 8
    summarize_char_budget: int = 12000


@dataclass(frozen=True)
class RetrievalConfig:
    search_sources: str = "duckduckgo,serper,iqs,tavily,bocha,exa"
    per_source_results: int = 5
    max_results: int = 10
    search_timeout_s: float = 20.0
    rerank_topk: int = 4
    fetch_mode: str = "hybrid"
    fetch_timeout_s: float = 20.0
    fetch_query_topk: int = 8
    fetch_query_chunk_size: int = 800
    fetch_query_chunk_overlap: int = 120
    compress_max_doc_chars: int = 8000
    jina_base_url: str = "https://r.jina.ai/"
    jina_api_key: str = ""
    hyp_escalate_to_verifier: bool = False
    search_primary_sources: str = ""


@dataclass(frozen=True)
class FlowConfig:
    lead_model: ModelSpec
    flash_model: ModelSpec
    mentor_model: Optional[ModelSpec] = None
    guardrails: GuardrailConfig = field(default_factory=GuardrailConfig)
    retrieval: RetrievalConfig = field(default_factory=RetrievalConfig)
    runs_dir: Path = PROJECT_ROOT / "runs"
    skills_dir: Path = PROJECT_ROOT / "skills"
    data_dir: Path = PROJECT_ROOT / "data"
    ui_host: str = "127.0.0.1"
    ui_port: int = 18780


def load_config(*, require_api_key: bool = True) -> FlowConfig:
    api_key = _env("DASHSCOPE_API_KEY") or _env("OPENAI_API_KEY")
    if require_api_key and not api_key:
        raise RuntimeError(
            "缺少 DASHSCOPE_API_KEY（或 OPENAI_API_KEY）。"
            f"请检查 {PROJECT_ROOT / '.env'}。"
        )
    base_url = _env(
        "DEEPRESEARCH_BASE_URL",
        "https://dashscope.aliyuncs.com/compatible-mode/v1",
    )
    lead_model = ModelSpec(
        model=_env("DEEPRESEARCH_MODEL", "qwen3.5-plus"),
        api_key=api_key,
        base_url=base_url,
        temperature=_env_float("DEEPRESEARCH_TEMPERATURE", 0.2),
        enable_thinking=_env_bool("ENABLE_THINKING", False),
        timeout_s=_env_float("LEAD_TIMEOUT_S", 90.0),
        max_tokens=_env_int("LEAD_MAX_TOKENS", 2400),
    )
    flash_model = ModelSpec(
        model=_env("FLASH_MODEL", "qwen-flash"),
        api_key=api_key,
        base_url=base_url,
        temperature=_env_float("FLASH_TEMPERATURE", 0.1),
        enable_thinking=False,
        timeout_s=_env_float("FLASH_TIMEOUT_S", 45.0),
        max_tokens=_env_int("FLASH_MAX_TOKENS", 1800),
    )
    guardrails = GuardrailConfig(
        max_subagent_concurrency=max(1, _env_int("MAX_SUBAGENT_CONCURRENCY", 3)),
        max_explorers_per_round=max(1, _env_int("MAX_EXPLORERS_PER_ROUND", 1)),
        max_searches_per_explorer=max(1, _env_int("MAX_SEARCHES_PER_EXPLORER", 5)),
        max_searches_per_subagent=max(1, _env_int("MAX_SEARCHES_PER_SUBAGENT", 8)),
        subagent_timeout_s=max(10.0, _env_float("SUBAGENT_TIMEOUT_S", 180.0)),
        max_total_steps=max(4, _env_int("MAX_TOTAL_STEPS", 18)),
        max_total_tool_calls=max(4, _env_int("MAX_TOTAL_TOOL_CALLS", 45)),
        max_total_seconds=max(30.0, _env_float("MAX_TOTAL_SECONDS", 600.0)),
        summarize_trigger_messages=max(6, _env_int("SUMMARIZE_TRIGGER_MESSAGES", 18)),
        summarize_keep_recent=max(2, _env_int("SUMMARIZE_KEEP_RECENT", 8)),
        summarize_char_budget=max(2000, _env_int("SUMMARIZE_CHAR_BUDGET", 12000)),
    )
    retrieval = RetrievalConfig(
        search_sources=_env("SEARCH_SOURCES", RetrievalConfig.search_sources),
        search_primary_sources=_env("SEARCH_PRIMARY_SOURCES"),
        per_source_results=max(1, _env_int("SEARCH_PER_SOURCE_RESULTS", 5)),
        max_results=max(3, _env_int("SEARCH_MAX_RESULTS", 10)),
        search_timeout_s=max(5.0, _env_float("SEARCH_TIMEOUT_S", 20.0)),
        rerank_topk=max(1, _env_int("RERANK_TOPK", 4)),
        fetch_mode=_env("FETCH_MODE", "hybrid").lower(),
        fetch_timeout_s=max(5.0, _env_float("FETCH_TIMEOUT_S", 20.0)),
        fetch_query_topk=max(1, _env_int("FETCH_QUERY_TOPK", RetrievalConfig.fetch_query_topk)),
        fetch_query_chunk_size=max(200, _env_int("FETCH_QUERY_CHUNK_SIZE", 800)),
        fetch_query_chunk_overlap=max(0, _env_int("FETCH_QUERY_CHUNK_OVERLAP", 120)),
        compress_max_doc_chars=max(1000, _env_int("COMPRESS_MAX_DOC_CHARS", RetrievalConfig.compress_max_doc_chars)),
        jina_base_url=_env("JINA_READER_BASE_URL", "https://r.jina.ai/"),
        jina_api_key=_env("JINA_API_KEY", ""),
        hyp_escalate_to_verifier=_env_bool("HYP_ESCALATE_TO_VERIFIER", False),
    )
    mentor_model = ModelSpec(
        model=_env("MENTOR_MODEL", lead_model.model),
        api_key=_env("MENTOR_API_KEY", lead_model.api_key),
        base_url=_env("MENTOR_BASE_URL", lead_model.base_url),
        temperature=_env_float("MENTOR_TEMPERATURE", lead_model.temperature),
        enable_thinking=_env_bool("MENTOR_ENABLE_THINKING", lead_model.enable_thinking),
        timeout_s=_env_float("MENTOR_TIMEOUT_S", lead_model.timeout_s),
        max_tokens=_env_int("MENTOR_MAX_TOKENS", lead_model.max_tokens),
    )
    if _env_bool("SILICONFLOW_FIRST"):
        sf_key = _env("SILICONFLOW_API_KEY")
        if not sf_key:
            raise RuntimeError("启用硅基流动优先时必须配置 SILICONFLOW_API_KEY。")
        for spec in (lead_model, flash_model, mentor_model):
            if spec.base_url.rstrip("/") not in ("https://api.deepseek.com", "https://api.deepseek.com/v1"):
                raise RuntimeError("硅基流动的备用接口必须为 DeepSeek 官方地址。")
        lead_model = replace(lead_model, siliconflow_key=sf_key)
        flash_model = replace(flash_model, siliconflow_key=sf_key)
        mentor_model = replace(mentor_model, siliconflow_key=sf_key)
    runs_dir = Path(_env("DEEPSEARCH_FLOW_RUNS_DIR", str(PROJECT_ROOT / "runs")))
    return FlowConfig(
        lead_model=lead_model,
        flash_model=flash_model,
        mentor_model=mentor_model,
        guardrails=guardrails,
        retrieval=retrieval,
        runs_dir=runs_dir,
        skills_dir=PROJECT_ROOT / "skills",
        data_dir=PROJECT_ROOT / "data",
        ui_host=_env("FLOW_UI_HOST", "127.0.0.1"),
        ui_port=_env_int("FLOW_UI_PORT", 18780),
    )


def build_chat_llm(spec: ModelSpec, *, emitter=None):
    if not spec.siliconflow_key:
        return _chat_client(spec)
    from .llm_route import BalanceFallback, SF_BASE, SF_MODEL, exhausted_marker
    primary = replace(spec, model=SF_MODEL, base_url=SF_BASE, api_key=spec.siliconflow_key)
    return BalanceFallback(
        _chat_client(primary), _chat_client(spec), exhausted_marker(spec.siliconflow_key), emitter
    )


def _chat_client(spec: ModelSpec):
    """统一构造支持 native bind_tools() 的 ChatOpenAI 实例。"""
    from langchain_openai import ChatOpenAI

    kwargs = {
        "model": spec.model,
        "api_key": spec.api_key,
        "base_url": spec.base_url,
        "temperature": spec.temperature,
        "timeout": spec.timeout_s,
        "max_tokens": spec.max_tokens,
    }
    if spec.siliconflow_key:
        from .llm_route import SF_BASE
        if spec.base_url.rstrip("/") == SF_BASE:
            kwargs["extra_body"] = {"enable_thinking": spec.enable_thinking}
        else:
            kwargs["extra_body"] = {"thinking": {"type": "enabled" if spec.enable_thinking else "disabled"}}
    elif spec.enable_thinking:
        if "deepseek.com" in (spec.base_url or "").lower():
            kwargs["extra_body"] = {"thinking": {"type": "enabled"}}
        else:
            kwargs["extra_body"] = {"enable_thinking": True}
    return ChatOpenAI(**kwargs)


def extract_token_usage(response) -> dict[str, int]:
    """兼容 LangChain / OpenAI / DeepSeek 多种响应结构，提取真实 token 与缓存命中用量。"""
    usage = getattr(response, "usage_metadata", None)
    meta = getattr(response, "response_metadata", None) or {}
    tu = meta.get("token_usage") or meta.get("usage") or {}
    cache_read = 0
    if isinstance(usage, dict):
        details = usage.get("input_token_details") or {}
        if isinstance(details, dict):
            cache_read = int(details.get("cache_read") or details.get("cached_tokens") or 0)
    if not cache_read and isinstance(tu, dict):
        ptd = tu.get("prompt_tokens_details") or {}
        cache_read = int(
            tu.get("prompt_cache_hit_tokens")
            or (ptd.get("cached_tokens") if isinstance(ptd, dict) else 0)
            or 0
        )
    if isinstance(usage, dict):
        inp = int(usage.get("input_tokens") or usage.get("prompt_tokens") or 0)
        out = int(usage.get("output_tokens") or usage.get("completion_tokens") or 0)
        tot = int(usage.get("total_tokens") or (inp + out))
        return {
            "input_tokens": inp,
            "output_tokens": out,
            "total_tokens": tot,
            "cache_read_tokens": max(0, min(cache_read, inp)),
        }
    if isinstance(tu, dict):
        inp = int(tu.get("prompt_tokens") or tu.get("input_tokens") or 0)
        out = int(tu.get("completion_tokens") or tu.get("output_tokens") or 0)
        tot = int(tu.get("total_tokens") or (inp + out))
        return {
            "input_tokens": inp,
            "output_tokens": out,
            "total_tokens": tot,
            "cache_read_tokens": max(0, min(cache_read, inp)),
        }
    return {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0, "cache_read_tokens": 0}


class ContentFilterError(RuntimeError):
    """模型服务端返回 finish_reason=content_filter（输出被清空）。"""


def is_content_filtered(response) -> bool:
    """显式检测服务端 finish_reason == 'content_filter'，不做任何绕过。"""
    meta = getattr(response, "response_metadata", None) or {}
    if not isinstance(meta, dict):
        return False
    return str(meta.get("finish_reason") or "").strip().lower() == "content_filter"
