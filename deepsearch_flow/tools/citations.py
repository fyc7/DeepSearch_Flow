# -*- coding: utf-8 -*-
"""可核验引用注册表：给每条实证摘录分配稳定 ID（C1, C2...），防张冠李戴与编造链接。"""
from __future__ import annotations

import re
import threading
from typing import Optional
from urllib.parse import urlsplit, urlunsplit

from ..schemas import CitationRecord

_QUOTE_NOISE_RE = re.compile(r"[\s“”‘’\"'`「」『』()（）\[\]【】、，。；：！？.,;:!?—–\-]+")


def _norm_url(url: str) -> str:
    raw = (url or "").strip()
    if not raw:
        return ""
    try:
        sp = urlsplit(raw)
        path = sp.path.rstrip("/")
        return urlunsplit((sp.scheme.lower(), sp.netloc.lower(), path, sp.query, ""))
    except Exception:
        return raw.rstrip("/").lower()


def _norm_quote(quote: str) -> str:
    return _QUOTE_NOISE_RE.sub("", (quote or "").casefold())


class CitationRegistry:
    def __init__(self, initial: Optional[list[dict]] = None):
        self._lock = threading.Lock()
        self._records: list[CitationRecord] = []
        self._by_key: dict[tuple[str, str], str] = {}
        self._by_url: dict[str, list[tuple[str, CitationRecord]]] = {}
        if initial:
            for item in initial:
                rec = CitationRecord.model_validate(item)
                self._records.append(rec)
                nu, nq = _norm_url(rec.url), _norm_quote(rec.quote)
                self._by_key[(nu, nq[:160])] = rec.id
                self._by_url.setdefault(nu, []).append((nq, rec))

    def add(
        self,
        *,
        url: str,
        title: str = "",
        quote: str = "",
        claim_hint: str = "",
        source_agent: str = "",
        verified: bool = False,
    ) -> CitationRecord:
        clean_url = (url or "").strip()
        clean_quote = (quote or "").strip()
        nu, nq = _norm_url(clean_url), _norm_quote(clean_quote)
        key = (nu, nq[:160])
        with self._lock:
            existing_id = self._by_key.get(key)
            if existing_id:
                for rec in self._records:
                    if rec.id == existing_id:
                        if verified and not rec.verified:
                            rec.verified = True
                        return rec
            # 同页近似重复引文去重（防轻微空白/截断差重复发放新 C# ID）
            if nu and len(nq) >= 30:
                for prev_nq, rec in self._by_url.get(nu, []):
                    if not prev_nq:
                        continue
                    shorter, longer = (nq, prev_nq) if len(nq) <= len(prev_nq) else (prev_nq, nq)
                    if len(shorter) >= 30 and shorter in longer:
                        if verified and not rec.verified:
                            rec.verified = True
                        return rec
            cid = f"C{len(self._records) + 1}"
            rec = CitationRecord(
                id=cid,
                url=clean_url,
                title=(title or "").strip(),
                quote=clean_quote[:400],
                claim_hint=(claim_hint or "").strip()[:200],
                source_agent=source_agent,
                verified=verified,
            )
            self._records.append(rec)
            self._by_key[key] = cid
            self._by_url.setdefault(nu, []).append((nq, rec))
            return rec

    def mark_verified(self, citation_ids: list[str]) -> None:
        wanted = {c.strip().upper() for c in citation_ids if c}
        with self._lock:
            for rec in self._records:
                if rec.id.upper() in wanted:
                    rec.verified = True

    def get_by_ids(self, citation_ids: list[str]) -> list[CitationRecord]:
        wanted = {c.strip().upper() for c in citation_ids if c}
        with self._lock:
            return [r for r in self._records if r.id.upper() in wanted]

    def all_records(self) -> list[CitationRecord]:
        with self._lock:
            return list(self._records)

    def dump(self) -> list[dict]:
        return [r.model_dump() for r in self.all_records()]

    def has_valid_citations(self, citation_ids: list[str]) -> bool:
        if not citation_ids:
            return False
        matched = self.get_by_ids(citation_ids)
        return any(bool(r.url.startswith(("http://", "https://")) and r.quote) for r in matched)
