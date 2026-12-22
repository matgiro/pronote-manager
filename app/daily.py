"""Vue « du jour » d'un enfant : messages reçus, interros à venir, horaires du lendemain."""

from __future__ import annotations

import datetime as dt
from typing import Any

from . import vacances
from .summary import JOURS, format_day


def stable_key(prefix: str, *parts: Any) -> str:
    """Clé qui ne change pas d'une connexion à l'autre : les identifiants Pronote (« N »)
    changent à chaque session, donc on se sert du contenu (date, titre, auteur…)."""
    import hashlib

    text = "\x1f".join(" ".join(str(p or "").split()) for p in parts)
    return f"{prefix}:{hashlib.sha1(text.encode('utf-8')).hexdigest()[:16]}"


def received_messages(data: dict[str, Any], since: dt.date | None = None) -> list[dict[str, Any]]:
    """Informations Pronote et messages reçus dans la messagerie (pas ceux du parent),
    du plus récent au plus ancien."""
    since_iso = since.isoformat() if since else ""
    messages: list[dict[str, Any]] = []
    for info in data.get("informations") or []:
        if info["date"] >= since_iso:
            messages.append({
                "kind": "info", "id": info["id"], "key": stable_key("i", info["date"], info["title"], info["author"]), "title": info["title"], "author": info["author"],
                "category": info.get("category") or "Information", "date": info["date"],
                "unread": not info.get("read", True), "content": info.get("content", ""),
                "attachments": info.get("attachments") or [], "survey": info.get("survey", False),
            })
    for disc in data.get("discussions") or []:
        for m in disc.get("messages", []):
            if m["author"] == "Moi" or m["date"] < since_iso:
                continue
            messages.append({
                "kind": "discussion", "id": disc["id"], "key": stable_key("d", disc["subject"], m["date"][:16], m["author"]), "title": disc["subject"], "author": m["author"],
                "category": "Messagerie", "date": m["date"], "unread": bool(disc.get("unread")),
                "content": m.get("content", ""), "attachments": [], "survey": False,
            })
    messages.sort(key=lambda m: m["date"], reverse=True)
    return messages


def mark_read(messages: list[dict[str, Any]], read_keys: set[str]) -> list[dict[str, Any]]:
    """Ajoute « read » : message marqué comme lu dans l'appli (✓ Lu)."""
    for m in messages:
        m["read"] = m["key"] in read_keys
        if m["read"]:
            m["unread"] = False
    return messages


def day_messages(data: dict[str, Any], day: dt.date) -> list[dict[str, Any]]:
    iso = day.isoformat()
    return [m for m in received_messages(data, day) if m["date"][:10] == iso]


def next_day(data: dict[str, Any], today: dt.date, zone: str = "") -> dict[str, Any]:
    """Horaires du prochain jour d'école (après les vacances de la zone s'il y en a)."""
    return schedule(data, vacances.next_school_day(zone, today))


def schedule(data: dict[str, Any], day: dt.date) -> dict[str, Any]:
    """Horaires d'un jour : premier et dernier cours, cours annulés ou modifiés."""
    iso = day.isoformat()
    lessons = [l for l in data.get("lessons") or [] if l["start"].startswith(iso)]
    active = [l for l in lessons if not l["canceled"]]
    changes = [
        {"time": l["start"][11:16].replace(":", "h"), "subject": l["subject"],
         "status": l.get("status") or "Annulé"}
        for l in lessons if l["canceled"] or l.get("status")
    ]
    return {
        "date": iso,
        "label": format_day(day),
        "start": active[0]["start"][11:16].replace(":", "h") if active else None,
        "end": max(l["end"] for l in active)[11:16].replace(":", "h") if active else None,
        "count": len(active),
        "changes": changes,
    }


def default_views(now: dt.datetime) -> dict[str, str]:
    """Ce qu'affichent les tuiles à l'ouverture : avant 8h, messages de la veille et
    horaires du jour ; à partir de 19h, messages du jour et horaires du lendemain."""
    if now.hour < 8:
        return {"messages": "veille", "horaires": "jour"}
    if now.hour >= 19:
        return {"messages": "jour", "horaires": "demain"}
    return {"messages": "jour", "horaires": "jour"}


def previous_day(today: dt.date) -> dt.date:
    return today - dt.timedelta(days=1)


def upcoming_tests(data: dict[str, Any], today: dt.date, limit: int | None = None) -> list[dict[str, Any]]:
    tests = [t for t in data.get("tests") or [] if t["date"] >= today.isoformat()]
    tests.sort(key=lambda t: (t["date"], t["subject"]))
    out = []
    for t in tests[:limit] if limit else tests:
        day = dt.date.fromisoformat(t["date"])
        delta = (day - today).days
        when = "aujourd'hui" if delta == 0 else "demain" if delta == 1 else format_day(day)
        out.append({**t, "when": when, "soon": delta <= 2})
    return out


# ---------- Résumé Claude des messages du jour ----------

SYSTEM = """Tu aides un parent à suivre ce que l'école envoie à ses enfants via Pronote
(informations de l'établissement, messages des professeurs et de la vie scolaire).
Fais un résumé en français, clair et court, pour un parent pressé qui le lit sur son téléphone.
- Ne parle que de ce qui est écrit dans les messages ; n'invente rien.
- Donne les dates, heures, montants et documents demandés quand ils sont dans les messages.
- Écris du texte simple : titres précédés de « ## », listes précédées de « - », pas de tableau."""

FORMAT = """Format attendu :
## En bref
1 à 3 phrases sur ce qui compte le plus.
## À faire
- une ligne par action pour le parent ou l'enfant (répondre, signer, payer, apporter…), avec l'échéance. Écris « Rien à faire. » s'il n'y a rien.
## Message par message
- « Titre » (auteur) : une phrase."""


def messages_text(messages: list[dict[str, Any]]) -> str:
    blocks = []
    for m in messages:
        head = f"### {m['category']} « {m['title']} » — {m['author']}, {m['date'].replace('T', ' ')}"
        if m.get("attachments"):
            head += f" (pièces jointes : {', '.join(a['name'] for a in m['attachments'])})"
        blocks.append(f"{head}\n{m.get('content') or '(sans texte)'}")
    return "\n\n".join(blocks)


def prompt(child_name: str, messages: list[dict[str, Any]], day_label: str, yesterday: bool = False) -> str:
    when = "hier" if yesterday else "aujourd'hui"
    return (f"Date du jour : {day_label}\nEnfant : {child_name}\n"
            f"Messages Pronote reçus {when} ({len(messages)}) :\n\n"
            f"{messages_text(messages)}\n\n{FORMAT}")


# ---------- Espace enfant ----------

SUBJECT_COLORS = ["#2563eb", "#dc2626", "#9333ea", "#ea580c", "#0891b2", "#16a34a", "#db2777", "#ca8a04",
                  "#4f46e5", "#0d9488", "#b91c1c", "#7c3aed"]
LESSON_TINTS = ["#dbeafe", "#fee2e2", "#f3e8ff", "#ffedd5", "#cffafe", "#dcfce7", "#fce7f3", "#fef9c3",
                "#e0e7ff", "#ccfbf1", "#fee2e2", "#ede9fe"]


def subject_index(subject: str) -> int:
    import hashlib

    key = " ".join((subject or "").lower().split())
    return int(hashlib.md5(key.encode()).hexdigest(), 16) % len(SUBJECT_COLORS)


def pretty_subject(subject: str) -> str:
    """« MATHEMATIQUES > MATHEMATIQUES » -> « Mathématiques »."""
    parts = [p.strip() for p in (subject or "").split(">")]
    name = parts[-1] if parts else ""
    if name.isupper():
        fixes = {"MATHEMATIQUES": "Mathématiques", "FRANCAIS": "Français", "HISTOIRE-GEOGRAPHIE": "Histoire-géographie",
                 "ED.PHYSIQUE & SPORT.": "Éd. physique & sport", "SCIENCES VIE & TERRE": "SVT",
                 "EDUCATION MUSICALE": "Éducation musicale", "PHYSIQUE-CHIMIE": "Physique-chimie"}
        name = fixes.get(name, name[:1] + name[1:].lower())
        name = name.replace(" lv1", " LV1").replace(" lv2", " LV2")
    return name or "—"


def observations(data: dict[str, Any], read_ids: set[str] | None = None) -> list[dict[str, Any]]:
    """Observations, avec « read » vrai si elle est cochée lue dans Pronote ou marquée lue dans l'appli."""
    read_ids = read_ids or set()
    out = []
    for o in data.get("observations") or []:
        key = stable_key("o", o.get("date"), o.get("kind"), o.get("subject"), o.get("text"), o.get("author"))
        out.append({**o, "key": key, "read": bool(o.get("read")) or key in read_ids})
    return out


def recent_observations(data: dict[str, Any], today: dt.date, days: int = 7,
                        read_ids: set[str] | None = None) -> list[dict[str, Any]]:
    """Observations récentes et pas encore lues : la tuile rouge du tableau de bord."""
    since = (today - dt.timedelta(days=days)).isoformat()
    return [o for o in observations(data, read_ids) if o.get("date", "") >= since and not o["read"]]


def homework_groups(data: dict[str, Any], today: dt.date, tests: list[dict]) -> list[dict[str, Any]]:
    """Devoirs à faire regroupés par jour de rendu, puis les devoirs faits."""
    test_keys = {(t["date"], " ".join(t["subject"].lower().split())) for t in tests}
    todo: dict[str, list] = {}
    done = []
    for h in data.get("homework") or []:
        item = {**h, "subject_name": pretty_subject(h["subject"]), "color": SUBJECT_COLORS[subject_index(h["subject"])],
                "test": (h["date"], " ".join(h["subject"].lower().split())) in test_keys}
        (done.append(item) if h.get("done") else todo.setdefault(h["date"], []).append(item))
    groups = []
    for iso in sorted(todo):
        day = dt.date.fromisoformat(iso)
        delta = (day - today).days
        label = ("Pour aujourd'hui · " if delta == 0 else "Pour demain · " if delta == 1 else "") + format_day(day)
        groups.append({"label": label, "soon": delta <= 1, "items": todo[iso]})
    if done:
        groups.append({"label": "Fait", "soon": False, "items": done, "done": True})
    return groups


def grade_rows(data: dict[str, Any]) -> list[dict[str, Any]]:
    rows = []
    for g in data.get("grades") or []:
        v = g.get("value_20")
        avg = None
        try:
            avg = float(str(g.get("class_average")).replace(",", ".")) * 20 / float(str(g.get("out_of")).replace(",", "."))
        except (TypeError, ValueError, ZeroDivisionError):
            pass
        rows.append({**g, "subject_name": pretty_subject(g["subject"]), "color": SUBJECT_COLORS[subject_index(g["subject"])],
                     "pct": max(0, min(100, v * 5)) if v is not None else None,
                     "avg_pct": max(0, min(100, avg * 5)) if avg is not None else None,
                     "level": "good" if v is not None and v >= 14 else "mid" if v is not None and v >= 10 else "low" if v is not None else ""})
    return rows


def recent_average(data: dict[str, Any]) -> str | None:
    values = [g["value_20"] for g in data.get("grades") or [] if g.get("value_20") is not None]
    if not values:
        return None
    return f"{sum(values) / len(values):.1f}".replace(".", ",")


def timetable(data: dict[str, Any], today: dt.date, tests: list[dict],
              start: dt.date | None = None, end: dt.date | None = None) -> list[dict[str, Any]]:
    """Jours d'école de la semaine affichée, avec les cours colorés par matière.
    start, end : semaine de la rentrée, affichée pendant les vacances."""
    test_keys = {(t["date"], " ".join(t["subject"].lower().split())) for t in tests}
    days = []
    for i in range(7):
        day = (start or today) + dt.timedelta(days=i)
        if day.weekday() >= 5 or (end and day > end):
            continue
        iso = day.isoformat()
        lessons = []
        for l in data.get("lessons") or []:
            if l["day"] != iso:
                continue
            idx = subject_index(l["subject"])
            lessons.append({**l, "subject_name": pretty_subject(l["subject"]), "tint": LESSON_TINTS[idx],
                            "start_h": l["start"][11:16].replace(":", "h"), "end_h": l["end"][11:16].replace(":", "h"),
                            "test": (iso, " ".join(l["subject"].lower().split())) in test_keys})
        days.append({"iso": iso, "short": f"{JOURS[day.weekday()][:3].capitalize()} {day.day}",
                     "label": format_day(day), "lessons": lessons})
    return days
