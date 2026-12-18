"""Suivi des tâches de fond (récupération Pronote, résumés, fiches…) pour les afficher
dans l'appli : ce qui tourne, où ça en est, ce qui attend, ce qui vient de finir."""

from __future__ import annotations

import itertools
import threading
import time
from collections import deque
from contextlib import contextmanager


class Task:
    def __init__(self, tracker: "Tracker", task_id: int, label: str, total: int | None):
        self._tracker = tracker
        self.id = task_id
        self.label = label
        self.total = total
        self.done = 0
        self.detail = ""
        self.waiting = False
        self.started = time.time()

    def step(self, detail: str = "", total: int | None = None) -> None:
        """Commence une nouvelle étape (« Résumé du cours X »)."""
        with self._tracker._lock:
            if total is not None:
                self.total = total
            if self.detail:
                self.done += 1
            self.detail = detail
            self.waiting = False

    def wait(self, detail: str) -> None:
        with self._tracker._lock:
            self.waiting, self.detail = True, detail

    def run(self, detail: str = "") -> None:
        with self._tracker._lock:
            self.waiting = False
            if detail:
                self.detail = detail

    def as_dict(self, now: float) -> dict:
        return {"id": self.id, "label": self.label, "detail": self.detail, "done": self.done,
                "total": self.total, "waiting": self.waiting, "seconds": int(now - self.started)}


class Tracker:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._ids = itertools.count(1)
        self._running: dict[int, Task] = {}
        self._recent: deque[dict] = deque(maxlen=10)

    @contextmanager
    def task(self, label: str, total: int | None = None):
        with self._lock:
            t = Task(self, next(self._ids), label, total)
            self._running[t.id] = t
        error = None
        try:
            yield t
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"[:200]
            raise
        finally:
            now = time.time()
            with self._lock:
                self._running.pop(t.id, None)
                self._recent.appendleft({"id": t.id, "label": t.label, "error": error,
                                         "seconds": int(now - t.started), "ended": now})

    def snapshot(self, recent_seconds: int = 600) -> dict:
        now = time.time()
        with self._lock:
            running = [t.as_dict(now) for t in sorted(self._running.values(), key=lambda t: t.id)]
            recent = [{**r, "ago": int(now - r["ended"])} for r in self._recent if now - r["ended"] < recent_seconds]
        return {"running": running, "recent": recent, "last_id": max([r["id"] for r in recent] + [0])}


TRACKER = Tracker()
