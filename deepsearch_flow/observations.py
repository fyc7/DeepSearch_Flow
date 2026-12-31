"""被动运行观测采集器：按题落盘检索、抓取、决策与配额切换事件，零额外模型调用开销。"""
from __future__ import annotations

import asyncio
import gzip
import hashlib
import json
import os
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from uuid import uuid4


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf8")


def digest(data):
    return hashlib.sha256(data).hexdigest()


def atomic(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{uuid4().hex}.tmp")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def save(path, value):
    atomic(path, encode(value))


def read(path):
    return json.loads(path.read_bytes())


def unpack(path):
    return json.loads(gzip.decompress(path.read_bytes()))


_current = ContextVar("experiment", default=None)
compress_input = ContextVar("compress_input", default=None)


class Limits:
    """Optional shared concurrency limits across batch runs."""
    def __init__(self):
        self.model = asyncio.Semaphore(12)
        self.sources = {}


@contextmanager
def shared_limits():
    token = _limits.set(Limits())
    try:
        yield
    finally:
        _limits.reset(token)


_limits = ContextVar("series_limits", default=None)


async def search_request(name, request, query):
    limits = _limits.get()
    if not limits:
        return await request(query)
    lock = limits.sources.setdefault(name, asyncio.Lock())
    async with lock:
        for attempt in range(3):
            try:
                record("metered_search", name=name)
                return await request(query)
            except Exception as exc:
                if getattr(getattr(exc, "response", None), "status_code", None) != 429 or attempt == 2:
                    raise
                await asyncio.sleep(2 ** (attempt + 1))


class Capture:
    def __init__(self, directory: Path, question: str, queue=None):
        self.directory = directory
        self.question = question
        self.queue = queue
        self.count = 0
        self.failure = None

    @contextmanager
    def active(self):
        token = _current.set(self)
        try:
            yield
        finally:
            _current.reset(token)

    def record(self, kind, data):
        self.count += 1
        path = self.directory / "events" / f"{self.count:06}_{kind}.gz"
        atomic(path, gzip.compress(encode(data), compresslevel=1))
        if kind == "page" and self.queue is not None and self.queue.empty():
            try:
                self.queue.put_nowait((self.question, path))
            except asyncio.QueueFull:
                pass  # 评分器收尾时扫描磁盘，绝不让队列阻塞解题。


def quota_change(name, state):
    job = _current.get()
    if job is not None:
        # Only availability changes belong in the log, not every skipped request.
        group, question = job.directory.parts[-3:-1]
        record("quota", source=name, state=state)
        print("SEARCH QUOTA", state, name, group, question, flush=True)


def enabled():
    return _current.get() is not None


def record(kind, **data):
    job = _current.get()
    if job is not None:
        try:
            job.record(kind, data)
        except Exception as exc:
            # 检索分支可能吞掉异常，题末必须显式拦截残缺的轨迹。
            job.failure = type(exc).__name__
            raise


def source(text):
    job = _current.get()
    if job is None:
        return ""
    try:
        raw = text.encode("utf8")
        key = digest(raw)
        path = job.directory / "sources" / (key + ".gz")
        if not path.exists():
            atomic(path, gzip.compress(raw, compresslevel=1))
        return key
    except Exception as exc:
        job.failure = type(exc).__name__
        raise


def page_input(ref, selected):
    return None if digest(selected.encode("utf8")) == ref else selected


def search(batch, objective, parent, ranked=(), chosen=(), candidates=()):
    if not enabled():
        return
    record("search", query=batch.query, objective=objective, parent=parent,
           merged=[r.model_dump() for r in batch.results], cached=batch.from_cache,
           errors=list(batch.source_errors), empty=batch.empty_reason, counts=batch.source_counts,
           candidates=[r.url for r in candidates], ranked=[r.model_dump() for r in ranked],
           selected=[r.url for r in chosen])


def decision(round_no, messages, context, actions, budget, response):
    if enabled():
        record("decision", round=round_no, context=context, budget=budget.snapshot(),
               history=[dict(role=m.type, content=m.content, calls=getattr(m, "tool_calls", []))
                        for m in messages[:-1]],
               actions=actions, text=response.content)


def before_review(round_no, ledger, rejected, results, citations, start, budget):
    if enabled():
        record("before_review", round=round_no, ledger=ledger, rejected=rejected,
               results=[m.content for m in results], budget=budget.snapshot(),
               quotes=[dict(id=c.id, quote=c.quote, title=c.title, quality=c.quality)
                       for c in citations.all_records()[start:]])


def audit(round_no, candidate, rationale, ids, checklist, citations, passed, forced, issues, gate):
    if enabled():
        refs = {str(c).upper() for c in ids}
        refs.update(str(x.get("citation_id", "")).upper() for x in checklist if isinstance(x, dict))
        record("audit", round=round_no, candidate=candidate, rationale=rationale, ids=ids,
               checklist=checklist, quotes=[c.model_dump() for c in citations.all_records() if c.id.upper() in refs],
               passed=passed, forced=forced, issues=issues, gate=gate)


class Meter:
    """在供应商路由里面计数，捕获切换前失败和切换后成功两次尝试。"""
    def __init__(self, client, provider, model):
        self.client, self.provider, self.model = client, provider, model

    def bind_tools(self, *args, **kwargs):
        return Meter(self.client.bind_tools(*args, **kwargs), self.provider, self.model)

    async def ainvoke(self, *args, **kwargs):
        from .config import extract_token_usage
        try:
            limits = _limits.get()
            if limits:
                async with limits.model:
                    response = await self.client.ainvoke(*args, **kwargs)
            else:
                response = await self.client.ainvoke(*args, **kwargs)
        except BaseException as exc:
            record("usage", provider=self.provider, model=self.model, error=type(exc).__name__)
            raise
        record("usage", provider=self.provider, model=self.model, **extract_token_usage(response))
        return response
