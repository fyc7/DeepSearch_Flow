"""Quota-aware scheduling for metered web searches. No background probes."""
from __future__ import annotations

from .. import observations as obs

import hashlib
import logging
from datetime import datetime, timezone
from pathlib import Path

import httpx

from ..config import PROJECT_ROOT
from ..schemas import SearchResult


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _exhausted(name: str, response: httpx.Response) -> bool:
    status = response.status_code
    if name == "exa":
        return status == 402 and "X402_PAYMENT_REQUIRED" not in response.text
    if name == "tavily":
        return status == 432
    if name == "serper" and status in (400, 402, 403):
        body = response.text.lower()
        return any(msg in body for msg in ("not enough credits", "insufficient credits", "out of credits"))
    if name == "brightdata" and status in (401, 402, 403):
        body = response.text.lower()
        return status == 402 or any(
            msg in body for msg in ("not enough", "insufficient", "out of credit", "balance", "quota", "suspended")
        )
    if name == "linkup" and status in (402, 403, 429):
        body = response.text.lower()
        return status == 402 or any(
            msg in body for msg in ("insufficient", "balance", "credit", "quota", "payment")
        )
    return False


class MeteredSearcher:
    """Keep depleted keys behind healthy sources. A successful retry restores priority."""

    name: str
    api_key: str
    state_dir = PROJECT_ROOT / ".search-quota"
    _probing: set[Path] = set()

    @property
    def _marker(self) -> Path:
        key_id = hashlib.sha256(self.api_key.encode()).hexdigest()[:24]
        return self.state_dir / f"{self.name}-{key_id}"

    def mark_exhausted(self) -> None:
        try:
            self.state_dir.mkdir(exist_ok=True)
            self._marker.touch()
        except OSError:
            logging.warning("Could not save %s quota status", self.name)

    def _last_failure(self) -> datetime | None:
        try:
            return datetime.fromtimestamp(self._marker.stat().st_mtime, timezone.utc)
        except OSError:
            return None

    def _new_period(self, failed: datetime) -> bool:
        now = _now()
        return self.name in ("exa", "tavily") and (now.year, now.month) > (failed.year, failed.month)

    def deprioritized(self) -> bool:
        failed = self._last_failure()
        return failed is not None and not self._new_period(failed)

    async def _search(self, query: str) -> tuple[list[SearchResult], str | None]:
        raise NotImplementedError

    async def search_with_error(self, query: str) -> tuple[list[SearchResult], str | None]:
        failed = self._last_failure()
        marker = self._marker
        if failed is not None:
            cooling = not self._new_period(failed) and (_now() - failed).total_seconds() < 3600
            if cooling or marker in self._probing:
                return [], f"{self.name}_quota_paused: 额度冷却或复查中，本次未发送请求"
            self._probing.add(marker)
        try:
            result = await obs.search_request(self.name, self._search, query)
            if failed is not None and not result[1] and self._last_failure() == failed:
                try:
                    marker.unlink(missing_ok=True)
                    obs.quota_change(self.name, "restored")
                except OSError:
                    logging.warning("Could not clear %s quota status", self.name)
            return result
        except httpx.HTTPStatusError as exc:
            if _exhausted(self.name, exc.response):
                # Several requests can be in flight when the last credit is spent.
                if self._last_failure() == failed:
                    self.mark_exhausted()
                    if failed is None:
                        obs.quota_change(self.name, "depleted")
                return [], f"{self.name}_quota_exhausted: 已降级，继续使用其他来源"
            return [], f"HTTPStatusError: {exc}"
        except Exception as exc:
            return [], f"{type(exc).__name__}: {exc}"
        finally:
            if failed is not None:
                self._probing.discard(marker)
