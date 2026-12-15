"""Récupération des données Pronote pour un enfant, via pronotepy.

Le résultat est un dictionnaire simple (sérialisable en JSON) pour que le
tableau de bord et le résumé quotidien n'aient pas à connaître pronotepy.
"""

from __future__ import annotations

import datetime as dt
import logging
from typing import Any, Callable

import pronotepy
from pronotepy import ent as ent_module

from .config import Child, Settings

log = logging.getLogger(__name__)

ClientFactory = Callable[[Child], Any]


def make_client(child: Child) -> pronotepy.ParentClient:
    """Connexion parent à Pronote, via l'ENT si configuré."""
    ent_fn = None
    if child.ent:
        ent_fn = getattr(ent_module, child.ent, None)
        if ent_fn is None:
            raise RuntimeError(f"ENT inconnu dans pronotepy : {child.ent}")
    client = pronotepy.ParentClient(
        child.pronote_url, username=child.username, password=child.password, ent=ent_fn
    )
    if not client.logged_in:
        raise RuntimeError("Connexion Pronote refusée")
    if child.child_name:
        client.set_child(child.child_name)
    return client


def _subject(obj: Any) -> str:
    subject = getattr(obj, "subject", None)
    return getattr(subject, "name", None) or "—"


def _to_float(value: Any) -> float | None:
    try:
        return float(str(value).replace(",", "."))
    except (TypeError, ValueError):
        return None


def fetch_child(
    child: Child,
    settings: Settings,
    today: dt.date | None = None,
    client_factory: ClientFactory = make_client,
    course_library: Any = None,
) -> dict[str, Any]:
    today = today or dt.date.today()
    client = client_factory(child)

    # Devoirs : d'aujourd'hui à today + homework_days
    homework = [
        {
            "date": hw.date.isoformat(),
            "subject": _subject(hw),
            "description": (hw.description or "").strip(),
            "done": bool(hw.done),
        }
        for hw in client.homework(today, today + dt.timedelta(days=settings.homework_days))
    ]
    homework.sort(key=lambda h: (h["date"], h["subject"]))

    # Notes récentes, toutes périodes confondues (dédoublonnées par id)
    since = today - dt.timedelta(days=settings.grades_days)
    seen: set[str] = set()
    grades = []
    for period in client.periods:
        try:
            period_grades = period.grades
        except Exception as exc:  # certaines périodes ne sont pas consultables
            log.debug("Période %s ignorée : %s", getattr(period, "name", "?"), exc)
            continue
        for g in period_grades:
            if g.id in seen or g.date < since:
                continue
            seen.add(g.id)
            grades.append(
                {
                    "date": g.date.isoformat(),
                    "subject": _subject(g),
                    "grade": str(g.grade),
                    "out_of": str(g.out_of),
                    "class_average": str(g.average) if g.average else None,
                    "coefficient": str(g.coefficient) if g.coefficient else None,
                    "comment": g.comment or None,
                    "value_20": _normalise(g.grade, g.out_of),
                }
            )
    grades.sort(key=lambda g: g["date"], reverse=True)

    # Emploi du temps : aujourd'hui et les 6 jours suivants
    lessons = []
    for lesson in client.lessons(today, today + dt.timedelta(days=6)):
        lessons.append(
            {
                "day": lesson.start.date().isoformat(),
                "start": lesson.start.isoformat(),
                "end": lesson.end.isoformat(),
                "subject": _subject(lesson),
                "teacher": lesson.teacher_name,
                "room": lesson.classroom,
                "canceled": bool(lesson.canceled),
                "status": lesson.status,
                "num": getattr(lesson, "num", 0) or 0,
            }
        )
    lessons = _dedupe_lessons(lessons)

    try:
        unread = sum(d.unread for d in client.discussions(only_unread=True))
    except Exception as exc:
        log.debug("Messagerie indisponible : %s", exc)
        unread = None

    extra: dict[str, Any] = {}
    if child.revision:
        from . import revision

        try:
            extra["tests"] = revision.find_tests(client, today, settings.tests_days)
        except Exception as exc:
            log.warning("Interros non récupérées pour %s : %s", child.id, exc)
            extra["tests"] = []
        if course_library is not None:
            try:
                extra["new_courses"] = revision.harvest_courses(
                    client, course_library, today, settings.courses_days
                )
            except Exception as exc:
                log.warning("Cours PDF non récupérés pour %s : %s", child.id, exc)

    return {
        **extra,
        "id": child.id,
        "display_name": child.display_name,
        "homework": homework,
        "grades": grades,
        "lessons": lessons,
        "unread_messages": unread,
    }


def _normalise(grade: Any, out_of: Any) -> float | None:
    g, o = _to_float(grade), _to_float(out_of)
    if g is None or not o:
        return None
    return round(g * 20 / o, 2)


def _dedupe_lessons(lessons: list[dict]) -> list[dict]:
    """Pronote peut renvoyer plusieurs cours sur un même créneau : on garde
    celui au `num` le plus élevé (celui qu'affiche Pronote)."""
    best: dict[str, dict] = {}
    for lesson in lessons:
        key = lesson["start"]
        if key not in best or lesson["num"] > best[key]["num"]:
            best[key] = lesson
    return sorted(best.values(), key=lambda l: l["start"])
