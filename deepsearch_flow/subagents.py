# -*- coding: utf-8 -*-
"""专职子代理执行器（explorer / verifier · v0.2.0）：
- 修复末轮空总结 Bug：若达到 max_turns 仍停在工具调用，追加一次无工具强制总结回合，绝不丢弃已抓证据
- verifier 支持 4 态裁决：supported / rejected / insufficient / premise_conflict（质疑上游前提）
- 支持携带临时简报副本（draft_id + draft_context）定向验证替代假设
- 物理移除 task() 工具（strip_task_tool）+ 单子代理独立 timeout_s 隔离
"""
from __future__ import annotations

import asyncio
import json
import re
import time
from typing import Any, Callable, Literal, Optional

from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage
from langchain_core.tools import tool

from .config import FlowConfig, extract_token_usage
from .events import TraceEmitter
from .middlewares import BudgetGuard, repair_dangling_tool_calls, strip_task_tool
from .schemas import BriefDraft, CitationRecord, ResearchBrief, SearchBatch, SubagentResult
from .skills import SkillRegistry
from .tools.citations import CitationRegistry
from .tools.compress import compress_document
from .tools.fetch_tool import HybridFetcher, JinaReaderFetcher, SimpleFetcher
from .tools.rerank import rerank_search_results
from .tools.search_tool import MultiSourceSearcher
from .workspace import RunWorkspace

EXPLORER_SYSTEM = """你是 DeepSearch_Flow 的 **explorer（宽搜与线索挖掘子代理）**。
你运行在隔离隔间中，只能使用提供的搜索与技能工具（不能再派生子代理）。

职责：
1. 围绕给定任务构造精准、多样化的查询（必要时并用中英文、官方名、港台/早期译名）。
2. **只按本端已证实的硬约束独立检索**：不要把另一端尚未闭环的猜测词绑死在查询里；先挖出真实候选名与特征属性，留给下游交叉对撞。
3. 检查搜索回执里的 `source_errors` 和 `empty_reason`：若是源报错，换词重试，绝不误判为“不存在”。
4. 若网页实证了某实体的其他正式名/别名，必须完整记入最终 JSON 的 `aliases` 中。
5. 发现多个合理候选时全部列出，交给下游 `verifier` 独立反向核验。
6. 遇阻时可调用 `load_skill("deep_search")` 展开完整策略。

完成搜查后，严格输出一个 JSON 对象（不要 markdown 代码块，不要额外寒暄）：
{{"summary": "简洁实证结论（附 [C#] 引用）", "candidates": ["候选1", "候选2"], "aliases": {{"候选1": ["别名A", "英文名"]}}, "citation_ids": ["C1", "C2"]}}"""

VERIFIER_SYSTEM = """你是 DeepSearch_Flow 的 **verifier（独立反向核验与前提质疑子代理）**。
你运行在隔离隔间中，一次只核验一个候选实体或一条替代假设，只能使用提供的搜索与技能工具（不能再派生子代理）。

核心原则（反推核验 + 可质疑上游一切结论）：
1. **假设候选就是答案，反向逐条核对原题硬约束**：缺直接证据只能判 `insufficient`，不得因“未见反证”判 `supported`。
2. **区分“候选错了”还是“上游简报/前提理解偏了”**：
   - 若某候选已吻合多项强约束，唯独与上游某条假设/分类/译名矛盾，先用该候选的真实实体反向检索验证冲突点；
   - 若反向检索表明**上游前提可能窄化或有误**，且当前尚未全链闭合，裁决为 **`premise_conflict`**，并在 `summary` 中清晰写明“冲突的旧假设 + 建议的替代方向 + 实证引用 [C#]”；
   - 若反向核验已拿到完整实证把断链彻底接通，直接裁决为 `supported` 并给出全部关键 `[C#]`。
3. 严防同名不同义污染（核对领域、主体、年代是否一致）。
4. 必要时调用 `load_skill("verify_entity")` 展开完整核验守则。

完成核验后，严格输出一个 JSON 对象（不要 markdown 代码块，不要额外寒暄）：
{{"verdict": "supported|rejected|insufficient|premise_conflict", "summary": "逐条硬约束核验依据与冲突分析（注明 [C#]）", "candidates": ["通过或强候选名"], "aliases": {{"实体": ["实证别名"]}}, "citation_ids": ["C1"]}}"""


def _parse_json_dict(text: str) -> Optional[dict]:
    cleaned = (text or "").strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        obj = json.loads(cleaned)
        return obj if isinstance(obj, dict) else None
    except Exception:
        pass
    m = re.search(r"\{.*\}", cleaned, flags=re.DOTALL)
    if not m:
        return None
    try:
        obj = json.loads(m.group(0))
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


async def execute_search_pipeline(
    *,
    query: str,
    objective: str,
    question: str,
    agent_label: str,
    parent_span_id: str,
    cfg: FlowConfig,
    searcher: MultiSourceSearcher,
    fetcher: HybridFetcher | SimpleFetcher | JinaReaderFetcher,
    flash_llm: Any,
    citations: CitationRegistry,
    workspace: RunWorkspace,
    emitter: TraceEmitter,
    token_sink: Callable[[dict[str, int]], None],
    budget: BudgetGuard,
    seen_urls: set[str],
    source_errors_acc: dict[str, str],
) -> tuple[str, list[str], dict[str, list[str]]]:
    """原子检索流水线：多源搜索(快照+报错透传) → 快模型重排 → 并发抓取 → 压缩提别名与引文 → 登记引用。"""
    t0 = time.perf_counter()
    span_id = f"{parent_span_id}_q_{budget.tool_calls}"
    batch: SearchBatch = await searcher.search_batch(query, workspace=workspace, use_cache=True)
    for k, v in batch.source_errors.items():
        source_errors_acc[f"{query[:32]}::{k}"] = v

    emitter.emit(
        "search_batch",
        span_id=f"{span_id}_search",
        parent_id=parent_span_id,
        agent=agent_label,
        title=f"搜索: {query}" + (" [缓存]" if batch.from_cache else ""),
        status="warn" if batch.source_errors else ("ok" if batch.results else "empty"),
        elapsed_ms=batch.elapsed_ms,
        data={
            "query": query,
            "result_count": len(batch.results),
            "source_counts": batch.source_counts,
            "source_errors": batch.source_errors,
            "empty_reason": batch.empty_reason,
            "from_cache": batch.from_cache,
        },
    )

    if not batch.results:
        payload = {
            "query": query,
            "empty_reason": batch.empty_reason,
            "source_counts": batch.source_counts,
            "source_errors": batch.source_errors,
            "evidence": [],
        }
        return json.dumps(payload, ensure_ascii=False), [], {}

    t_rr = time.perf_counter()
    ranked = await rerank_search_results(
        flash_llm,
        question=question,
        objective=objective,
        query=query,
        results=batch.results,
        top_k=cfg.retrieval.rerank_topk,
        token_sink=token_sink,
    )
    emitter.emit(
        "rerank",
        span_id=f"{span_id}_rerank",
        parent_id=parent_span_id,
        agent=agent_label,
        title=f"重排: {sum(1 for x in ranked if x.kept)}/{len(ranked)} 页通过抓取阈值",
        status="ok",
        elapsed_ms=int((time.perf_counter() - t_rr) * 1000),
        data={"query": query, "ranked": [r.model_dump() for r in ranked]},
    )

    to_fetch = []
    for item in ranked:
        if not item.kept:
            continue
        norm = MultiSourceSearcher._normalize_url(item.url)
        if norm and norm in seen_urls:
            continue
        if norm:
            seen_urls.add(norm)
        to_fetch.append(item)

    if not to_fetch:
        payload = {
            "query": query,
            "note": "重排后的候选 URL 在当前隔间已抓取过",
            "ranked_top": [r.model_dump() for r in ranked[:3]],
            "evidence": [],
        }
        return json.dumps(payload, ensure_ascii=False), [], {}

    async def _fetch_and_compress(item):
        tf = time.perf_counter()
        try:
            doc = await asyncio.wait_for(
                fetcher.fetch(item.url, query=f"{objective} {query}"),
                timeout=cfg.retrieval.fetch_timeout_s + 5.0,
            )
        except Exception as exc:
            emitter.emit(
                "fetch",
                span_id=f"{span_id}_f_{abs(hash(item.url)) % 9999}",
                parent_id=parent_span_id,
                agent=agent_label,
                title=f"抓取失败: {item.title[:36] or item.url[:36]}",
                status="warn",
                elapsed_ms=int((time.perf_counter() - tf) * 1000),
                data={"url": item.url, "error": f"{type(exc).__name__}: {str(exc)[:160]}"},
            )
            return None

        ev = await compress_document(
            flash_llm,
            question=question,
            objective=objective,
            doc=doc,
            max_doc_chars=cfg.retrieval.compress_max_doc_chars,
            token_sink=token_sink,
        )
        registered_cids: list[str] = []
        if ev.relevant:
            quotes = ev.quotes or (ev.bullets[:2] if ev.bullets else [])
            for q_txt in quotes[:2]:
                rec: CitationRecord = citations.add(
                    url=ev.url,
                    title=ev.title or item.title,
                    quote=q_txt,
                    claim_hint=objective,
                    source_agent=agent_label,
                    verified=(agent_label.startswith("verifier")),
                )
                registered_cids.append(rec.id)
        emitter.emit(
            "fetch_compress",
            span_id=f"{span_id}_fc_{abs(hash(item.url)) % 9999}",
            parent_id=parent_span_id,
            agent=agent_label,
            title=f"{'提取有效' if ev.relevant else '判定无关'}: {(ev.title or item.title)[:34]}",
            status="ok" if ev.relevant else "muted",
            elapsed_ms=int((time.perf_counter() - tf) * 1000),
            data={
                "url": ev.url,
                "fetcher": doc.fetcher,
                "quality": doc.quality,
                "relevant": ev.relevant,
                "bullets": ev.bullets,
                "aliases": ev.aliases,
                "quotes": ev.quotes,
                "citation_ids": registered_cids,
            },
        )
        return (ev, registered_cids)

    raw_items = await asyncio.gather(*(_fetch_and_compress(it) for it in to_fetch), return_exceptions=True)
    evidences_out = []
    cids_all: list[str] = []
    aliases_acc: dict[str, list[str]] = {}
    for row in raw_items:
        if not row or isinstance(row, Exception):
            continue
        ev, cids = row
        if not ev.relevant:
            continue
        cids_all.extend(cids)
        if ev.aliases:
            aliases_acc.setdefault("extracted", [])
            for a in ev.aliases:
                if a not in aliases_acc["extracted"]:
                    aliases_acc["extracted"].append(a)
        evidences_out.append(
            {
                "citation_ids": cids,
                "title": ev.title,
                "url": ev.url,
                "bullets": ev.bullets,
                "aliases": ev.aliases,
                "quotes": ev.quotes,
            }
        )

    payload = {
        "query": query,
        "empty_reason": batch.empty_reason,
        "source_counts": batch.source_counts,
        "source_errors": batch.source_errors,
        "elapsed_ms": int((time.perf_counter() - t0) * 1000),
        "evidence": evidences_out,
    }
    return json.dumps(payload, ensure_ascii=False), cids_all, aliases_acc


async def run_subagent(
    *,
    task_id: str,
    agent_type: Literal["explorer", "verifier"],
    instruction: str,
    context_mode: Literal["isolated", "snapshot"],
    focus_entity: str,
    question: str,
    brief: ResearchBrief,
    snapshot_summary: str,
    known_aliases: dict[str, list[str]],
    cfg: FlowConfig,
    flash_llm: Any,
    searcher: MultiSourceSearcher,
    fetcher: HybridFetcher | SimpleFetcher | JinaReaderFetcher,
    skills: SkillRegistry,
    citations: CitationRegistry,
    workspace: RunWorkspace,
    emitter: TraceEmitter,
    budget: BudgetGuard,
    token_sink: Callable[[dict[str, int]], None],
    draft: Optional[BriefDraft] = None,
    cancel_event: Optional[asyncio.Event] = None,
) -> SubagentResult:
    """在独立隔间运行一次 explorer 或 verifier 子代理，强制超时隔离并禁止递归派生。"""
    t0 = time.perf_counter()
    agent_label = f"{agent_type}:{task_id}"
    span_id = f"sub_{task_id}"
    draft_id = draft.draft_id if draft is not None else ""
    emitter.emit(
        "subagent_start",
        span_id=span_id,
        parent_id="lead",
        agent=agent_label,
        title=f"启动 {agent_type} ({context_mode}" + (f" · 副本 {draft_id}" if draft_id else "") + f"): {instruction[:48]}",
        status="running",
        data={
            "task_id": task_id,
            "agent_type": agent_type,
            "context_mode": context_mode,
            "draft_id": draft_id,
            "focus_entity": focus_entity,
            "instruction": instruction,
        },
    )

    local_tokens = 0
    local_tool_calls = 0
    search_quota = (
        cfg.guardrails.max_searches_per_explorer
        if agent_type == "explorer"
        else cfg.guardrails.max_searches_per_verifier
    )
    seen_urls: set[str] = set()
    cids_seen: list[str] = []
    aliases_seen: dict[str, list[str]] = {}
    source_errors_acc: dict[str, str] = {}
    transcript_log: list[dict[str, Any]] = []

    def _local_sink(usage: dict[str, int]) -> None:
        nonlocal local_tokens
        local_tokens += int(usage.get("total_tokens") or 0)
        token_sink(usage)

    @tool("web_search")
    async def web_search_tool(query: str, objective: str = "") -> str:
        """执行多源网络搜索 → 快模型重排 → 并发抓取 → 提取事实、别名与引用 ID。"""
        nonlocal local_tool_calls
        if local_tool_calls >= search_quota:
            emitter.emit(
                "middleware_block",
                parent_id=span_id,
                agent=agent_label,
                title=f"子代理搜索配额已满 ({local_tool_calls}/{search_quota})，转入总结",
                status="warn",
                data={"reason": "subagent_search_quota_exceeded", "quota": search_quota},
            )
            return json.dumps(
                {
                    "error": f"subagent_search_quota_exceeded({local_tool_calls}/{search_quota})",
                    "note": "本隔间搜索配额已用完，请立即停止调工具，仅基于已拿到证据输出 JSON 总结。",
                },
                ensure_ascii=False,
            )
        ok, reason = budget.check()
        if not ok:
            return json.dumps({"error": f"budget_exhausted:{reason}"}, ensure_ascii=False)
        budget.consume_tools(1)
        local_tool_calls += 1
        text, cids, als = await execute_search_pipeline(
            query=query,
            objective=objective or instruction,
            question=question,
            agent_label=agent_label,
            parent_span_id=span_id,
            cfg=cfg,
            searcher=searcher,
            fetcher=fetcher,
            flash_llm=flash_llm,
            citations=citations,
            workspace=workspace,
            emitter=emitter,
            token_sink=_local_sink,
            budget=budget,
            seen_urls=seen_urls,
            source_errors_acc=source_errors_acc,
        )
        for cid in cids:
            if cid not in cids_seen:
                cids_seen.append(cid)
        for k, vals in als.items():
            dst = aliases_seen.setdefault(k, [])
            for v in vals:
                if v not in dst:
                    dst.append(v)
        return text

    @tool("load_skill")
    def load_skill_tool(name: str) -> str:
        """按需展开 SKILL.md 策略正文（可选：deep_search / verify_entity）。"""
        content = skills.load_skill(name)
        emitter.emit(
            "skill_load",
            span_id=f"{span_id}_skill_{name}",
            parent_id=span_id,
            agent=agent_label,
            title=f"按需加载 SKILL: {name}",
            status="ok" if content else "warn",
            data={"skill": name, "loaded": bool(content)},
        )
        return content or f"未找到技能：{name}"

    worker_tools = strip_task_tool([web_search_tool, load_skill_tool])
    llm_with_tools = flash_llm.bind_tools(worker_tools)
    tool_map = {t.name: t for t in worker_tools}

    sys_base = EXPLORER_SYSTEM if agent_type == "explorer" else VERIFIER_SYSTEM
    sys_prompt = f"{sys_base}\n\n{skills.render_index_prompt()}"

    context_lines = [
        f"原始问题：{question}",
        f"硬约束：{'；'.join(brief.hard_constraints) or '详见原题'}",
        f"当前主简报版本：v{brief.version}",
        f"当前子任务：{instruction}",
    ]
    if focus_entity:
        context_lines.append(f"重点核验对象：{focus_entity}")
    if draft is not None:
        context_lines.append(
            f"【临时简报副本 {draft.draft_id}（待验证，尚未写回主简报）】\n"
            f"- 质疑的旧假设：{draft.target_assumption}\n"
            f"- 替代新假设：{draft.new_hypothesis}\n"
            f"- 质疑理由：{draft.reason}\n"
            "请围绕该临时副本的替代新假设重点查证，给出明确实证与引用 ID。"
        )
    if context_mode == "snapshot":
        if snapshot_summary.strip():
            context_lines.append(f"阶段精简快照（snapshot）：\n{snapshot_summary.strip()}")
        if known_aliases:
            context_lines.append(f"已知实证别名：{json.dumps(known_aliases, ensure_ascii=False)}")

    messages: list[Any] = [SystemMessage(content=sys_prompt), HumanMessage(content="\n".join(context_lines))]
    max_turns = 5 if agent_type == "explorer" else 4
    timeout_s = min(cfg.guardrails.subagent_timeout_s, budget.remaining_seconds())

    async def _loop() -> SubagentResult:
        nonlocal messages
        final_text = ""
        ended_with_tools = False
        for turn in range(1, max_turns + 1):
            if cancel_event is not None and cancel_event.is_set():
                raise asyncio.CancelledError("user_stopped")
            ok, reason = budget.check()
            if not ok:
                return SubagentResult(
                    task_id=task_id,
                    agent_type=agent_type,
                    instruction=instruction,
                    context_mode=context_mode,
                    draft_id=draft_id,
                    status="budget_blocked",
                    summary=f"总预算触发熔断：{reason}",
                    citation_ids=cids_seen,
                    source_errors=source_errors_acc,
                    tool_calls=local_tool_calls,
                    tokens=local_tokens,
                    elapsed_ms=int((time.perf_counter() - t0) * 1000),
                )

            messages, _ = repair_dangling_tool_calls(
                messages, emitter=emitter, agent=agent_label, parent_id=span_id
            )
            resp = await llm_with_tools.ainvoke(messages)
            _local_sink(extract_token_usage(resp))
            messages.append(resp)
            final_text = str(getattr(resp, "content", "") or "").strip()
            tcs = getattr(resp, "tool_calls", None) or []
            transcript_log.append(
                {
                    "turn": turn,
                    "content": final_text[:1200],
                    "tool_calls": [{"name": tc.get("name"), "args": tc.get("args")} for tc in tcs],
                }
            )
            if not tcs:
                ended_with_tools = False
                break

            ended_with_tools = True
            quota_hit = False
            for tc in tcs:
                name = str(tc.get("name") or "")
                tc_id = str(tc.get("id") or f"{task_id}_{turn}_{name}")
                args = tc.get("args") or {}
                if name not in tool_map:
                    messages.append(
                        ToolMessage(
                            tool_call_id=tc_id,
                            name=name,
                            content=f"[middleware:SubagentLimit] 工具 `{name}` 在子代理隔间内不可用（禁止递归派生或未知工具）。",
                        )
                    )
                    continue
                try:
                    out = await tool_map[name].ainvoke(args)
                except Exception as exc:
                    out = json.dumps({"error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False)
                out_str = str(out)
                if "subagent_search_quota_exceeded" in out_str:
                    quota_hit = True
                messages.append(ToolMessage(tool_call_id=tc_id, name=name, content=out_str))
            if quota_hit:
                break

        # 修复空总结 Bug：若耗尽 max_turns 仍停在工具调用，或未产生有效正文，追加一次无工具强制总结回合
        if ended_with_tools or not final_text:
            messages, _ = repair_dangling_tool_calls(
                messages, emitter=emitter, agent=agent_label, parent_id=span_id
            )
            messages.append(
                HumanMessage(
                    content=(
                        "已达到本隔间检索上限。请立即停止调用任何工具，仅基于上面已拿到的真实证据与引用 ID，"
                        "严格输出最终 JSON 对象（不要 markdown 代码块）。"
                    )
                )
            )
            try:
                final_resp = await flash_llm.ainvoke(messages)
                _local_sink(extract_token_usage(final_resp))
                final_text = str(getattr(final_resp, "content", "") or "").strip()
                transcript_log.append({"turn": max_turns + 1, "forced_summary": True, "content": final_text[:1200]})
            except Exception as exc:
                final_text = ""
                transcript_log.append({"turn": max_turns + 1, "forced_summary_error": str(exc)[:160]})

        obj = _parse_json_dict(final_text) or {}
        candidates = [str(c).strip() for c in (obj.get("candidates") or []) if str(c).strip()]
        raw_aliases = obj.get("aliases") or {}
        if isinstance(raw_aliases, dict):
            for k, v in raw_aliases.items():
                vals = [str(x).strip() for x in (v if isinstance(v, list) else [v]) if str(x).strip()]
                if vals:
                    dst = aliases_seen.setdefault(str(k).strip(), [])
                    for item in vals:
                        if item not in dst:
                            dst.append(item)

        verdict = obj.get("verdict")
        if agent_type == "verifier":
            if verdict not in ("supported", "rejected", "insufficient", "premise_conflict"):
                verdict = "insufficient"
            if verdict == "supported":
                citations.mark_verified([str(x) for x in (obj.get("citation_ids") or cids_seen)])
        else:
            verdict = None

        raw_cids = [str(x).strip() for x in (obj.get("citation_ids") or []) if str(x).strip()]
        merged_cids = list(dict.fromkeys(raw_cids + cids_seen))
        summary = str(obj.get("summary") or final_text[:600]).strip()
        if not summary and merged_cids:
            summary = f"已收集 {len(merged_cids)} 条相关引用（{', '.join(merged_cids[:6])}），待汇总核验。"
        status = "ok" if (summary or candidates or merged_cids) else "no_evidence"
        return SubagentResult(
            task_id=task_id,
            agent_type=agent_type,
            instruction=instruction,
            context_mode=context_mode,
            draft_id=draft_id,
            status=status,
            summary=summary,
            candidates=candidates,
            aliases=aliases_seen,
            verdict=verdict,
            citation_ids=merged_cids,
            source_errors=source_errors_acc,
            tool_calls=local_tool_calls,
            tokens=local_tokens,
            elapsed_ms=int((time.perf_counter() - t0) * 1000),
        )

    try:
        result = await asyncio.wait_for(_loop(), timeout=timeout_s)
    except asyncio.TimeoutError:
        result = SubagentResult(
            task_id=task_id,
            agent_type=agent_type,
            instruction=instruction,
            context_mode=context_mode,
            draft_id=draft_id,
            status="timed_out",
            summary=f"子代理超时（>{timeout_s:.0f}s），已安全隔离并保留同批其他成果。",
            citation_ids=cids_seen,
            source_errors=source_errors_acc,
            tool_calls=local_tool_calls,
            tokens=local_tokens,
            elapsed_ms=int((time.perf_counter() - t0) * 1000),
            error="TIMED_OUT",
        )
    except asyncio.CancelledError:
        result = SubagentResult(
            task_id=task_id,
            agent_type=agent_type,
            instruction=instruction,
            context_mode=context_mode,
            draft_id=draft_id,
            status="error",
            summary="用户已停止任务。",
            citation_ids=cids_seen,
            source_errors=source_errors_acc,
            tool_calls=local_tool_calls,
            tokens=local_tokens,
            elapsed_ms=int((time.perf_counter() - t0) * 1000),
            error="STOPPED",
        )
    except Exception as exc:
        result = SubagentResult(
            task_id=task_id,
            agent_type=agent_type,
            instruction=instruction,
            context_mode=context_mode,
            draft_id=draft_id,
            status="error",
            summary=f"子代理异常：{type(exc).__name__}: {str(exc)[:200]}",
            citation_ids=cids_seen,
            source_errors=source_errors_acc,
            tool_calls=local_tool_calls,
            tokens=local_tokens,
            elapsed_ms=int((time.perf_counter() - t0) * 1000),
            error=f"{type(exc).__name__}: {exc}",
        )

    workspace.save_subagent_artifact(
        task_id,
        {
            "result": result.model_dump(),
            "transcript": transcript_log,
        },
    )
    emitter.emit(
        "subagent_end",
        span_id=span_id,
        parent_id="lead",
        agent=agent_label,
        title=f"完成 {agent_type} [{result.status}]" + (f" · {result.verdict}" if result.verdict else "") + (f" · 副本 {draft_id}" if draft_id else ""),
        status="ok" if result.status == "ok" else ("warn" if result.status in ("timed_out", "no_evidence", "budget_blocked") else "error"),
        elapsed_ms=result.elapsed_ms,
        data=result.model_dump(),
    )
    return result
