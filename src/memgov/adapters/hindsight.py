from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from typing import Any, Dict, List, Optional

from ..models import Action, MemoryRecord, parse_dt
from ..policies import Capabilities
from .base import Adapter


class LookupUnavailable(RuntimeError):
    """A backend lookup failed for a reason that must be retried."""


class HindsightAdapter(Adapter):
    """Hindsight REST adapter (API 1.x).

    Safety rails:
    - ``list_memories`` hides derived ``observation`` records: Hindsight rejects
      curation of observations (400), so only ``world`` / ``experience`` facts
      are exposed.
    - Writes require ``allow_write=True`` *and* either the constructor flag or
      ``MEMGOV_ALLOW_WRITE=1``; dry-run is the default everywhere else.
    """

    name = "hindsight"
    capabilities = Capabilities(
        invalidate=True, delete=False, archive=False, importance=False,
        usage_signals=False, recall=True,
    )

    def __init__(
        self,
        base_url: str,
        bank: str,
        timeout: int = 30,
        allow_write: bool = False,
        allow_delete: bool = False,
        page_size: int = 500,
        include_kinds: Optional[List[str]] = None,
        supersede_ledger: Optional[Dict[str, List[str]]] = None,
        duplicate_ledger: Optional[Dict[str, str]] = None,
    ):
        self.base_url = base_url.rstrip("/")
        self.bank = bank
        self.timeout = timeout
        self.allow_write = allow_write or os.environ.get("MEMGOV_ALLOW_WRITE") == "1"
        self.allow_delete = allow_delete
        self.page_size = max(1, min(page_size, 500))
        self.include_kinds = include_kinds or ["world", "experience"]
        # new_id -> old_ids accepted by `memgov ai-supersede`. Hindsight 1.2.0 cannot
        # store metadata via PATCH, so the ledger is injected here as explicit evidence
        # for SupersedePolicy (which still never guesses from similarity).
        self.extra_supersedes = supersede_ledger or {}
        self.extra_duplicates = duplicate_ledger or {}
        self.capabilities.delete = allow_delete

    def _request(self, method: str, path: str, body: Optional[Dict[str, Any]] = None) -> Any:
        url = self.base_url + path
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Content-Type", "application/json")
        req.add_header("Accept", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:500]
            raise RuntimeError(f"HTTP {exc.code} {method} {path}: {detail}") from exc

    def _bank_path(self, suffix: str) -> str:
        return f"/v1/default/banks/{urllib.parse.quote(self.bank)}{suffix}"

    def _complete_window(self, params: dict) -> dict:
        # A moving row can shift every later offset. Only advance across a
        # window that fit in one page, with room to detect a stale count.
        size = self.page_size
        for _ in range(3):
            query = urllib.parse.urlencode({**params, "limit": size, "offset": 0})
            result = self._request("GET", self._bank_path(f"/memories/list?{query}"))
            items, total = result["items"], result["total"]
            capacity = min(size, result.get("limit", size))
            if len(items) == total < capacity and len({item["id"] for item in items}) == total:
                return result
            size = max(size, total + 1, len(items) + 1)
        raise RuntimeError("Hindsight did not return a complete page for the scan window")

    def list_memories(
        self, limit: Optional[int] = None, since: Optional[datetime] = None,
        until: Optional[datetime] = None,
    ) -> List[MemoryRecord]:
        out: List[MemoryRecord] = []
        offset = 0
        complete_window = since is not None and until is not None and limit is None
        while True:
            page = self.page_size
            if limit is not None:
                page = min(page, limit - len(out))
                if page <= 0:
                    break
            params = {
                "state": "valid", "limit": page, "offset": offset, "time_field": "updated_at",
            }
            if since is not None:
                params["start_date"] = since.isoformat()
            if until is not None:
                params["end_date"] = until.isoformat()
            if complete_window:
                data = self._complete_window(params)
            else:
                query = urllib.parse.urlencode(params)
                data = self._request("GET", self._bank_path(f"/memories/list?{query}"))
            items = data.get("items") or []
            total = int(data.get("total") or 0)
            for item in items:
                kind = str(item.get("fact_type") or "")
                if kind and kind not in self.include_kinds:
                    continue
                record = self._to_record(item)
                extra = self.extra_supersedes.get(record.id)
                if extra:
                    meta = dict(record.metadata or {})
                    existing = meta.get("supersedes")
                    merged = list(existing) if isinstance(existing, (list, tuple)) else (
                        [existing] if isinstance(existing, str) and existing.strip() else []
                    )
                    for old_id in extra:
                        if old_id not in merged:
                            merged.append(old_id)
                    meta["supersedes"] = merged
                    record.metadata = meta
                dup_target = self.extra_duplicates.get(record.id)
                if dup_target:
                    meta = dict(record.metadata or {})
                    meta.setdefault("duplicate_of", dup_target)
                    record.metadata = meta
                out.append(record)
                if limit is not None and len(out) >= limit:
                    return out
            offset += len(items)
            if len(items) < page or (total and offset >= total):
                break
        # Offset paging over a live bank can return the same record twice when a
        # write shifts the updated_at cursor mid-scan; drop repeats so policies can
        # never pair a record with itself.
        seen: set = set()
        deduped: List[MemoryRecord] = []
        for rec in out:
            if rec.id in seen:
                continue
            seen.add(rec.id)
            deduped.append(rec)
        return deduped

    @staticmethod
    def _as_list(value: Any) -> List[str]:
        if value is None or value == "":
            return []
        if isinstance(value, (list, tuple, set)):
            return [str(x).strip() for x in value if str(x).strip()]
        return [x.strip() for x in str(value).split(",") if x.strip()]

    @staticmethod
    def _to_record(item: Dict[str, Any]) -> MemoryRecord:
        meta = item.get("metadata") or {}
        return MemoryRecord(
            id=str(item.get("id") or ""),
            text=str(item.get("text") or ""),
            kind=str(item.get("fact_type") or "fact"),
            tags=list(item.get("tags") or []),
            created_at=parse_dt(item.get("date") or item.get("mentioned_at")),
            updated_at=parse_dt(item.get("updated_at")),
            state=str(item.get("state") or "valid"),
            importance=float(meta.get("importance") or 0.5),
            use_count=int(meta.get("use_count") or 0),
            last_used_at=parse_dt(meta.get("last_used_at")),
            supersedes=HindsightAdapter._as_list(meta.get("supersedes")),
            metadata=dict(meta),
        )

    def _require_write(self) -> None:
        if not self.allow_write:
            raise PermissionError(
                "refusing to mutate Hindsight without allow_write=True "
                "and MEMGOV_ALLOW_WRITE=1"
            )

    def get_memory(self, memory_id: str) -> Optional[MemoryRecord]:
        try:
            data = self._request("GET", self._bank_path(f"/memories/{memory_id}"))
        except (OSError, RuntimeError, ValueError) as exc:
            cause = exc.__cause__ or exc
            if isinstance(cause, urllib.error.HTTPError) and cause.code == 404:
                return None
            raise LookupUnavailable(f"could not read memory {memory_id}: {exc}") from exc
        item = data.get("memory", data) if isinstance(data, dict) else None
        if not isinstance(item, dict) or item.get("id") != memory_id:
            raise LookupUnavailable(f"invalid response for memory {memory_id}")
        return self._to_record(item)

    def apply(self, action: Action) -> bool:
        self._require_write()
        if action.action in ("invalidate", "archive"):
            body = {"state": "invalidated", "reason": action.reason}
            self._request(
                "PATCH", self._bank_path(f"/memories/{action.memory_id}"), body
            )
            return True
        if action.action == "delete":
            if not self.allow_delete:
                raise PermissionError("delete is disabled for this adapter")
            self._request("DELETE", self._bank_path(f"/memories/{action.memory_id}"))
            return True
        raise ValueError(f"unknown action: {action.action}")

    def restore(self, memory_id: str) -> bool:
        self._require_write()
        self._request(
            "PATCH",
            self._bank_path(f"/memories/{memory_id}"),
            {"state": "valid", "reason": "memgov rollback"},
        )
        return True

    def recall(self, query: str, limit: int = 5) -> List[Dict]:
        data = self._request(
            "POST", self._bank_path("/memories/recall"), {"query": query, "max_tokens": 800}
        )
        return list(data.get("results") or [])[:limit]
