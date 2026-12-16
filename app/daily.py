"""Vue « du jour » d'un enfant : messages reçus, interros à venir, horaires du lendemain."""

from __future__ import annotations

import datetime as dt
from typing import Any

from .summary import format_day, next_school_day


def received_messages(data: dict[str, Any], since: dt.date | None = None) -> list[dict[str, Any]]:
    """Informations Pronote et messages reçus dans la messagerie (pas ceux du parent),
    du plus récent au plus ancien."""
    since_iso = since.isoformat() if since else ""
    messages: list[dict[str, Any]] = []
    for info in data.get("informations") or []:
        if info["date"] >= since_iso:
            messages.append({
                "kind": "info", "id": info["id"], "title": info["title"], "author": info["author"],
                "category": info.get("category") or "Information", "date": info["date"],
                "unread": not info.get("read", True), "content": info.get("content", ""),
                "attachments": info.get("attachments") or [], "survey": info.get("survey", False),
            })
    for disc in data.get("discussions") or []:
        for m in disc.get("messages", []):
            if m["author"] == "Moi" or m["date"] < since_iso:
                continue
            messages.append({
                "kind": "discussion", "id": disc["id"], "title": disc["subject"], "author": m["author"],
                "category": "Messagerie", "date": m["date"], "unread": bool(disc.get("unread")),
                "content": m.get("content", ""), "attachments": [], "survey": False,
            })
    messages.sort(key=lambda m: m["date"], reverse=True)
    return messages


def day_messages(data: dict[str, Any], day: dt.date) -> list[dict[str, Any]]:
    iso = day.isoformat()
    return [m for m in received_messages(data, day) if m["date"][:10] == iso]


def next_day(data: dict[str, Any], today: dt.date) -> dict[str, Any]:
    """Horaires du prochain jour d'école."""
    return schedule(data, next_school_day(today))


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
