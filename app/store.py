"""Cache des dernières données récupérées, gardé en mémoire et sur disque."""

from __future__ import annotations

import datetime as dt
import json
import logging
import threading
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)


class Store:
    def __init__(self, data_dir: Path):
        self.path = Path(data_dir) / "snapshot.json"
        self._lock = threading.Lock()
        self._data: dict[str, Any] = {"children": {}, "errors": {}, "summaries": {}, "updated_at": None}
        if self.path.exists():
            try:
                self._data = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                log.warning("Cache illisible, ignoré : %s", exc)
        self._data.setdefault("summaries", {})
        self._data.setdefault("daily", {})

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return json.loads(json.dumps(self._data))

    def update_child(self, child_id: str, data: dict[str, Any]) -> None:
        with self._lock:
            data = {**data, "fetched_at": _now()}
            self._data["children"][child_id] = data
            self._data["errors"].pop(child_id, None)
            self._data["updated_at"] = _now()
            self._save()

    def set_error(self, child_id: str, message: str) -> None:
        with self._lock:
            self._data["errors"][child_id] = {"message": message, "at": _now()}
            self._save()

    def set_summary(self, child_id: str, summary: dict[str, Any]) -> None:
        """Résumé des discussions d'un enfant ; garde le texte précédent si le nouveau manque."""
        with self._lock:
            previous = self._data["summaries"].get(child_id, {})
            if "text" not in summary and previous.get("text"):
                summary = {**summary, "text": previous["text"], "at": previous.get("at"),
                           "via": previous.get("via"), "model": previous.get("model")}
            self._data["summaries"][child_id] = summary
            self._save()

    def set_daily(self, child_id: str, value: dict[str, Any]) -> None:
        """Résumé des messages d'un jour (clé « date ») ; garde le texte précédent du même jour.
        On garde les résumés des 4 derniers jours."""
        with self._lock:
            days = self._data["daily"].get(child_id)
            if not isinstance(days, dict) or "status" in days:  # ancien format : un seul jour
                days = {}
            previous = days.get(value["date"], {})
            if "text" not in value and previous.get("text"):
                value = {**value, "text": previous["text"], "at": previous.get("at")}
            days[value["date"]] = value
            self._data["daily"][child_id] = dict(sorted(days.items())[-4:])
            self._save()

    def daily(self, snap: dict[str, Any], child_id: str, day: str) -> dict[str, Any]:
        days = (snap.get("daily") or {}).get(child_id)
        if not isinstance(days, dict) or "status" in days:
            return {}
        return days.get(day) or {}

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.path)


def _now() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")
