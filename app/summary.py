"""Résumé quotidien (texte) et envoi par ntfy et/ou e-mail."""

from __future__ import annotations

import datetime as dt
import logging
import smtplib
from email.message import EmailMessage
from typing import Any

import requests

from . import vacances
from .config import Notifications
from .render import section

log = logging.getLogger(__name__)

JOURS = ["lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche"]


def next_school_day(today: dt.date) -> dt.date:
    day = today + dt.timedelta(days=1)
    while day.weekday() >= 5:  # samedi, dimanche
        day += dt.timedelta(days=1)
    return day


def format_day(day: dt.date) -> str:
    return f"{JOURS[day.weekday()]} {day.day:02d}/{day.month:02d}"


def build_summary(snapshot: dict[str, Any], today: dt.date, zones: dict[str, str] | None = None,
                  revisions: dict[str, list[str]] | None = None) -> str:
    """zones : zone de vacances de chaque enfant ; revisions : matières à réviser pendant les vacances."""
    zones, revisions = zones or {}, revisions or {}
    since = (today - dt.timedelta(days=1)).isoformat()
    children = snapshot.get("children", {})
    targets = {cid: vacances.next_school_day(zones.get(cid, ""), today) for cid in children}
    lines = [f"Pronote — pour {format_day(min(targets.values(), default=next_school_day(today)))}"]

    for child_id, child in children.items():
        target_iso = targets[child_id].isoformat()
        week = vacances.return_week(zones.get(child_id, ""), today)
        holiday = vacances.current(zones.get(child_id, ""), today)
        lines.append("")
        lines.append(f"■ {child['display_name']}")
        if holiday:
            lines.append(f"  {holiday.name[0].upper()}{holiday.name[1:]} : reprise {format_day(holiday.back)}")

        lessons = [l for l in child.get("lessons", []) if l["start"].startswith(target_iso)]
        active = [l for l in lessons if not l["canceled"]]
        if active:
            first = dt.datetime.fromisoformat(active[0]["start"]).strftime("%Hh%M")
            last = dt.datetime.fromisoformat(active[-1]["end"]).strftime("%Hh%M")
            lines.append(f"  Cours : {first} → {last}")
        for l in lessons:
            if l["canceled"] or l.get("status"):
                hour = dt.datetime.fromisoformat(l["start"]).strftime("%Hh%M")
                status = l.get("status") or "Annulé"
                lines.append(f"  ⚠ {hour} {l['subject']} : {status}")

        last_iso = week[1].isoformat() if week else target_iso
        todo = [h for h in child.get("homework", []) if target_iso <= h["date"] <= last_iso and not h["done"]]
        if week:
            lines.append(f"  Devoirs de la semaine de la rentrée ({len(todo)}) :" if todo
                         else "  Pas de devoir non fait pour la semaine de la rentrée.")
            for h in todo:
                lines.append(f"   - {format_day(dt.date.fromisoformat(h['date']))} · {h['subject']} : {_short(h['description'])}")
            if revisions.get(child_id):
                lines.append(f"  Révisions à faire : {', '.join(revisions[child_id])}")
        elif todo:
            lines.append(f"  Devoirs à faire ({len(todo)}) :")
            for h in todo:
                lines.append(f"   - {h['subject']} : {_short(h['description'])}")
        else:
            lines.append("  Pas de devoir non fait pour ce jour.")

        new_grades = [g for g in child.get("grades", []) if g["date"] >= since]
        if new_grades:
            lines.append("  Nouvelles notes :")
            for g in new_grades:
                avg = f" (moy. classe {g['class_average']})" if g.get("class_average") else ""
                lines.append(f"   - {g['subject']} : {g['grade']}/{g['out_of']}{avg}")

        tests_last = max(today + dt.timedelta(days=7), week[1] if week else today).isoformat()
        tests = [t for t in child.get("tests", []) if t["date"] <= tests_last]
        if tests:
            lines.append("  Interros à venir :")
            for t in tests:
                when = "DEMAIN" if t["date"] == target_iso and not week else format_day(dt.date.fromisoformat(t["date"]))
                lines.append(f"   - {when} : {t['subject']}")

        today_iso = today.isoformat()
        infos = [i for i in child.get("informations") or [] if i["date"][:10] == today_iso]
        received = [m for d in child.get("discussions") or [] for m in d.get("messages", [])
                    if m["author"] != "Moi" and m["date"][:10] == today_iso]
        if infos or received:
            lines.append(f"  Messages du jour ({len(infos) + len(received)}) :")
            days = snapshot.get("daily", {}).get(child_id) or {}
            day = {} if "status" in days else (days.get(today_iso) or {})
            en_bref = section(day.get("text") or "", "En bref")
            if en_bref:
                lines.append(f"   {_short(en_bref, 400)}")
            lines.extend(f"   - {i['title']} ({i['author']})" for i in infos)
        if child.get("unread_messages"):
            lines.append(f"  ✉ {child['unread_messages']} message(s) non lu(s)")
        resume = (snapshot.get("summaries", {}).get(child_id) or {}).get("text")
        if resume:
            en_bref = section(resume, "En bref")
            a_faire = section(resume, "À faire")
            if en_bref:
                lines.append(f"  Discussions : {_short(en_bref, 400)}")
            if a_faire and "rien à faire" not in a_faire.lower():
                lines.append("  À faire (messagerie) :")
                lines.extend(f"   {l.strip()}" for l in a_faire.splitlines() if l.strip())

    for child_id, err in snapshot.get("errors", {}).items():
        lines.append("")
        lines.append(f"⚠ Erreur de récupération pour {child_id} : {err['message']}")

    return "\n".join(lines)


def _short(text: str, limit: int = 120) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def send_summary(text: str, notif: Notifications) -> list[str]:
    """Envoie le résumé sur les canaux configurés. Renvoie les canaux utilisés."""
    return notify(text.splitlines()[0], text, notif)


def notify(title: str, text: str, notif: Notifications) -> list[str]:
    """Envoie une notification (ntfy et/ou e-mail). Renvoie les canaux utilisés."""
    sent = []
    if notif.ntfy_enabled:
        # Publication JSON : gère les accents dans le titre, contrairement aux en-têtes HTTP
        server, _, topic = notif.ntfy_url.rstrip("/").rpartition("/")
        headers = {}
        if notif.ntfy_token:
            headers["Authorization"] = f"Bearer {notif.ntfy_token}"
        payload = {"topic": topic, "title": title, "message": text, "tags": ["school"]}
        resp = requests.post(server, json=payload, headers=headers, timeout=15)
        resp.raise_for_status()
        sent.append("ntfy")
    if notif.mail_enabled:
        msg = EmailMessage()
        msg["Subject"] = title
        msg["From"] = notif.mail_from or notif.smtp_user
        msg["To"] = ", ".join(notif.mail_to)
        msg.set_content(text)
        with smtplib.SMTP(notif.smtp_host, notif.smtp_port, timeout=30) as smtp:
            smtp.starttls()
            if notif.smtp_user:
                smtp.login(notif.smtp_user, notif.smtp_password or "")
            smtp.send_message(msg)
        sent.append("mail")
    if not sent:
        log.info("Aucun canal de notification configuré : « %s » non envoyé", title)
    return sent
