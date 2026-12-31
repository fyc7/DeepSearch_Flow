"""SiliconFlow first, then DeepSeek after a confirmed balance error."""
from __future__ import annotations

import hashlib
import logging
from pathlib import Path

from openai import APIStatusError

SF_MODEL = "deepseek-ai/DeepSeek-V4.1-Flash"
SF_BASE = "https://api.siliconflow.cn/v1"
STATE_DIR = Path(__file__).resolve().parents[1] / ".llm-quota"


def exhausted_marker(key: str) -> Path:
    fingerprint = hashlib.sha256(key.encode()).hexdigest()[:24]
    return STATE_DIR / f"siliconflow-{fingerprint}"


def balance_error(error: APIStatusError) -> bool:
    """Do not change providers on rate limits, auth errors or outages."""
    if error.status_code not in (400, 402, 403, 429):
        return False
    body = error.body
    if isinstance(body, dict) and isinstance(body.get("error"), dict):
        body = body["error"]
    if isinstance(body, str):
        body = {"message": body}
    if not isinstance(body, dict):
        return False
    code = str(body.get("code", "")).lower()
    message = str(body.get("message", "")).lower()
    return code in {"30001", "insufficient_balance", "insufficient_quota"} or any(
        text in message for text in (
            "balance is insufficient", "insufficient balance", "insufficient account balance",
            "insufficient credits", "余额不足", "额度已用尽",
        )
    )


class BalanceFallback:
    """The bound and unbound clients share the same per-key depletion marker."""

    def __init__(self, primary, backup, marker: Path, emitter=None):
        self.primary = primary
        self.backup = backup
        self.marker = marker
        self.emitter = emitter

    def bind_tools(self, tools, **kwargs):
        return BalanceFallback(
            self.primary.bind_tools(tools, **kwargs),
            self.backup.bind_tools(tools, **kwargs),
            self.marker, self.emitter,
        )

    async def ainvoke(self, *args, **kwargs):
        if not self.marker.exists():
            try:
                return await self.primary.ainvoke(*args, **kwargs)
            except APIStatusError as exc:
                if not balance_error(exc):
                    raise
                try:
                    self.marker.parent.mkdir(exist_ok=True)
                    self.marker.touch(exist_ok=False)
                except FileExistsError:
                    pass  # Another in-flight call already switched this key.
                except OSError:
                    logging.warning("Could not persist SiliconFlow quota status")
                else:
                    if self.emitter is not None:
                        self.emitter.emit(
                            "llm_fallback", agent="system", title="硅基流动余额不足，改用 DeepSeek 官方 API",
                            data={"provider": "deepseek", "status_code": exc.status_code},
                        )
        return await self.backup.ainvoke(*args, **kwargs)
