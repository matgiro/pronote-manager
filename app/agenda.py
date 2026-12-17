"""Famille, Google Agenda et messages marqués comme lus.

Google Agenda : l'appli n'a pas de compte Google. Elle envoie l'événement à un petit
script Google Apps Script que le parent colle dans SON compte (script.google.com) et
publie en « application Web ». Le script crée l'événement dans son agenda, ajoute les
rappels (1 semaine et 1 jour avant) et invite les membres de la famille.
Pas de projet Google Cloud ni de jeton qui expire.
"""

from __future__ import annotations

import datetime as dt
import json
import re
import secrets
import threading
import unicodedata
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import requests

REMINDERS = [{"minutes": 7 * 24 * 60, "label": "1 semaine avant"}, {"minutes": 24 * 60, "label": "1 jour avant"}]
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class AgendaError(Exception):
    pass


# ---------------------------------------------------------------- stockage


class JsonFile:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.Lock()

    def load(self) -> dict[str, Any]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def update(self, fn) -> dict[str, Any]:
        with self._lock:
            data = self.load()
            fn(data)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
            tmp.replace(self.path)
            return data


class ReadMarks:
    """Éléments marqués comme lus dans l'appli, par enfant (observations, messages)."""

    def __init__(self, path: Path):
        self.file = JsonFile(path)

    def get(self, child_id: str) -> set[str]:
        return set(self.file.load().get(child_id, []))

    def add(self, child_id: str, key: str) -> None:
        self.file.update(lambda d: d.__setitem__(child_id, sorted(set(d.get(child_id, [])) | {key})))

    def remove(self, child_id: str, key: str) -> None:
        self.file.update(lambda d: d.__setitem__(child_id, sorted(set(d.get(child_id, [])) - {key})))


class Family:
    """Membres de la famille (prénom + e-mail) et lien vers le script Google Agenda."""

    def __init__(self, data_dir: Path):
        self.file = JsonFile(Path(data_dir) / "famille.json")

    def members(self) -> list[dict[str, str]]:
        return list(self.file.load().get("members") or [])

    def save_members(self, items: list[dict[str, Any]]) -> list[dict[str, str]]:
        members = []
        for item in items:
            name = str(item.get("name") or "").strip()
            email = str(item.get("email") or "").strip()
            if not name and not email:
                continue
            if not EMAIL_RE.match(email):
                raise ValueError(f"Adresse e-mail invalide pour {name or 'un membre'} : {email or '(vide)'}")
            members.append({"name": name or email.split("@")[0], "email": email,
                            "invite": bool(item.get("invite", True))})
        self.file.update(lambda d: d.__setitem__("members", members))
        return members

    def agenda(self) -> dict[str, str]:
        """Réglages du script ; le code secret est créé au premier appel."""
        cfg = self.file.load().get("agenda") or {}
        if not cfg.get("secret"):
            secret = secrets.token_urlsafe(18)
            self.file.update(lambda d: d.setdefault("agenda", {}).setdefault("secret", secret))
            cfg = self.file.load().get("agenda") or {}
        return cfg

    def save_agenda(self, url: str) -> dict[str, str]:
        url = (url or "").strip()
        if url and not re.match(r"^https://script\.google(usercontent)?\.com/", url):
            raise ValueError("L'adresse doit être celle de l'application Web du script (https://script.google.com/macros/s/…/exec)")
        self.agenda()
        self.file.update(lambda d: d.setdefault("agenda", {}).__setitem__("url", url))
        return self.agenda()

    def events(self) -> dict[str, Any]:
        return self.file.load().get("events") or {}

    def remember_event(self, ref: str, event: dict[str, Any]) -> None:
        self.file.update(lambda d: d.setdefault("events", {}).__setitem__(ref, event))


# ---------------------------------------------------------------- script Google


SCRIPT = r"""// Pronote → Google Agenda. À coller dans https://script.google.com (nouveau projet).
const SECRET = "%(secret)s";

function doPost(e) {
  try {
    const req = JSON.parse(e.postData.contents);
    if (req.secret !== SECRET) return reply({ ok: false, error: "Code secret incorrect" });
    const cal = CalendarApp.getDefaultCalendar();
    if (req.action === "ping") return reply({ ok: true, calendar: cal.getName() });
    const guests = req.guests || [];
    const opts = { description: req.description || "", guests: guests.join(","), sendInvites: guests.length > 0 };
    let ev;
    if (req.all_day) {
      const p = req.start.split("-").map(Number);
      ev = cal.createAllDayEvent(req.title, new Date(p[0], p[1] - 1, p[2]), opts);
    } else {
      ev = cal.createEvent(req.title, new Date(req.start), new Date(req.end), opts);
    }
    ev.removeAllReminders();
    (req.reminders || []).forEach(function (m) { ev.addPopupReminder(m); });
    return reply({ ok: true, id: ev.getId() });
  } catch (err) {
    return reply({ ok: false, error: String(err) });
  }
}

function doGet() { return reply({ ok: true, hello: "Pronote → Google Agenda" }); }

function reply(obj) {
  return ContentService.createTextOutput(JSON.stringify(obj)).setMimeType(ContentService.MimeType.JSON);
}
"""


def script_code(secret: str) -> str:
    return SCRIPT % {"secret": secret}


def _call(cfg: dict[str, str], payload: dict[str, Any], timeout: int = 40) -> dict[str, Any]:
    url = cfg.get("url")
    if not url:
        raise AgendaError("Google Agenda n'est pas encore relié : voir ⚙ Réglages > Google Agenda.")
    try:
        # Apps Script répond par une redirection vers script.googleusercontent.com, suivie en GET.
        res = requests.post(url, data=json.dumps({**payload, "secret": cfg.get("secret")}),
                            headers={"Content-Type": "text/plain;charset=utf-8"}, timeout=timeout)
    except requests.RequestException as exc:
        raise AgendaError(f"Script Google injoignable : {exc}") from None
    try:
        data = res.json()
    except ValueError:
        hint = " (le script est-il publié avec l'accès « Tout le monde » ?)" if "accounts.google" in res.url or res.status_code in (401, 403) else ""
        raise AgendaError(f"Réponse inattendue du script Google, code {res.status_code}{hint}") from None
    if not data.get("ok"):
        raise AgendaError(data.get("error") or "Le script Google a refusé la demande")
    return data


def ping(cfg: dict[str, str]) -> str:
    return _call(cfg, {"action": "ping"}).get("calendar") or "agenda principal"


def create_event(cfg: dict[str, str], event: dict[str, Any]) -> dict[str, Any]:
    return _call(cfg, {"action": "create", **event})


def build_event(form: dict[str, Any], tz, members: list[dict[str, str]]) -> dict[str, Any]:
    """Événement à envoyer au script, à partir du formulaire."""
    title = str(form.get("title") or "").strip()
    if not title:
        raise ValueError("Le titre est obligatoire")
    try:
        day = dt.date.fromisoformat(str(form.get("date") or ""))
    except ValueError:
        raise ValueError("Date invalide") from None
    time = str(form.get("time") or "").strip()
    emails = {m["email"] for m in members}
    guests = [e for e in form.get("guests") or [] if e in emails]
    reminders = [int(m) for m in form.get("reminders") or [] if str(m).isdigit()]
    labels = {r["minutes"]: r["label"] for r in REMINDERS}
    event: dict[str, Any] = {"title": title, "description": str(form.get("description") or ""),
                             "guests": guests, "reminders": reminders, "date": day.isoformat(),
                             "reminder_labels": [labels.get(m, f"{m} min avant") for m in reminders]}
    if time:
        try:
            hour, minute = (int(x) for x in time.split(":")[:2])
        except ValueError:
            raise ValueError("Heure invalide") from None
        start = dt.datetime(day.year, day.month, day.day, hour, minute, tzinfo=tz)
        minutes = int(form.get("duration") or 60)
        end = start + dt.timedelta(minutes=max(15, minutes))
        event.update(all_day=False, start=start.isoformat(), end=end.isoformat(), time=time)
    else:
        event.update(all_day=True, start=day.isoformat())
    return event


def google_link(event: dict[str, Any]) -> str:
    """Lien « ajouter à Google Agenda » (sans rappels) quand le script n'est pas relié."""
    if event.get("all_day"):
        day = dt.date.fromisoformat(event["start"])
        dates = f"{day:%Y%m%d}/{day + dt.timedelta(days=1):%Y%m%d}"
    else:
        fmt = lambda s: dt.datetime.fromisoformat(s).astimezone(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        dates = f"{fmt(event['start'])}/{fmt(event['end'])}"
    params = {"action": "TEMPLATE", "text": event["title"], "dates": dates, "details": event.get("description", "")}
    if event.get("guests"):
        params["add"] = ",".join(event["guests"])
    return "https://calendar.google.com/calendar/render?" + urlencode(params)


# ---------------------------------------------------------------- dates dans un message

MONTHS = {"janvier": 1, "fevrier": 2, "mars": 3, "avril": 4, "mai": 5, "juin": 6, "juillet": 7,
          "aout": 8, "septembre": 9, "octobre": 10, "novembre": 11, "decembre": 12}
DAYS = "lundi|mardi|mercredi|jeudi|vendredi|samedi|dimanche"
DEADLINE_WORDS = ("avant", "au plus tard", "jusqu'au", "jusqu’au", "date limite", "retour", "rendre", "rendu",
                  "reponse", "repondre", "inscri", "coupon", "dernier delai", "limite", "remettre", "renvoyer")

_TEXT_DATE = re.compile(rf"(?:\b(?:{DAYS})\s+)?\b(1er|\d{{1,2}})\s+({'|'.join(MONTHS)})(?:\s+(\d{{4}}))?", re.I)
_NUM_DATE = re.compile(r"\b(\d{1,2})[/.](\d{1,2})(?:[/.](\d{2,4}))?\b")
_TIME = re.compile(r"^\s*(?:,|à|a|de|dès|des|vers)?\s*(\d{1,2})\s*[hH:]\s*(\d{2})?")


def _plain(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", text) if unicodedata.category(c) != "Mn")


def find_dates(text: str, today: dt.date) -> list[dict[str, Any]]:
    """Dates à venir citées dans un message, avec l'heure si elle suit, et un indice
    « réponse attendue » quand un mot comme « avant », « retour », « coupon » les précède."""
    plain = _plain(text or "")
    low = plain.lower()
    found: dict[str, dict[str, Any]] = {}
    matches = [(m, MONTHS[m.group(2).lower()], m.group(1), m.group(3)) for m in _TEXT_DATE.finditer(low)]
    matches += [(m, int(m.group(2)), m.group(1), m.group(3)) for m in _NUM_DATE.finditer(low)]
    for m, month, day_s, year_s in matches:
        try:
            day = 1 if day_s == "1er" else int(day_s)
            if year_s:
                year = int(year_s) + (2000 if len(year_s) == 2 else 0)
                when = dt.date(year, month, day)
            else:
                when = dt.date(today.year, month, day)
                if when < today - dt.timedelta(days=60):
                    when = dt.date(today.year + 1, month, day)
        except ValueError:
            continue
        if when < today or when > today + dt.timedelta(days=400):
            continue
        before = low[max(0, m.start() - 45):m.start()]
        deadline = any(w in before for w in DEADLINE_WORDS)
        tm = _TIME.match(low[m.end():m.end() + 16])
        time = f"{int(tm.group(1)):02d}:{tm.group(2) or '00'}" if tm and int(tm.group(1)) < 24 else ""
        start = max(0, m.start() - 70)
        src = text if len(text) == len(plain) else plain
        snippet = (("…" if start else "") + src[start:m.end() + 50].replace("\n", " ").strip() + "…")
        key = when.isoformat()
        prev = found.get(key)
        if prev is None or (deadline and not prev["deadline"]) or (time and not prev["time"]):
            found[key] = {"date": key, "time": time or (prev or {}).get("time", ""),
                          "deadline": deadline or bool(prev and prev["deadline"]), "snippet": snippet}
    return sorted(found.values(), key=lambda d: (not d["deadline"], d["date"]))
