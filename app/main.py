"""Application web : tableau de bord + tâches planifiées."""

from __future__ import annotations

import datetime as dt
import logging
import os
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from zoneinfo import ZoneInfo

from apscheduler.schedulers.background import BackgroundScheduler
import markdown as md
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from markupsafe import Markup

from . import fetcher
from .config import Settings, load_settings
from .revision import RevisionService, _fr_date
from .store import Store
from .summary import JOURS, build_summary, notify, send_summary

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("pronote")

TEMPLATES = Jinja2Templates(directory=Path(__file__).parent / "templates")


def _markdown(text: str | None) -> Markup:
    # Le HTML brut est neutralisé : seul le Markdown est interprété.
    safe = (text or "").replace("&", "&amp;").replace("<", "&lt;")
    return Markup(md.markdown(safe, extensions=["sane_lists", "tables"]))


TEMPLATES.env.filters["markdown"] = _markdown
TEMPLATES.env.filters["fr_date"] = _fr_date


class Service:
    def __init__(self, settings: Settings, client_factory=fetcher.make_client, ask=None):
        self.settings = settings
        self.tz = ZoneInfo(settings.timezone)
        self.store = Store(settings.data_dir)
        self.client_factory = client_factory
        send = lambda title, text: notify(title, text, settings.notifications)
        self.revision = {
            c.id: RevisionService(settings, c, send, **({"ask": ask} if ask else {}))
            for c in settings.children if c.revision
        }

    def today(self) -> dt.date:
        return dt.datetime.now(self.tz).date()

    def refresh(self, background: bool = True) -> None:
        for child in self.settings.children:
            rev = self.revision.get(child.id)
            try:
                data = fetcher.fetch_child(
                    child, self.settings, today=self.today(), client_factory=self.client_factory,
                    course_library=rev.library if rev else None,
                )
                self.store.update_child(child.id, data)
                log.info("Données mises à jour pour %s", child.id)
            except Exception as exc:
                log.exception("Échec de récupération pour %s", child.id)
                self.store.set_error(child.id, f"{type(exc).__name__}: {exc}")
                continue
            if rev:
                # Notifications, résumés et questions : peut prendre plusieurs minutes
                self.run(rev.process, data.get("tests", []), self.today(), background=background)

    @staticmethod
    def run(fn, *args, background: bool = True) -> None:
        if background:
            threading.Thread(target=fn, args=args, daemon=True).start()
        else:
            fn(*args)

    def daily_summary(self) -> list[str]:
        self.refresh()
        text = build_summary(self.store.snapshot(), self.today())
        return send_summary(text, self.settings.notifications)


def create_app(settings: Settings | None = None, client_factory=None, start_scheduler=True,
               ask=None, background=True) -> FastAPI:
    settings = settings or load_settings()
    service = Service(settings, client_factory or fetcher.make_client, ask=ask)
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
                "revision_ids": list(service.revision),
            },
        )

    @app.post("/refresh")
    def refresh():
        service.refresh(background=background)
        return RedirectResponse("/", status_code=303)

    def _rev(child_id: str) -> RevisionService:
        rev = service.revision.get(child_id)
        if rev is None:
            raise HTTPException(404, "Révisions non activées pour cet enfant")
        return rev

    def _tests(child_id: str) -> list[dict]:
        child = service.store.snapshot()["children"].get(child_id) or {}
        return child.get("tests", [])

    @app.get("/revision/{child_id}", response_class=HTMLResponse)
    def revision_page(request: Request, child_id: str):
        rev = _rev(child_id)
        state = rev.tests_state()
        tests = [
            {**t, **{k: v for k, v in state.get(t["key"], {}).items() if k.startswith("questions")},
             "questions": rev.questions_text(t["key"])}
            for t in _tests(child_id)
        ]
        by_subject: dict[str, list] = {}
        for f in sorted(rev.library.files(), key=lambda f: f["date"], reverse=True):
            by_subject.setdefault(f["subject"], []).append(f)
        return TEMPLATES.TemplateResponse(request, "revision.html", {
            "child": rev.child, "tests": tests, "subjects": sorted(by_subject.items()),
            "pending": len(rev.library.pending()), "busy": rev.lock.locked(),
        })

    @app.get("/revision/{child_id}/pdf/{key}")
    def revision_pdf(child_id: str, key: str):
        rev = _rev(child_id)
        entry = rev.library.get(key)
        if entry is None:
            raise HTTPException(404)
        return FileResponse(rev.library.path_of(entry), media_type="application/pdf", filename=entry["name"])

    @app.post("/revision/{child_id}/process")
    def revision_process(child_id: str):
        rev = _rev(child_id)
        service.run(rev.process, _tests(child_id), service.today(), background=background)
        return RedirectResponse(f"/revision/{child_id}", status_code=303)

    @app.post("/revision/{child_id}/questions")
    def revision_questions(child_id: str, key: str):
        rev = _rev(child_id)
        test = next((t for t in _tests(child_id) if t["key"] == key), None)
        if test is None:
            raise HTTPException(404, "Interro inconnue")

        def job():
            with rev.lock:
                try:
                    rev.generate_questions(test)
                except Exception:
                    log.exception("Questions impossibles pour %s", key)

        service.run(job, background=background)
        return RedirectResponse(f"/revision/{child_id}", status_code=303)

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
