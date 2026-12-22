"""Vacances scolaires : calendrier officiel par zone et programme de la semaine de la rentrée.

Sources : education.gouv.fr (2026-2027) et arrêté publié au Journal officiel (2027-2028).
Chaque période va du premier jour sans cours au jour de la reprise (exclu). À compléter
quand le calendrier 2028-2029 sera publié : sans date, l'appli se comporte comme hors vacances.
"""

from __future__ import annotations

import datetime as dt
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import Child, Settings

ZONES = ("A", "B", "C")
D = dt.date


@dataclass(frozen=True)
class Holiday:
    name: str       # « vacances de Noël »
    start: dt.date  # premier jour sans cours
    back: dt.date   # jour de la reprise
    bridge: bool = False  # simple pont : pas de programme de révision

    @property
    def week_end(self) -> dt.date:
        """Dimanche de la semaine de la rentrée."""
        return self.back + dt.timedelta(days=6 - self.back.weekday())


def _common(zone_periods: list[Holiday]) -> list[Holiday]:
    common = [
        Holiday("vacances d'été", D(2026, 7, 4), D(2026, 9, 1)),
        Holiday("vacances de la Toussaint", D(2026, 10, 17), D(2026, 11, 2)),
        Holiday("vacances de Noël", D(2026, 12, 19), D(2027, 1, 4)),
        Holiday("pont de l'Ascension", D(2027, 5, 6), D(2027, 5, 10), bridge=True),
        Holiday("vacances d'été", D(2027, 7, 3), D(2027, 9, 2)),
        Holiday("vacances de la Toussaint", D(2027, 10, 23), D(2027, 11, 8)),
        Holiday("vacances de Noël", D(2027, 12, 18), D(2028, 1, 3)),
        Holiday("pont de l'Ascension", D(2028, 5, 25), D(2028, 5, 29), bridge=True),
    ]
    return sorted(common + zone_periods, key=lambda h: h.start)


CALENDAR: dict[str, list[Holiday]] = {
    "A": _common([
        Holiday("vacances d'hiver", D(2027, 2, 13), D(2027, 3, 1)),
        Holiday("vacances de printemps", D(2027, 4, 10), D(2027, 4, 26)),
        Holiday("vacances d'hiver", D(2028, 2, 19), D(2028, 3, 6)),
        Holiday("vacances de printemps", D(2028, 4, 22), D(2028, 5, 9)),
    ]),
    "B": _common([
        Holiday("vacances d'hiver", D(2027, 2, 20), D(2027, 3, 8)),
        Holiday("vacances de printemps", D(2027, 4, 17), D(2027, 5, 3)),
        Holiday("vacances d'hiver", D(2028, 2, 5), D(2028, 2, 21)),
        Holiday("vacances de printemps", D(2028, 4, 8), D(2028, 4, 24)),
    ]),
    "C": _common([
        Holiday("vacances d'hiver", D(2027, 2, 6), D(2027, 2, 22)),
        Holiday("vacances de printemps", D(2027, 4, 3), D(2027, 4, 19)),
        Holiday("vacances d'hiver", D(2028, 2, 12), D(2028, 2, 28)),
        Holiday("vacances de printemps", D(2028, 4, 15), D(2028, 5, 2)),
    ]),
}

# Départements de chaque zone (académies) : le numéro d'établissement en début d'adresse
# Pronote (0380092u.index-education.net) commence par celui du département.
_DEPARTMENTS = {
    "A": "01 03 07 15 16 17 19 21 23 24 25 26 33 38 39 40 42 43 47 58 63 64 69 70 71 73 74 79 86 87 89 90",
    "B": "02 04 05 06 08 10 13 14 18 22 27 28 29 35 36 37 41 44 45 49 50 51 52 53 54 55 56 57 59 60 61 62 "
         "67 68 72 76 80 83 84 85 88",
    "C": "09 11 12 30 31 32 34 46 48 65 66 75 77 78 81 82 91 92 93 94 95",
}
DEPARTMENT_ZONE = {d: zone for zone, deps in _DEPARTMENTS.items() for d in deps.split()}


def detect_zone(pronote_url: str) -> str:
    """Zone d'après l'adresse Pronote, « » si elle ne contient pas de numéro d'établissement connu."""
    match = re.match(r"https?://(\d{3})\d{4}[a-z]\.", (pronote_url or "").strip().lower())
    return DEPARTMENT_ZONE.get(match.group(1)[1:], "") if match and match.group(1)[0] == "0" else ""


CHOICES = ("auto", *ZONES, "aucune")


def zone_for(child: Child, settings: Settings) -> str:
    """Zone de l'enfant : celle choisie dans ⚙ Réglages, sinon celle de son établissement."""
    choice = getattr(settings, "zone", "auto")
    if choice in ZONES:
        return choice
    return "" if choice == "aucune" else detect_zone(child.pronote_url)


class ZoneStore:
    """Choix de la zone fait dans ⚙ Réglages (remplace celui de config.yaml)."""

    def __init__(self, data_dir: Path):
        self.path = Path(data_dir) / "vacances.json"

    def apply(self, settings: Settings) -> None:
        try:
            zone = json.loads(self.path.read_text(encoding="utf-8")).get("zone")
        except (OSError, ValueError, AttributeError):
            return
        if zone in CHOICES:
            settings.zone = zone

    def save(self, settings: Settings, zone: str) -> None:
        if zone not in CHOICES:
            raise ValueError("Zone inconnue : choisis A, B, C, automatique ou aucune")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps({"zone": zone}), encoding="utf-8")
        settings.zone = zone


# ---------- Où en est-on dans l'année ? ----------

def off_period(zone: str, day: dt.date) -> Holiday | None:
    """Vacances ou pont qui contient ce jour."""
    return next((h for h in CALENDAR.get(zone, []) if h.start <= day < h.back), None)


def current(zone: str, today: dt.date) -> Holiday | None:
    """Vacances en cours (sans les ponts)."""
    holiday = off_period(zone, today)
    return holiday if holiday and not holiday.bridge else None


def upcoming(zone: str, today: dt.date) -> Holiday | None:
    """Prochaines vacances (sans les ponts)."""
    return next((h for h in CALENDAR.get(zone, []) if h.start > today and not h.bridge), None)


def previous_back(zone: str, holiday: Holiday) -> dt.date | None:
    """Reprise précédente : les révisions portent sur les cours vus depuis cette date."""
    backs = [h.back for h in CALENDAR.get(zone, []) if h.back <= holiday.start and not h.bridge]
    return max(backs, default=None)


def next_school_day(zone: str, today: dt.date) -> dt.date:
    """Prochain jour de cours : ni week-end, ni vacances, ni pont."""
    day = today + dt.timedelta(days=1)
    while True:
        holiday = off_period(zone, day)
        if holiday:
            day = holiday.back
        elif day.weekday() >= 5:
            day += dt.timedelta(days=1)
        else:
            return day


def return_week(zone: str, today: dt.date) -> tuple[dt.date, dt.date] | None:
    """(reprise, dimanche) de la semaine de la rentrée quand le prochain jour de cours est
    après des vacances ou un pont : pendant la coupure, et dès la veille au soir."""
    day = next_school_day(zone, today)
    holiday = off_period(zone, day - dt.timedelta(days=1))
    return (holiday.back, holiday.week_end) if holiday else None


# ---------- Révisions de toutes les matières ----------

# Créneaux de l'emploi du temps qui ne se révisent pas
_NOT_A_SUBJECT = re.compile(r"vie de classe|permanence|\betude\b|devoirs faits|dejeuner|cantine|"
                            r"physique (et )?sport|^e ?p ?s\b|association sportive|conseil|heure de vie")


def subject_key(subject: str) -> str:
    from .daily import pretty_subject
    from .revision import norm_subject

    return norm_subject(pretty_subject(subject))


def subjects(data: dict[str, Any], files: list[dict]) -> dict[str, str]:
    """Matières de l'enfant (clé -> nom Pronote) : cours récupérés, emploi du temps,
    devoirs, interros et notes récentes. Le nom utilisé par les cours est préféré."""
    found: dict[str, str] = {}
    names = [f.get("subject") for f in files]
    for key in ("lessons", "homework", "tests", "grades"):
        names += [item.get("subject") for item in data.get(key) or []]
    for name in names:
        key = subject_key(name or "")
        if key and key != "divers" and not _NOT_A_SUBJECT.search(key):
            found.setdefault(key, name)
    return dict(sorted(found.items()))


def program(data: dict[str, Any], holiday: Holiday, since: dt.date | None, files: list[dict]) -> list[dict]:
    """Une révision par matière. Si une interro tombe la semaine de la rentrée, c'est elle
    qu'on prépare ; sinon « test » décrit une révision générale des cours depuis `since`."""
    back, end = holiday.back.isoformat(), holiday.week_end.isoformat()
    since_iso = since.isoformat() if since else ""
    out = []
    for key, name in subjects(data, files).items():
        tests = sorted((t for t in data.get("tests") or []
                        if back <= t["date"] <= end and subject_key(t["subject"]) == key), key=lambda t: t["date"])
        courses = sorted((f for f in files if subject_key(f["subject"]) == key and f["date"] >= since_iso
                          and f.get("kind") != "photo"), key=lambda f: f["date"], reverse=True)
        first = next((l["start"] for l in data.get("lessons") or []
                      if back <= l["day"] <= end and not l["canceled"] and subject_key(l["subject"]) == key), None)
        test = tests[0] if tests else {
            "key": f"{back}|vacances|{key}", "date": back, "subject": name, "holiday": holiday.name,
            "since": since_iso, "sources": [],
            "description": (f"Ce n'est pas une interrogation précise : c'est la révision des {holiday.name}, "
                            "avant la reprise des cours. Reprends l'essentiel de tous les cours fournis."),
        }
        out.append({"key": test["key"], "subject": name, "test": test, "exam": tests[0] if tests else None,
                    "files": courses, "first_lesson": first})
    # Dans l'ordre du premier cours de la rentrée ; à la fin, les matières sans cours cette semaine-là
    for r in out:
        r["day"] = (r["first_lesson"] or (r["exam"] or {}).get("date") or "")[:10]
    out.sort(key=lambda r: (r["day"] or "9", r["first_lesson"] or "9", subject_key(r["subject"])))
    return out
