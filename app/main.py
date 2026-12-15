"""Application web : tableau de bord + tâches planifiées."""

from __future__ import annotations

import datetime as dt
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from zoneinfo import ZoneInfo

from apscheduler.schedulers.background import BackgroundScheduler
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from . import fetcher
from .config import Settings, load_settings
from .store import Store
from .summary import JOURS, build_summary, send_summary

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("pronote")

TEMPLATES = Jinja2Templates(directory=Path(__file__).parent / "templates")


class Service:
    def __init__(self, settings: Settings, client_factory=fetcher.make_client):
        self.settings = settings
        self.tz = ZoneInfo(settings.timezone)
        self.store = Store(settings.data_dir)
        self.client_factory = client_factory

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
    def refresh():
        service.refresh()
        return RedirectResponse("/", status_code=303)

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


def app_factory() -> FastAPI:  # pour uvicorn --factory
    return create_app()
