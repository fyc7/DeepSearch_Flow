# -*- coding: utf-8 -*-
"""结构化 Trace 事件流：同时写入 trace.jsonl 并通过异步队列推给 FastAPI SSE。"""
from __future__ import annotations

import asyncio
import json
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


class TraceEmitter:
    """线程安全的结构化事件发射器，供节点、中间件、子代理与 UI SSE 共用。"""

    def __init__(self, trace_path: Path, run_id: str):
        self.trace_path = Path(trace_path)
        self.trace_path.parent.mkdir(parents=True, exist_ok=True)
        self.run_id = run_id
        self._lock = threading.Lock()
        self._seq = 0
        self._start_perf = time.perf_counter()
        self._subscribers: list[tuple[asyncio.AbstractEventLoop, asyncio.Queue]] = []

    def subscribe(self) -> tuple[asyncio.AbstractEventLoop, asyncio.Queue]:
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue = asyncio.Queue(maxsize=500)
        with self._lock:
            self._subscribers.append((loop, queue))
        return loop, queue

    def unsubscribe(self, sub: tuple[asyncio.AbstractEventLoop, asyncio.Queue]) -> None:
        with self._lock:
            if sub in self._subscribers:
                self._subscribers.remove(sub)

    def emit(
        self,
        event_type: str,
        *,
        span_id: str = "",
        parent_id: str = "",
        agent: str = "lead",
        title: str = "",
        status: str = "info",
        elapsed_ms: Optional[int] = None,
        data: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        with self._lock:
            self._seq += 1
            seq = self._seq
            event = {
                "seq": seq,
                "run_id": self.run_id,
                "ts": utc_now_iso(),
                "offset_ms": int((time.perf_counter() - self._start_perf) * 1000),
                "type": event_type,
                "span_id": span_id or f"ev_{seq}",
                "parent_id": parent_id,
                "agent": agent,
                "title": title,
                "status": status,
                "elapsed_ms": elapsed_ms,
                "data": data or {},
            }
            with self.trace_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(event, ensure_ascii=False) + "\n")
            subs = list(self._subscribers)

        for loop, queue in subs:
            try:
                loop.call_soon_threadsafe(_put_nonblocking, queue, event)
            except RuntimeError:
                pass
        return event


def _put_nonblocking(queue: asyncio.Queue, item: dict[str, Any]) -> None:
    if queue.full():
        try:
            queue.get_nowait()
        except asyncio.QueueEmpty:
            pass
    try:
        queue.put_nowait(item)
    except asyncio.QueueFull:
        pass


def load_trace_events(trace_path: Path) -> list[dict[str, Any]]:
    if not trace_path.exists():
        return []
    events: list[dict[str, Any]] = []
    for line in trace_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return events
