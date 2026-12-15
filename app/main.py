"""Application web : tableau de bord + tâches planifiées."""

from __future__ import annotations

import datetime as dt
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from zoneinfo import ZoneInfo

import threading

from apscheduler.schedulers.background import BackgroundScheduler
from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import claude, fetcher
from .config import Settings, load_settings
from .render import fr_datetime, mini_markdown
from .store import Store
from .summary import JOURS, build_summary, send_summary

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("pronote")

TEMPLATES = Jinja2Templates(directory=Path(__file__).parent / "templates")
TEMPLATES.env.filters["md"] = mini_markdown
TEMPLATES.env.filters["frdt"] = fr_datetime


class Service:
    def __init__(self, settings: Settings, client_factory=fetcher.make_client):
        self.settings = settings
        self.tz = ZoneInfo(settings.timezone)
        self.store = Store(settings.data_dir)
        self.client_factory = client_factory
        self.claude = claude.ClaudeSettings(settings.data_dir)
        if os.environ.get("HOME", "").startswith(str(settings.data_dir)):
            os.makedirs(os.environ["HOME"], exist_ok=True)  # Claude Code y garde sa connexion
        self.summaries = claude.SummaryCache(settings.data_dir)
        self.ask = claude.ask  # remplaçable dans les tests
        self._summary_lock = threading.Lock()

    def today(self) -> dt.date:
        return dt.datetime.now(self.tz).date()

    def refresh(self) -> None:
        for child in self.settings.children:
            try:
                data = fetcher.fetch_child(
                    child, self.settings, today=self.today(), client_factory=self.client_factory
                )
                self.store.update_child(child.id, data)
                log.info("Données mises à jour pour %s", child.id)
            except Exception as exc:
                log.exception("Échec de récupération pour %s", child.id)
                self.store.set_error(child.id, f"{type(exc).__name__}: {exc}")
        if self.settings.auto_summary:
            self.summarize_discussions()

    def refresh_in_background(self) -> None:
        threading.Thread(target=self.refresh, name="refresh", daemon=True).start()

    def summarize_in_background(self) -> None:
        threading.Thread(target=self.summarize_discussions, name="resume", daemon=True).start()

    def summarize_discussions(self) -> None:
        """Résumé Claude des discussions de chaque enfant (seulement si elles ont changé)."""
        if not self._summary_lock.acquire(blocking=False):
            return  # un résumé est déjà en cours
        try:
            cfg = self.claude.config()
            snap = self.store.snapshot()
            for child in self.settings.children:
                data = snap["children"].get(child.id)
                if not data or data.get("discussions") is None:
                    continue
                discussions = data["discussions"]
                if not discussions:
                    self.store.set_summary(child.id, {"status": "empty", "text": "", "count": 0})
                    continue
                prompt = claude.child_prompt(child.display_name, discussions,
                                             _fr_date(self.today()), self.settings.discussions_days)
                key = claude.SummaryCache.key(prompt, cfg)
                info = {"count": len(discussions), "unread": sum(d["unread"] for d in discussions)}
                cached = self.summaries.get(key)
                if cached:
                    self.store.set_summary(child.id, {**cached, **info, "status": "ok"})
                    continue
                self.store.set_summary(child.id, {**info, "status": "pending"})
                try:
                    text = self.ask(prompt, cfg, claude.SYSTEM)
                except Exception as exc:
                    log.warning("Résumé impossible pour %s : %s", child.id, exc)
                    self.store.set_summary(child.id, {**info, "status": "error", "error": str(exc)})
                    continue
                value = {"text": text, "at": _now_iso(self.tz), "model": cfg["model"],
                         "via": "api" if cfg["api_key"] else "abonnement"}
                self.summaries.put(key, value)
                self.store.set_summary(child.id, {**value, **info, "status": "ok"})
                log.info("Discussions résumées pour %s", child.id)
        finally:
            self._summary_lock.release()

    def summarize_one(self, child_id: str, discussion_id: str) -> dict:
        child = next((c for c in self.settings.children if c.id == child_id), None)
        data = self.store.snapshot()["children"].get(child_id) or {}
        discussion = next((d for d in data.get("discussions") or [] if d["id"] == discussion_id), None)
        if child is None or discussion is None:
            raise KeyError(discussion_id)
        cfg = self.claude.config()
        prompt = claude.discussion_prompt(child.display_name, discussion, _fr_date(self.today()))
        key = claude.SummaryCache.key(prompt, cfg)
        cached = self.summaries.get(key)
        if cached:
            return cached
        value = {"text": self.ask(prompt, cfg, claude.SYSTEM), "at": _now_iso(self.tz)}
        self.summaries.put(key, value)
        return value

    def daily_summary(self) -> list[str]:
        self.refresh()
        text = build_summary(self.store.snapshot(), self.today())
        return send_summary(text, self.settings.notifications)


def create_app(settings: Settings | None = None, client_factory=None, start_scheduler=True) -> FastAPI:
    settings = settings or load_settings()
    service = Service(settings, client_factory or fetcher.make_client)
    scheduler = BackgroundScheduler(timezone=service.tz)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if start_scheduler:
            hour, minute = (int(x) for x in settings.summary_time.split(":"))
            scheduler.add_job(
                service.refresh, "interval", minutes=settings.refresh_minutes,
                next_run_time=dt.datetime.now(service.tz), id="refresh",
            )
            scheduler.add_job(
                service.daily_summary, "cron", hour=hour, minute=minute, id="summary"
            )
            scheduler.start()
        yield
        if scheduler.running:
            scheduler.shutdown(wait=False)

    app = FastAPI(title="Pronote manager", lifespan=lifespan)
    app.state.service = service
    app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static")

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request):
        snap = service.store.snapshot()
        today = service.today()
        return TEMPLATES.TemplateResponse(
            request,
            "index.html",
            {
                "children": [snap["children"].get(c.id) or {"id": c.id, "display_name": c.display_name, "missing": True}
                             for c in settings.children],
                "errors": snap.get("errors", {}),
                "updated_at": snap.get("updated_at"),
                "today": today.isoformat(),
                "days": _week_days(today),
            },
        )

    @app.post("/refresh")
    def refresh(back: str = "/"):
        service.refresh_in_background() if back == "/discussions" else service.refresh()
        return RedirectResponse(back if back in ("/", "/discussions") else "/", status_code=303)

    @app.get("/discussions", response_class=HTMLResponse)
    def discussions_page(request: Request):
        snap = service.store.snapshot()
        children = []
        for c in settings.children:
            data = snap["children"].get(c.id) or {}
            children.append({
                "id": c.id, "display_name": c.display_name,
                "discussions": data.get("discussions"),
                "fetched_at": data.get("fetched_at"),
                "summary": snap.get("summaries", {}).get(c.id),
                "error": snap.get("errors", {}).get(c.id),
            })
        return TEMPLATES.TemplateResponse(request, "discussions.html", {
            "children": children, "days": settings.discussions_days,
            "claude": service.claude.public(),
        })

    @app.post("/discussions/summarize")
    def discussions_summarize():
        service.summarize_in_background()
        return RedirectResponse("/discussions", status_code=303)

    @app.get("/api/discussions/status")
    def discussions_status():
        snap = service.store.snapshot()
        return {"summaries": {k: v.get("status") for k, v in snap.get("summaries", {}).items()},
                "updated_at": snap.get("updated_at")}

    @app.post("/api/discussions/{child_id}/{discussion_id}/summary")
    def discussion_summary(child_id: str, discussion_id: str):
        try:
            return service.summarize_one(child_id, discussion_id)
        except KeyError:
            raise HTTPException(404, "Discussion introuvable : actualise la page") from None
        except Exception as exc:
            raise HTTPException(502, str(exc)) from None

    @app.get("/settings", response_class=HTMLResponse)
    def settings_page(request: Request):
        return TEMPLATES.TemplateResponse(request, "settings.html", {"claude": service.claude.public()})

    @app.get("/api/settings")
    def get_settings():
        return service.claude.public()

    @app.post("/api/settings")
    def save_settings(body: dict = Body(...)):
        try:
            return service.claude.update(body.get("claude_token"), body.get("api_key"), body.get("model"))
        except claude.ClaudeError as exc:
            raise HTTPException(400, str(exc)) from None

    @app.post("/api/settings/test")
    def test_settings():
        try:
            via = claude.test(service.claude.config())
        except Exception as exc:
            raise HTTPException(502, str(exc)) from None
        return {"ok": True, "via": via}

    @app.get("/api/data")
    def data():
        return service.store.snapshot()

    @app.get("/summary", response_class=PlainTextResponse)
    def summary_preview():
        return build_summary(service.store.snapshot(), service.today())

    @app.post("/summary/send")
    def summary_send():
        return {"sent": service.daily_summary()}

    @app.get("/health")
    def health():
        return {"ok": True}

    return app


def _week_days(today: dt.date) -> list[dict]:
    days = []
    for i in range(7):
        d = today + dt.timedelta(days=i)
        if d.weekday() < 5 or i == 0:
            days.append({"iso": d.isoformat(), "label": f"{JOURS[d.weekday()].capitalize()} {d.day:02d}/{d.month:02d}"})
    return days


MOIS = ["janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août",
        "septembre", "octobre", "novembre", "décembre"]


def _fr_date(day: dt.date) -> str:
    return f"{JOURS[day.weekday()]} {day.day} {MOIS[day.month - 1]} {day.year}"


def _now_iso(tz) -> str:
    return dt.datetime.now(tz).isoformat(timespec="seconds")


def app_factory() -> FastAPI:  # pour uvicorn --factory
    return create_app()
