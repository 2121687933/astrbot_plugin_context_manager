"""Small JSON store for per-session context summaries and stats."""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any


class ContextStore:
    def __init__(self, path: str | os.PathLike[str], max_sessions: int = 300):
        self.path = Path(path)
        self.max_sessions = max(1, int(max_sessions))
        self._lock = threading.RLock()
        self._data: dict[str, Any] = {"version": 1, "sessions": {}}
        self._load()

    def _load(self) -> None:
        try:
            if not self.path.exists():
                return
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("sessions"), dict):
                self._data = {"version": 1, "sessions": data["sessions"]}
        except Exception:
            self._data = {"version": 1, "sessions": {}}

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        sessions = self._data.get("sessions", {})
        if isinstance(sessions, dict) and len(sessions) > self.max_sessions:
            ordered = sorted(
                sessions.items(),
                key=lambda kv: str((kv[1] or {}).get("updated_at", "")),
                reverse=True,
            )
            self._data["sessions"] = dict(ordered[: self.max_sessions])
        tmp = self.path.with_name(self.path.name + ".tmp")
        text = json.dumps(self._data, ensure_ascii=False, indent=2)
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, self.path)

    def get_session(self, session_id: str) -> dict[str, Any]:
        key = str(session_id or "default")
        with self._lock:
            rec = self._data.get("sessions", {}).get(key)
            if not isinstance(rec, dict):
                return {"summary": "", "sigs": [], "stats": {}, "updated_at": ""}
            return {
                "summary": str(rec.get("summary") or ""),
                "sigs": list(rec.get("sigs") or []),
                "stats": dict(rec.get("stats") or {}),
                "updated_at": str(rec.get("updated_at") or ""),
            }

    def set_session(
        self,
        session_id: str,
        *,
        summary: str | None = None,
        sigs: list[str] | None = None,
        stats: dict[str, Any] | None = None,
        updated_at: float | None = None,
    ) -> None:
        key = str(session_id or "default")
        with self._lock:
            sessions = self._data.setdefault("sessions", {})
            rec = sessions.get(key)
            if not isinstance(rec, dict):
                rec = {"summary": "", "sigs": [], "stats": {}}
            if summary is not None:
                rec["summary"] = summary
            if sigs is not None:
                rec["sigs"] = list(sigs)[-300:]
            if stats is not None:
                rec["stats"] = dict(stats)
            rec["updated_at"] = time.strftime(
                "%Y-%m-%d %H:%M:%S", time.localtime(updated_at if updated_at is not None else time.time())
            )
            sessions[key] = rec
            self._save()

    def reset_session(self, session_id: str) -> bool:
        key = str(session_id or "default")
        with self._lock:
            sessions = self._data.get("sessions", {})
            existed = key in sessions
            sessions.pop(key, None)
            self._save()
            return bool(existed)

    def all_sessions(self) -> dict[str, Any]:
        with self._lock:
            return json.loads(json.dumps(self._data.get("sessions", {}), ensure_ascii=False))
