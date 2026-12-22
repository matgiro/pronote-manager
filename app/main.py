"""Application web : tableau de bord + tâches planifiées."""

from __future__ import annotations

import datetime as dt
import functools
import json
import logging
import os
import threading
from contextlib import asynccontextmanager
from urllib.parse import quote
from pathlib import Path
from zoneinfo import ZoneInfo

import threading

from apscheduler.schedulers.background import BackgroundScheduler
import markdown as md
from fastapi import Body, FastAPI, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.concurrency import run_in_threadpool
from fastapi.templating import Jinja2Templates
from markupsafe import Markup

from . import agenda, children as children_mod, claude, daily, fetcher, qrlogin, revision, updater as updater_mod
from . import svg as svg_mod, training as training_mod, vacances
from .config import Settings, load_settings
from .render import fr_datetime, mini_markdown, section
from .activity import TRACKER
from .revision import RevisionService, _fr_date
from .store import Store
from .summary import JOURS, build_summary, notify, send_summary

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("pronote")

TEMPLATES = Jinja2Templates(directory=Path(__file__).parent / "templates")
TEMPLATES.env.filters["md"] = mini_markdown
TEMPLATES.env.filters["frdt"] = fr_datetime
TEMPLATES.env.filters["subj"] = daily.pretty_subject
TEMPLATES.env.filters["section"] = section


def _markdown(text: str | None) -> Markup:
    # Le HTML brut est neutralisé : seul le Markdown est interprété, plus les schémas
    # ```svg``` de Claude, nettoyés (app/svg.py).
    text, schemas = svg_mod.split_blocks(text or "")
    safe = text.replace("&", "&amp;").replace("<", "&lt;")
    html = md.markdown(safe, extensions=["sane_lists", "tables"])
    for i, schema in enumerate(schemas):
        html = html.replace(f"<p>@@SVG{i}@@</p>", f'<figure class="schema-box">{schema}</figure>' if schema else "")
    return Markup(html)


TEMPLATES.env.filters["markdown"] = _markdown


def _bold(text) -> Markup:
    """Texte de fiche : HTML neutralisé, **gras** interprété."""
    import re as _re
    from markupsafe import escape

    return Markup(_re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", str(escape(str(text or "")))))


TEMPLATES.env.filters["bold"] = _bold
TEMPLATES.env.filters["note"] = lambda v: "" if v is None else (
    str(int(v)) if float(v).is_integer() else f"{float(v):.1f}".replace(".", ","))
TEMPLATES.env.filters["fr_date"] = _fr_date


class Service:
    def __init__(self, settings: Settings, client_factory=fetcher.make_client, ask=None):
        self.settings = settings
        self.tz = ZoneInfo(settings.timezone)
        self.store = Store(settings.data_dir)
        self.children = children_mod.ChildrenStore(settings.data_dir)
        self.children.apply(settings)  # prénoms, noms, ENT réglés dans ⚙ Réglages
        self.zones = vacances.ZoneStore(settings.data_dir)
        self.zones.apply(settings)  # zone de vacances choisie dans ⚙ Réglages
        self.holiday_done = None  # agenda.ReadMarks des révisions cochées, fixé par create_app
        self.tokens = qrlogin.TokenStore(settings.data_dir)  # connexions par QR code
        if client_factory is fetcher.make_client:
            client_factory = functools.partial(fetcher.make_client, tokens=self.tokens)
        self.client_factory = client_factory
        self._send = lambda title, text: notify(title, text, settings.notifications)
        self._ask_override = ask
        self.revision: dict[str, RevisionService] = {}
        self.sync_children()
        self.claude = claude.ClaudeSettings(settings.data_dir)
        if os.environ.get("HOME", "").startswith(str(settings.data_dir)):
            os.makedirs(os.environ["HOME"], exist_ok=True)  # Claude Code y garde sa connexion
        self.summaries = claude.SummaryCache(settings.data_dir)
        self.ask = claude.ask  # remplaçable dans les tests
        self._summary_lock = threading.Lock()

    def sync_children(self) -> None:
        """Révisions (interros, fiches…) pour les enfants qui les ont activées, après un changement des réglages."""
        wanted = {c.id: c for c in self.settings.children if c.revision}
        for cid in list(self.revision):
            if cid not in wanted:
                del self.revision[cid]
        for cid, c in wanted.items():
            if cid not in self.revision:
                self.revision[cid] = RevisionService(self.settings, c, self._send,
                                                     **({"ask": self._ask_override} if self._ask_override else {}))

    def today(self) -> dt.date:
        return dt.datetime.now(self.tz).date()

    def refresh(self, background: bool = True) -> None:
        with TRACKER.task("Récupération Pronote", total=len(self.settings.children)) as task:
            self._refresh(task, background)

    def _refresh(self, task, background: bool) -> None:
        for child in self.settings.children:
            rev = self.revision.get(child.id)
            task.step(child.first_name or child.display_name)
            try:
                data = fetcher.fetch_child(
                    child, self.settings, today=self.today(), client_factory=self.client_factory,
                    course_library=rev.library if rev else None,
                )
                self.store.update_child(child.id, data)
                log.info("Données mises à jour pour %s", child.id)
                self.push_reads(child, data)
            except Exception as exc:
                log.exception("Échec de récupération pour %s", child.id)
                message = f"{type(exc).__name__}: {exc}"
                if type(exc).__name__ == "ENTLoginError":
                    message += " → essaie la connexion par QR code dans ⚙ Réglages"
                self.store.set_error(child.id, message)
                continue
            if rev:
                # Notifications, résumés et questions : peut prendre plusieurs minutes
                self.process_revisions(child, data, background)
        if self.settings.auto_summary:
            # Résumés Claude (rappelé seulement si les messages ont changé)
            self.run(self.summarize_all, background=background)

    def holiday_program(self, child, data: dict) -> tuple[vacances.Holiday | None, list[dict]]:
        """Vacances en cours pour cet enfant et ses révisions, matière par matière."""
        zone = vacances.zone_for(child, self.settings)
        holiday = vacances.current(zone, self.today())
        if holiday is None:
            return None, []
        rev = self.revision.get(child.id)
        return holiday, vacances.program(data, holiday, vacances.previous_back(zone, holiday),
                                         rev.library.files() if rev else [])

    def process_revisions(self, child, data: dict, background: bool = True) -> None:
        def job():
            holiday, program = self.holiday_program(child, data)
            rev.process(data.get("tests", []), self.today(), program, holiday.week_end if holiday else None)

        rev = self.revision[child.id]
        self.run(job, background=background)

    def summary_text(self) -> str:
        snap, today = self.store.snapshot(), self.today()
        revisions = {}
        for child in self.settings.children:
            _, program = self.holiday_program(child, snap["children"].get(child.id) or {})
            done = self.holiday_done.get(child.id) if self.holiday_done else set()
            revisions[child.id] = [daily.pretty_subject(r["subject"]) for r in program if r["key"] not in done]
        zones = {c.id: vacances.zone_for(c, self.settings) for c in self.settings.children}
        return build_summary(snap, today, zones, revisions)

    msg_reads = None  # agenda.ReadMarks des messages, fixé par create_app

    def push_reads(self, child, data: dict | None = None) -> int:
        """Reporte dans Pronote les messages marqués « ✓ Lu » dans l'appli et encore non lus là-bas."""
        if self.msg_reads is None:
            return 0
        if data is None:
            data = self.store.snapshot()["children"].get(child.id) or {}
        marked = self.msg_reads.get(child.id)
        keys = {m["key"] for m in daily.received_messages(data) if m["unread"] and m["key"] in marked}
        if not keys:
            return 0
        try:
            done = fetcher.mark_read_in_pronote(self.client_factory(child), keys)
        except Exception:
            log.exception("Impossible de marquer les messages comme lus dans Pronote pour %s", child.id)
            return 0
        if done:
            for info in data.get("informations") or []:
                if daily.stable_key("i", info["date"], info["title"], info["author"]) in keys:
                    info["read"] = True
            for disc in data.get("discussions") or []:
                if any(daily.stable_key("d", disc["subject"], m["date"][:16], m["author"]) in keys for m in disc.get("messages", [])):
                    disc["unread"] = 0
            self.store.update_child(child.id, data)
            log.info("%s message(s) marqué(s) lu(s) dans Pronote pour %s", done, child.id)
        return done

    def summarize_all(self) -> None:
        self.summarize_day()
        self.summarize_discussions()

    def summarize_day(self) -> None:
        """Résumé Claude des messages reçus hier et aujourd'hui par chaque enfant."""
        with TRACKER.task("Résumé des messages") as task:
            self._summarize_day(task)

    def _summarize_day(self, task) -> None:
        today = self.today()
        snap = self.store.snapshot()
        cfg = None
        for day in (today, daily.previous_day(today)):
            for child in self.settings.children:
                data = snap["children"].get(child.id)
                if not data:
                    continue
                messages = daily.day_messages(data, day)
                info = {"date": day.isoformat(), "count": len(messages)}
                if not messages:
                    self.store.set_daily(child.id, {**info, "status": "empty"})
                    continue
                cfg = cfg or self.claude.config()
                prompt = daily.prompt(child.display_name, messages, _fr_long_date(today), yesterday=day != today)
                key = claude.SummaryCache.key(prompt, cfg)
                cached = self.summaries.get(key)
                if cached:
                    self.store.set_daily(child.id, {**cached, **info, "status": "ok"})
                    continue
                self.store.set_daily(child.id, {**info, "status": "pending"})
                task.step(f"{child.first_name or child.display_name} · {"aujourd’hui" if day == today else "hier"}")
                try:
                    text = self.ask(prompt, cfg, daily.SYSTEM)
                except Exception as exc:
                    log.warning("Résumé des messages impossible pour %s (%s) : %s", child.id, day, exc)
                    self.store.set_daily(child.id, {**info, "status": "error", "error": str(exc)})
                    continue
                value = {"text": text, "at": _now_iso(self.tz)}
                self.summaries.put(key, value)
                self.store.set_daily(child.id, {**value, **info, "status": "ok"})

    @staticmethod
    def run(fn, *args, background: bool = True) -> None:
        if background:
            threading.Thread(target=fn, args=args, daemon=True).start()
        else:
            fn(*args)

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
                                             _fr_long_date(self.today()), self.settings.discussions_days)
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
        prompt = claude.discussion_prompt(child.display_name, discussion, _fr_long_date(self.today()))
        key = claude.SummaryCache.key(prompt, cfg)
        cached = self.summaries.get(key)
        if cached:
            return cached
        value = {"text": self.ask(prompt, cfg, claude.SYSTEM), "at": _now_iso(self.tz)}
        self.summaries.put(key, value)
        return value

    def daily_summary(self) -> list[str]:
        self.refresh()
        return send_summary(self.summary_text(), self.settings.notifications)


def create_app(settings: Settings | None = None, client_factory=None, start_scheduler=True,
               ask=None, background=True) -> FastAPI:
    settings = settings or load_settings()
    service = Service(settings, client_factory or fetcher.make_client, ask=ask)
    parent_code = training_mod.ParentCode(settings.data_dir)
    family = agenda.Family(settings.data_dir)
    updater = updater_mod.Updater(settings.data_dir)
    obs_reads = agenda.ReadMarks(Path(settings.data_dir) / "observations-lues.json")
    msg_reads = agenda.ReadMarks(Path(settings.data_dir) / "messages-lus.json")
    service.msg_reads = msg_reads
    holiday_done = agenda.ReadMarks(Path(settings.data_dir) / "revisions-faites.json")
    service.holiday_done = holiday_done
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
            scheduler.add_job(lambda: updater.tick(dt.datetime.now(service.tz)), "cron", minute=17, id="update")
            scheduler.start()
        yield
        if scheduler.running:
            scheduler.shutdown(wait=False)

    app = FastAPI(title="Pronote manager", lifespan=lifespan)
    PROFILE_COOKIE = "profil"
    OPEN_PATHS = ("/static/", "/api/", "/health", "/profil", "/pj/")

    @app.middleware("http")
    async def profile_gate(request: Request, call_next):
        """Premier lancement : choisir Parent ou un enfant (gardé dans un cookie).
        Un enfant ne voit que sa page simple (planning, devoirs, cours) et ses révisions."""
        path = request.url.path
        if request.method == "GET" and not path.startswith(OPEN_PATHS):
            who = request.cookies.get(PROFILE_COOKIE)
            ids = {c.id for c in settings.children}
            if who != "parent" and who not in ids:
                nxt = path + (f"?{request.url.query}" if request.url.query else "")
                return RedirectResponse(f"/profil?next={quote(nxt)}", status_code=303)
            if who in ids and not path.startswith((f"/eleve/{who}", f"/revision/{who}")):
                return RedirectResponse(f"/eleve/{who}", status_code=303)
        return await call_next(request)
    app.state.service = service
    app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static")

    COLORS = ["clara", "lucas", "c3", "c4"]  # couleur de chaque enfant, dans l'ordre de la configuration

    def _child_view(snap: dict, child, today: dt.date, full: bool = False) -> dict:
        data = snap["children"].get(child.id)
        index = next(i for i, c in enumerate(settings.children) if c.id == child.id)
        view = {
            "id": child.id, "name": child.first_name or child.display_name, "missing": data is None,
            "error": (snap.get("errors") or {}).get(child.id), "revision": child.id in service.revision,
            "color": COLORS[index % len(COLORS)],
            "defaults": daily.default_views(dt.datetime.now(service.tz)),
        }
        if data is None:
            return view
        zone = vacances.zone_for(child, settings)
        holiday, program = service.holiday_program(child, data)
        if holiday:
            view["defaults"]["horaires"] = "demain"  # la rentrée, pas aujourd'hui
            view["holiday"] = _holiday_view(child, data, holiday, program, today)
        yesterday = daily.previous_day(today)
        read_msgs, events = msg_reads.get(child.id), family.events()

        def msgs(items: list[dict]) -> list[dict]:
            daily.mark_read(items, read_msgs)
            for m in items:
                m["dates"] = agenda.find_dates(f"{m['title']}\n{m.get('content') or ''}", today)
                m["event"] = events.get(f"{child.id}|{m['key']}")
            return items

        view.update({
            "fetched_at": data.get("fetched_at"),
            "school": _pretty_name(data.get("school")), "class_name": data.get("class_name"),
            "messages": {
                "jour": {"list": msgs(daily.day_messages(data, today)), "label": "aujourd'hui",
                         "summary": service.store.daily(snap, child.id, today.isoformat())},
                "veille": {"list": msgs(daily.day_messages(data, yesterday)), "label": "hier",
                           "summary": service.store.daily(snap, child.id, yesterday.isoformat())},
            },
            "horaires": {"jour": daily.schedule(data, today), "demain": daily.next_day(data, today, zone)},
            "tests": daily.upcoming_tests(data, today, None if full else 4),
            "informations_ok": data.get("informations") is not None,
            "informations_error": data.get("informations_error"),
            "informations_count": len(data.get("informations") or []),
        })
        read_ids = obs_reads.get(child.id)
        view["observations_recent"] = daily.recent_observations(data, today, read_ids=read_ids)
        if full:
            older = today - dt.timedelta(days=settings.informations_days)
            all_tests = daily.upcoming_tests(data, today)
            homework = daily.homework_groups(data, today, all_tests)
            view.update({
                "older_messages": msgs([m for m in daily.received_messages(data, older) if m["date"][:10] < yesterday.isoformat()]),
                "homework_groups": homework,
                "homework_todo": sum(len(g["items"]) for g in homework if not g.get("done")),
                "grade_rows": daily.grade_rows(data), "average": daily.recent_average(data),
                "timetable": daily.timetable(data, today, all_tests, *((holiday.back, holiday.week_end) if holiday else ())),
                "observations": daily.observations(data, read_ids),
                "observations_ok": data.get("observations") is not None,
                "prep": _prep(child, all_tests),
                "courses": _courses(child),
            })
        return view

    def _holiday_view(child, data: dict, holiday, program: list[dict], today: dt.date) -> dict:
        """Devoirs de la semaine de la rentrée et révisions de chaque matière."""
        rev = service.revision.get(child.id)
        done = holiday_done.get(child.id)
        state = rev.tests_state() if rev else {}
        back, end = holiday.back.isoformat(), holiday.week_end.isoformat()
        rows = []
        for r in program:
            key, errors = r["key"], state.get(r["key"]) or {}
            first = r["first_lesson"]
            rows.append({
                "key": key, "subject_name": daily.pretty_subject(r["subject"]), "done": key in done,
                "color": daily.SUBJECT_COLORS[daily.subject_index(r["subject"])],
                "exam": r["exam"], "exam_label": _fr_date(r["exam"]["date"]) if r["exam"] else None,
                "files": r["files"], "hour": first[11:16].replace(":", "h") if first else None,
                "day_label": _fr_date(r["day"]) if r["day"] else "",
                "use_fiches": bool(rev and child.fiches), "use_training": bool(rev and child.entrainement),
                "fiche": bool(rev and child.fiches and rev.fiche(key)),
                "training": bool(rev and child.entrainement and rev.training(key)),
                "error": errors.get("fiche_error") or errors.get("training_error"),
            })
        homework = [h for h in data.get("homework") or [] if back <= h["date"] <= end]
        return {
            "name": holiday.name, "back": back, "back_label": _fr_long_date(holiday.back).rsplit(" ", 1)[0],
            "days_left": (holiday.back - today).days, "active": rev is not None,
            "revisions": rows, "revisions_todo": sum(1 for r in rows if not r["done"]),
            "homework": [{**h, "subject_name": daily.pretty_subject(h["subject"]), "day": _fr_date(h["date"])}
                         for h in homework if not h["done"]],
            "homework_done": sum(1 for h in homework if h["done"]),
        }

    def _prep(child, tests: list[dict]) -> list[dict]:
        """Préparation de chaque interro à venir : cours retrouvés, questions prêtes."""
        rev = service.revision.get(child.id)
        if rev is None:
            return [{**t, "subject_name": daily.pretty_subject(t["subject"]), "courses": None, "questions": None}
                    for t in tests]
        from .revision import norm_subject

        state = rev.tests_state()
        files = rev.library.files()
        out = []
        for t in tests:
            key = t.get("key") or f"{t['date']}|{norm_subject(t['subject'])}"
            subject_files = [f for f in files if norm_subject(f["subject"]) == norm_subject(t["subject"])
                             and f.get("kind") != "photo"]
            subject_files.sort(key=lambda f: f["date"], reverse=True)
            out.append({**t, "key": key, "subject_name": daily.pretty_subject(t["subject"]),
                        "use_fiches": child.fiches, "use_training": child.entrainement,
                        "courses": len(subject_files), "files": subject_files[:5],
                        "summaries": sum(1 for f in subject_files if f.get("summary")),
                        "questions": rev.questions_text(key), "photos": rev.library.photos_for(key),
                        "fiche": rev.fiche(key) is not None,
                        "training": _training_summary(rev.training(key)),
                        "training_error": (state.get(key) or {}).get("training_error"),
                        "fiche_error": (state.get(key) or {}).get("fiche_error"),
                        "questions_error": (state.get(key) or {}).get("questions_error")})
        return out

    def _training_summary(data: dict | None) -> dict | None:
        """Meilleure note et dernière note de chaque niveau d'entraînement."""
        if data is None:
            return None
        out = {}
        for ex in training_mod.EXERCISES:
            tries = [a for a in data.get("attempts", []) if a.get("ex") == ex["id"]]
            out[ex["id"]] = {**ex, "count": len(data.get(ex["id"]) or []), "tries": len(tries),
                             "best": max((a["score"] for a in tries), default=None),
                             "last": tries[-1]["score"] if tries else None}
        return out

    def _courses(child) -> list[dict] | None:
        rev = service.revision.get(child.id)
        if rev is None or not child.cours:
            return None
        by_subject: dict[str, list] = {}
        for f in sorted(rev.library.files(), key=lambda f: f["date"], reverse=True):
            if f.get("kind") == "texte":
                try:
                    f = {**f, "text": rev.library.path_of(f).read_text(encoding="utf-8")}
                except OSError:
                    f = {**f, "text": ""}
            by_subject.setdefault(f["subject"], []).append(f)
        return [{"subject": s, "subject_name": daily.pretty_subject(s), "color": daily.SUBJECT_COLORS[daily.subject_index(s)],
                 "files": fs} for s, fs in sorted(by_subject.items())]

    def _tabs(active: str) -> list[dict]:
        tabs = [{"href": "/", "label": "Les deux" if len(settings.children) == 2 else "Tous", "active": active == "",
                 "settings": active == "settings"}]
        tabs += [{"href": f"/enfant/{c.id}", "label": c.first_name or c.display_name, "active": active == c.id,
                  "color": COLORS[i % len(COLORS)]} for i, c in enumerate(settings.children)]
        return tabs

    def _profile_page(request, nxt="/", error=None):
        who = request.cookies.get(PROFILE_COOKIE)
        return TEMPLATES.TemplateResponse(request, "profil.html", {
            "children": [{"id": c.id, "name": c.first_name or c.display_name, "color": COLORS[i % len(COLORS)]}
                         for i, c in enumerate(settings.children)],
            "next": nxt, "error": error,
            "need_code": bool(who and who != "parent" and parent_code.is_set()),
        })

    @app.get("/profil", response_class=HTMLResponse)
    def profile_choose(request: Request, next: str = "/"):
        return _profile_page(request, _safe_back(next, "/"))

    @app.post("/profil")
    async def profile_set(request: Request, next: str = "/"):
        form = await request.form()
        who = str(form.get("who") or "")
        ids = {c.id for c in settings.children}
        if who != "parent" and who not in ids:
            raise HTTPException(400, "Profil inconnu")
        current = request.cookies.get(PROFILE_COOKIE)
        if who == "parent" and current in ids and parent_code.is_set() and not parent_code.check(str(form.get("code") or "")):
            return _profile_page(request, _safe_back(next, "/"), error="Code parent incorrect")
        target = _safe_back(next, "/") if who == "parent" else f"/eleve/{who}"
        res = RedirectResponse(target, status_code=303)
        res.set_cookie(PROFILE_COOKIE, who, max_age=10 * 365 * 24 * 3600, samesite="lax")
        return res

    @app.get("/eleve/{child_id}", response_class=HTMLResponse)
    def student_page(request: Request, child_id: str):
        child = _child_or_404(child_id)
        snap = service.store.snapshot()
        today = service.today()
        return TEMPLATES.TemplateResponse(request, "child.html", {
            "c": _child_view(snap, child, today, full=True), "tabs": [], "student": True,
            "updated_at": snap.get("updated_at"), "today_label": _fr_long_date(today),
            "days": _week_days(today),
        })

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request):
        snap = service.store.snapshot()
        today = service.today()
        return TEMPLATES.TemplateResponse(request, "home.html", {
            "children": [_child_view(snap, c, today) for c in settings.children],
            "tabs": _tabs(""), "updated_at": snap.get("updated_at"), "today_label": _fr_long_date(today),
        })

    @app.get("/enfant/{child_id}", response_class=HTMLResponse)
    def child_page(request: Request, child_id: str):
        child = next((c for c in settings.children if c.id == child_id), None)
        if child is None:
            raise HTTPException(404, "Enfant inconnu")
        snap = service.store.snapshot()
        today = service.today()
        return TEMPLATES.TemplateResponse(request, "child.html", {
            "c": _child_view(snap, child, today, full=True), "tabs": _tabs(child_id),
            "updated_at": snap.get("updated_at"), "today_label": _fr_long_date(today),
            "days": _week_days(today),
        })

    @app.get("/pj/{child_id}/{info_id}/{name}")
    def attachment(child_id: str, info_id: str, name: str):
        """Pièce jointe d'une information, gardée sur le serveur."""
        root = (settings.data_dir / "pieces-jointes").resolve()
        path = (root / child_id / info_id / name).resolve()
        if root not in path.parents or not path.is_file():
            raise HTTPException(404, "Pièce jointe introuvable")
        return FileResponse(path, filename=name, content_disposition_type="inline")

    def _safe_back(back: str, default: str) -> str:
        return back if back.startswith("/") and not back.startswith("//") else default

    def _child_or_404(child_id: str):
        child = next((c for c in settings.children if c.id == child_id), None)
        if child is None:
            raise HTTPException(404, "Enfant inconnu")
        return child

    @app.post("/observations/{child_id}/{obs_id}/lue")
    def mark_observation_read(child_id: str, obs_id: str, back: str = ""):
        """Marque une observation comme lue dans l'appli (elle quitte la liste rouge et l'accueil)."""
        _child_or_404(child_id)
        obs_reads.add(child_id, obs_id)
        return RedirectResponse(_safe_back(back, f"/enfant/{child_id}#obs"), status_code=303)

    @app.post("/vacances/{child_id}/revu")
    def mark_revision_done(child_id: str, key: str, back: str = "", undo: str = ""):
        """Coche (ou décoche) la révision d'une matière pendant les vacances."""
        _child_or_404(child_id)
        (holiday_done.remove if undo else holiday_done.add)(child_id, key)
        return RedirectResponse(_safe_back(back, f"/enfant/{child_id}#hw"), status_code=303)

    @app.post("/api/vacances")
    def save_zone(body: dict = Body(...)):
        try:
            service.zones.save(settings, str(body.get("zone") or ""))
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        service.refresh_in_background()  # devoirs et horaires de la semaine de la rentrée
        return {"zone": settings.zone, "children": _zones_view()}

    def _zones_view() -> list[dict]:
        """Zone de chaque enfant et ses vacances en cours ou à venir, pour ⚙ Réglages."""
        out = []
        for c in settings.children:
            zone = vacances.zone_for(c, settings)
            today = service.today()
            h = vacances.current(zone, today) or vacances.upcoming(zone, today)
            out.append({"name": c.first_name or c.display_name, "zone": zone,
                        "next": f"{h.name}, du {_fr_long_date(h.start)} à la reprise le {_fr_long_date(h.back)}" if h else ""})
        return out

    @app.post("/messages/{child_id}/lu")
    def mark_message_read(child_id: str, key: str, back: str = "", undo: str = ""):
        """✓ Lu sur un message : il quitte l'accueil et passe en gris dans l'espace de l'enfant."""
        child = _child_or_404(child_id)
        (msg_reads.remove if undo else msg_reads.add)(child_id, key)
        if not undo:  # aussi dans Pronote, en arrière-plan
            service.run(service.push_reads, child, background=background)
        return RedirectResponse(_safe_back(back, f"/enfant/{child_id}#msg"), status_code=303)

    def _find_message(child_id: str, key: str) -> dict | None:
        data = service.store.snapshot()["children"].get(child_id) or {}
        return next((m for m in daily.received_messages(data) if m["key"] == key), None)

    def _agenda_page(request, child, message, key, back, form=None, error=None, done=None, link=None):
        today = service.today()
        dates = agenda.find_dates(f"{message['title']}\n{message.get('content') or ''}", today) if message else []
        if form is None:
            first = dates[0] if dates else {"date": (today + dt.timedelta(days=1)).isoformat(), "time": "", "deadline": False}
            name = child.first_name or child.display_name
            title = message["title"] if message else ""
            if first.get("deadline"):
                title = f"Réponse attendue : {title}"
            body = ""
            if message:
                body = f"{message['category']} · {message['author']} · reçu le {fr_datetime(message['date'])}\n\n{message.get('content') or ''}"
                if settings.public_url:
                    body += f"\n\n{settings.public_url.rstrip('/')}/enfant/{child.id}#msg"
            form = {"title": f"{name} – {title}" if title else name, "date": first["date"], "time": first.get("time", ""),
                    "duration": 60, "description": body.strip(),
                    "guests": [m["email"] for m in family.members() if m.get("invite", True)],
                    "reminders": [r["minutes"] for r in agenda.REMINDERS]}
        return TEMPLATES.TemplateResponse(request, "agenda.html", {
            "child": child, "message": message, "key": key, "back": back, "form": form, "dates": dates,
            "members": family.members(), "reminders": agenda.REMINDERS, "linked": bool(family.agenda().get("url")),
            "error": error, "done": done, "link": link, "tabs": _tabs(child.id),
            "today_label": _fr_long_date(today), "updated_at": None,
        })

    @app.get("/agenda/nouveau", response_class=HTMLResponse)
    def agenda_new(request: Request, child: str, key: str = "", back: str = ""):
        c = _child_or_404(child)
        message = _find_message(child, key) if key else None
        return _agenda_page(request, c, message, key, _safe_back(back, f"/enfant/{child}#msg"))

    @app.post("/agenda/nouveau", response_class=HTMLResponse)
    async def agenda_create(request: Request, child: str, key: str = "", back: str = ""):
        c = _child_or_404(child)
        raw = await request.form()
        form = {k: raw.get(k) for k in ("title", "date", "time", "duration", "description")}
        form["guests"], form["reminders"] = raw.getlist("guests"), [int(x) for x in raw.getlist("reminders") if x.isdigit()]
        message = _find_message(child, key) if key else None
        back = _safe_back(back, f"/enfant/{child}#msg")
        try:
            event = agenda.build_event(form, service.tz, family.members())
        except ValueError as exc:
            return _agenda_page(request, c, message, key, back, form, error=str(exc))
        cfg = family.agenda()
        if not cfg.get("url"):
            return _agenda_page(request, c, message, key, back, form, link=agenda.google_link(event))
        try:
            await run_in_threadpool(agenda.create_event, cfg, event)
        except agenda.AgendaError as exc:
            return _agenda_page(request, c, message, key, back, form, error=str(exc), link=agenda.google_link(event))
        if key:
            family.remember_event(f"{child}|{key}", {"date": event["date"], "time": event.get("time", ""),
                                                    "title": event["title"], "guests": event["guests"],
                                                    "created": dt.datetime.now(service.tz).isoformat(timespec="minutes")})
        return _agenda_page(request, c, message, key, back, form, done=event)

    @app.get("/api/update")
    def update_status():
        return updater.public()

    @app.post("/api/update/check")
    def update_check():
        try:
            return updater.check()
        except updater_mod.UpdateError as exc:
            raise HTTPException(502, str(exc)) from None

    @app.post("/api/update/install")
    def update_install():
        try:
            return updater.install()
        except updater_mod.UpdateError as exc:
            raise HTTPException(400, str(exc)) from None

    @app.post("/api/update/auto")
    def update_auto(body: dict = Body(...)):
        return updater.set_auto(bool(body.get("auto")))

    @app.get("/api/famille")
    def get_family():
        return {"members": family.members(), "agenda": {"url": family.agenda().get("url", "")}}

    @app.post("/api/famille")
    def save_family(body: list[dict] = Body(...)):
        try:
            return {"members": family.save_members(body)}
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None

    @app.post("/api/agenda")
    def save_agenda(body: dict = Body(...)):
        try:
            cfg = family.save_agenda(body.get("url", ""))
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        return {"url": cfg.get("url", "")}

    @app.post("/api/agenda/test")
    def test_agenda():
        try:
            return {"ok": True, "calendar": agenda.ping(family.agenda())}
        except agenda.AgendaError as exc:
            raise HTTPException(502, str(exc)) from None

    @app.get("/agenda/script.gs", response_class=PlainTextResponse)
    def agenda_script():
        return agenda.script_code(family.agenda()["secret"])

    @app.get("/api/debug/presence/{child_id}")
    def debug_presence(child_id: str):
        """Diagnostic : éléments de vie scolaire (observations, punitions…) par genre."""
        child = next((c for c in settings.children if c.id == child_id), None)
        if child is None:
            raise HTTPException(404, "Enfant inconnu")
        items = fetcher.presence_items(service.client_factory(child))
        by_genre: dict = {}
        for item in items:
            by_genre.setdefault(str(item.get("G")), []).append(item)
        return {g: {"nombre": len(v), "exemple": v[0]} for g, v in by_genre.items()}

    @app.get("/api/debug/informations/{child_id}")
    def debug_informations(child_id: str):
        """Diagnostic : ce que Pronote renvoie pour les informations de cet enfant."""
        child = next((c for c in settings.children if c.id == child_id), None)
        if child is None:
            raise HTTPException(404, "Enfant inconnu")
        client = service.client_factory(child)
        out: dict = {"client": type(client).__name__}
        try:
            resp = client.post("PageActualites", 8, {"modesAffActus": {"_T": 26, "V": "[0..3]"}})
            modes = resp["dataSec"]["data"]["listeModesAff"]
            raws = [r for m in modes for r in (m.get("listeActualites") or {}).get("V", [])]
            out["liste"] = len(raws)
            if raws:
                first = raws[0]
                out["premier_cles"] = sorted(first)
                out["premier"] = {k: v for k, v in first.items() if k in ("N", "L", "listeQuestions", "genrePublic", "public", "elementsPublic")}
        except Exception as exc:
            out["liste_erreur"] = f"{type(exc).__name__}: {exc}"
            raws = []
        details = []
        for r in raws[:2]:
            d = fetcher.information_detail(client, str(r.get("N")), debug=True)
            details.append({"titre": r.get("L"), "variante": d.get("variant"), "texte": (d.get("text") or "")[:300],
                            "pj": [a.name for a in d.get("attachments", [])], "erreurs": d.get("errors"),
                            "cles": d.get("raw_keys")})
        out["details"] = details
        return out

    @app.get("/api/activity")
    def activity():
        """Tâches de fond en cours, en attente et terminées depuis peu."""
        return TRACKER.snapshot()

    @app.get("/api/daily/status")
    def daily_status():
        snap = service.store.snapshot()
        return {f"{cid}/{day}": v.get("status") for cid, days in (snap.get("daily") or {}).items()
                if isinstance(days, dict) and "status" not in days for day, v in days.items()}

    @app.post("/refresh")
    def refresh(back: str = "/"):
        allowed = {"/", "/discussions"} | {f"/enfant/{c.id}" for c in settings.children}
        back = back if back in allowed else "/"
        if back == "/discussions":
            service.refresh_in_background()
        else:
            service.refresh(background=background)
        return RedirectResponse(back, status_code=303)

    @app.get("/discussions", response_class=HTMLResponse)
    def discussions_page(request: Request, voir: str = ""):
        if not voir:
            # Onglet retiré : l'ancienne adresse (CasaOS, appli Android) ouvre le tableau de bord
            return RedirectResponse("/", status_code=307)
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
        snap = service.store.snapshot()
        return TEMPLATES.TemplateResponse(request, "settings.html", {
            "tabs": _tabs("settings"), "today_label": _fr_long_date(service.today()),
            "updated_at": snap.get("updated_at"), "back": "/settings",
            "claude": service.claude.public(),
            "children": [dict(c, qrcode=service.tokens.status(c["id"])) for c in children_mod.public(settings)],
            "ents": children_mod.ent_choices(),
            "members": family.members(), "agenda_url": family.agenda().get("url", ""),
            "script": agenda.script_code(family.agenda()["secret"]),
            "parent_code_set": parent_code.is_set(), "update": updater.public(),
            "levels": children_mod.LEVELS, "zone": settings.zone, "zones": _zones_view(),
        })

    @app.get("/api/children")
    def get_children():
        return children_mod.public(settings)

    @app.post("/api/children")
    def save_children(body: list[dict] = Body(...)):
        try:
            result = service.children.save(settings, body)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        service.sync_children()
        service.refresh_in_background()  # nouvelle connexion avec les nouveaux réglages
        return result

    @app.post("/api/children/{child_id}/qrcode")
    async def qrcode_connect(child_id: str, request: Request):
        """Première connexion par QR code : image (capture ou photo) ou texte du QR code + code à 4 chiffres."""
        child = next((c for c in settings.children if c.id == child_id), None)
        if child is None:
            raise HTTPException(404, "Enfant inconnu")
        form = await request.form()
        try:
            upload = form.get("image")
            if upload is not None and hasattr(upload, "read"):
                qr = qrlogin.decode_image(await upload.read())
            else:
                qr = qrlogin.parse(form.get("qr_text") or "")
            client = await run_in_threadpool(qrlogin.register, child, qr, form.get("pin") or "", service.tokens)
        except qrlogin.QRCodeError as exc:
            raise HTTPException(400, str(exc)) from None
        names = [getattr(c, "name", "") for c in (getattr(client, "children", None) or [])]
        service.refresh_in_background()
        return {"ok": True, "children": names}

    @app.delete("/api/children/{child_id}/qrcode")
    def qrcode_forget(child_id: str):
        service.tokens.forget(child_id)
        return {"ok": True}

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

    def _rev(child_id: str) -> RevisionService:
        rev = service.revision.get(child_id)
        if rev is None:
            raise HTTPException(404, "Révisions non activées pour cet enfant")
        return rev

    def _tests(child_id: str) -> list[dict]:
        child = service.store.snapshot()["children"].get(child_id) or {}
        return child.get("tests", [])

    def _find_test(child_id: str, key: str) -> dict | None:
        """Interro de Pronote, ou révision d'une matière pendant les vacances."""
        child = _child_or_404(child_id)
        data = service.store.snapshot()["children"].get(child_id) or {}
        found = next((t for t in data.get("tests", []) if t["key"] == key), None)
        return found or next((r["test"] for r in service.holiday_program(child, data)[1] if r["key"] == key), None)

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
            "skipped": sorted((v for v in rev.library.data.get("seen", {}).values() if v.get("status") != "pdf"),
                              key=lambda v: v.get("date", ""), reverse=True),
        })

    @app.get("/revision/{child_id}/pdf/{key}")
    def revision_pdf(child_id: str, key: str):
        rev = _rev(child_id)
        entry = rev.library.get(key)
        if entry is None:
            raise HTTPException(404)
        path = rev.library.path_of(entry)
        if entry.get("kind") == "texte":
            return PlainTextResponse(path.read_text(encoding="utf-8"))
        if entry.get("kind") in ("image", "photo"):
            media = {".jpg": "image/jpeg", ".png": "image/png", ".gif": "image/gif", ".webp": "image/webp"}
            return FileResponse(path, media_type=media.get(path.suffix.lower(), "application/octet-stream"))
        return FileResponse(path, media_type="application/pdf", filename=entry["name"])

    @app.get("/revision/{child_id}/fiche", response_class=HTMLResponse)
    def revision_fiche(request: Request, child_id: str, key: str):
        """Fiche de préparation d'une interro, à lire ou à imprimer."""
        rev = _rev(child_id)
        fiche = rev.fiche(key) if rev.child.fiches else None
        if fiche is None:
            raise HTTPException(404, "Fiche pas encore préparée")
        test = _find_test(child_id, key) or {}
        return TEMPLATES.TemplateResponse(request, "fiche.html", {
            "f": fiche, "child": rev.child, "test": test, "key": key, "colors": revision.FICHE_COLORS, "soft": revision.FICHE_SOFT,
        })

    def _training_or_404(child_id: str, key: str):
        rev = _rev(child_id)
        data = rev.training(key) if rev.child.entrainement else None
        if data is None:
            raise HTTPException(404, "Entraînement pas encore préparé")
        test = _find_test(child_id, key) or {"key": key, **{
            k: data.get(k) for k in ("subject", "date")}}
        return rev, data, test

    def _training_page(request, rev, data, test, ex=None, result=None, reveal=False, error=None, answers=None,
                       notice=None):
        return TEMPLATES.TemplateResponse(request, "training.html", {
            "child": rev.child, "test": test, "key": test["key"], "summary": _training_summary(data),
            "ex": training_mod.BY_ID.get(ex) if ex else None,
            "items": training_mod.public(data, ex) if ex else None,
            "full": data.get(ex) if (ex and reveal) else None,
            "result": result, "reveal": reveal, "error": error, "answers": answers or [], "notice": notice,
            "parent_code_set": parent_code.is_set(), "subject": daily.pretty_subject(test.get("subject") or ""),
        })

    @app.get("/revision/{child_id}/entrainement", response_class=HTMLResponse)
    def training_page(request: Request, child_id: str, key: str, ex: str | None = None):
        """Mode S'entraîner : les 4 niveaux, ou un exercice sans les réponses."""
        rev, data, test = _training_or_404(child_id, key)
        if ex is not None and ex not in training_mod.BY_ID:
            raise HTTPException(404, "Exercice inconnu")
        return _training_page(request, rev, data, test, ex=ex)

    @app.post("/revision/{child_id}/entrainement", response_class=HTMLResponse)
    async def training_submit(request: Request, child_id: str, key: str, ex: str):
        """Validation par l'élève : correction et note sur 10 ou 20."""
        rev, data, test = _training_or_404(child_id, key)
        if ex not in training_mod.BY_ID:
            raise HTTPException(404, "Exercice inconnu")
        form = await request.form()
        n = len(data.get(ex) or [])
        answers = [str(form.get(f"r{i}", "")) for i in range(n)]
        try:
            with TRACKER.task(f"Correction · {training_mod.BY_ID[ex]['title']} ({rev.child.display_name})"):
                result = await run_in_threadpool(rev.grade, key, ex, answers)
        except Exception as exc:
            log.warning("Correction impossible : %s", exc)
            return _training_page(request, rev, data, test, ex=ex, answers=answers,
                                  error=f"La correction n'a pas pu être faite ({exc}). Tes réponses sont gardées : réessaie.")
        return _training_page(request, rev, rev.training(key), test, ex=ex, result=result, answers=answers)

    @app.post("/revision/{child_id}/entrainement/reponses", response_class=HTMLResponse)
    async def training_answers(request: Request, child_id: str, key: str, ex: str):
        """Réponses visibles avec l'exercice, avec le code parent."""
        rev, data, test = _training_or_404(child_id, key)
        if ex not in training_mod.BY_ID:
            raise HTTPException(404, "Exercice inconnu")
        code = str((await request.form()).get("code", ""))
        if not parent_code.check(code):
            return _training_page(request, rev, data, test, ex=ex, error="Code parent incorrect.")
        return _training_page(request, rev, data, test, ex=ex, reveal=True)

    @app.post("/revision/{child_id}/entrainement/effacer", response_class=HTMLResponse)
    async def training_clear(request: Request, child_id: str, key: str):
        """Efface toutes les notes d'entraînement de cette interro, avec le code parent."""
        rev, data, test = _training_or_404(child_id, key)
        code = str((await request.form()).get("code", ""))
        if not parent_code.check(code):
            return _training_page(request, rev, data, test, error="Code parent incorrect : résultats non effacés.")
        n = rev.clear_attempts(key)
        return _training_page(request, rev, rev.training(key), test,
                              notice=f"{n} résultat{'s' if n > 1 else ''} effacé{'s' if n > 1 else ''}.")

    @app.post("/api/parent-code")
    def set_parent_code(body: dict = Body(...)):
        """Code parent (4 à 8 chiffres) ; pour le changer, il faut l'ancien."""
        try:
            parent_code.set(str(body.get("code", "")), str(body.get("old", "")))
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        return {"ok": True}

    @app.post("/revision/{child_id}/photo")
    async def revision_photo(child_id: str, key: str, photos: list[UploadFile], back: str = ""):
        """Photos d'un cours prises au téléphone, ajoutées à la préparation d'une interro."""
        rev = _rev(child_id)
        test = _find_test(child_id, key)
        if test is None:
            raise HTTPException(404, "Interro inconnue")
        added = 0
        for upload in photos:
            content = await upload.read()
            if not content:
                continue
            try:
                rev.add_photo(test, Path(upload.filename or "").stem, content)
                added += 1
            except ValueError as exc:
                raise HTTPException(400, str(exc))

        def job():
            def work():
                rev.summarize_pending()
                rev.prepare(test)
            try:
                rev.run_locked(f"Photos du cours ({rev.child.display_name})", work)
            except Exception:
                log.exception("Préparation impossible après l'ajout de photos pour %s", key)

        if added:
            service.run(job, background=background)
        target = back if back.startswith("/") and not back.startswith("//") else f"/revision/{child_id}"
        return RedirectResponse(target, status_code=303)

    @app.post("/revision/{child_id}/process")
    def revision_process(child_id: str):
        rev = _rev(child_id)
        service.process_revisions(rev.child, service.store.snapshot()["children"].get(child_id) or {}, background)
        return RedirectResponse(f"/revision/{child_id}", status_code=303)

    @app.post("/revision/{child_id}/questions")
    async def revision_questions(request: Request, child_id: str, key: str, back: str = ""):
        """Préparer ou refaire la fiche et/ou les exercices d'une interro, avec une consigne ponctuelle facultative."""
        rev = _rev(child_id)
        test = _find_test(child_id, key)
        if test is None:
            raise HTTPException(404, "Interro inconnue")
        form = await request.form()
        consigne = str(form.get("consigne") or "").strip()[:2000]
        what = str(form.get("quoi") or "tout")
        if what not in ("tout", "fiche", "exercices"):
            raise HTTPException(400, "Choix inconnu")

        def job():
            try:
                rev.run_locked(f"Préparer maintenant ({rev.child.display_name})",
                               lambda: rev.prepare(test, consigne, what))
            except Exception:
                log.exception("Questions impossibles pour %s", key)

        service.run(job, background=background)
        target = back if back.startswith("/") and not back.startswith("//") else f"/revision/{child_id}"
        return RedirectResponse(target, status_code=303)

    @app.get("/api/data")
    def data():
        return service.store.snapshot()

    @app.get("/summary", response_class=PlainTextResponse)
    def summary_preview():
        return service.summary_text()

    @app.post("/summary/send")
    def summary_send():
        return {"sent": service.daily_summary()}

    @app.get("/health")
    def health():
        return {"ok": True}

    return app


SMALL_WORDS = {"de", "du", "des", "la", "le", "les", "et", "d", "l", "à", "au", "aux", "en"}


def _pretty_name(text: str | None) -> str | None:
    """« COLLEGE LE PLAN MENU » -> « Collège Le Plan Menu » (Pronote écrit souvent en majuscules)."""
    if not text or not text.isupper():
        return text
    words = []
    for i, word in enumerate(text.lower().split()):
        word = {"college": "collège", "lycee": "lycée"}.get(word, word)
        words.append(word if i and word in SMALL_WORDS else word[:1].upper() + word[1:])
    return " ".join(words)


def _week_days(today: dt.date) -> list[dict]:
    days = []
    for i in range(7):
        d = today + dt.timedelta(days=i)
        if d.weekday() < 5 or i == 0:
            days.append({"iso": d.isoformat(), "label": f"{JOURS[d.weekday()].capitalize()} {d.day:02d}/{d.month:02d}"})
    return days


MOIS = ["janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août",
        "septembre", "octobre", "novembre", "décembre"]


def _fr_long_date(day: dt.date) -> str:
    return f"{JOURS[day.weekday()]} {day.day} {MOIS[day.month - 1]} {day.year}"


def _now_iso(tz) -> str:
    return dt.datetime.now(tz).isoformat(timespec="seconds")


def app_factory() -> FastAPI:  # pour uvicorn --factory
    return create_app()
