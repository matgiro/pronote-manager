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

from . import qrlogin, vacances
from .config import Child, Settings

log = logging.getLogger(__name__)

ClientFactory = Callable[[Child], Any]


def make_client(child: Child, tokens=None) -> pronotepy.ParentClient:
    """Connexion parent à Pronote : par QR code si c'est réglé, sinon via l'ENT si configuré."""
    client = qrlogin.token_client(child, tokens) if tokens is not None else None
    if client is not None:
        return select_child(client, child)
    if not child.pronote_url:
        raise RuntimeError("Adresse Pronote à renseigner dans ⚙ Réglages › Enfants, "
                           "puis connexion par QR code")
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
    return select_child(client, child)


def select_child(client, child: Child):
    """Choisit le bon enfant quand le compte parent en a plusieurs dans l'établissement."""
    if child.child_name:
        client.set_child(child.child_name)
    elif child.last_name and len(getattr(client, "children", []) or []) > 1:
        match = pick_child(client.children, child.first_name, child.last_name)
        if match is None:
            names = ", ".join(c.name for c in client.children)
            raise RuntimeError(f"{child.first_name} {child.last_name} introuvable dans ce compte Pronote ({names})")
        client.set_child(match)
    return client


def pick_child(candidates: list, first_name: str, last_name: str):
    """Enfant du compte parent dont le nom Pronote (« NOM Prénom ») contient le nom et le prénom."""
    def norm(text: str) -> str:
        import unicodedata
        text = unicodedata.normalize("NFD", text or "")
        return "".join(ch for ch in text if unicodedata.category(ch) != "Mn").lower()

    wanted = [w for w in norm(f"{last_name} {first_name}").split() if w]
    found = [c for c in candidates if all(w in norm(getattr(c, "name", "")).split() for w in wanted)]
    return found[0] if len(found) == 1 else None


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

    # Devoirs : d'aujourd'hui à today + homework_days ; pendant les vacances, jusqu'à la fin
    # de la semaine de la rentrée
    back_week = vacances.return_week(vacances.zone_for(child, settings), today)
    homework_last = today + dt.timedelta(days=settings.homework_days)
    tests_days = settings.tests_days
    raw_homework = list(client.homework(today, today + dt.timedelta(days=max(settings.homework_days, tests_days))))
    if back_week:
        homework_last = max(homework_last, back_week[1])
        days_to_end = (back_week[1] - today).days
        if days_to_end > max(settings.homework_days, tests_days):
            try:  # l'année suivante n'est pas toujours ouverte dans Pronote (été)
                raw_homework = list(client.homework(today, back_week[1]))
                tests_days = days_to_end
            except Exception as exc:
                log.warning("Devoirs de la rentrée non récupérés pour %s : %s", child.id, exc)
    homework_end = homework_last.isoformat()
    homework = [
        {
            "date": hw.date.isoformat(),
            "subject": _subject(hw),
            "description": (hw.description or "").strip(),
            "done": bool(hw.done),
        }
        for hw in raw_homework
        if hw.date.isoformat() <= homework_end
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
    raw_lessons = list(client.lessons(today, today + dt.timedelta(days=6)))
    if back_week and back_week[1] > today + dt.timedelta(days=6):
        try:  # et la semaine de la rentrée
            raw_lessons += client.lessons(max(back_week[0], today + dt.timedelta(days=7)), back_week[1])
        except Exception as exc:
            log.warning("Emploi du temps de la rentrée non récupéré pour %s : %s", child.id, exc)
    for lesson in raw_lessons:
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
        discussions = fetch_discussions(client, today, settings.discussions_days, settings.discussions_max)
        unread = sum(d["unread"] for d in discussions)
    except Exception as exc:
        log.warning("Messagerie indisponible pour %s : %s", child.id, exc)
        discussions, unread = None, None

    try:
        informations = fetch_informations(client, today, settings.informations_days, settings.informations_max,
                                          files_dir=settings.data_dir / "pieces-jointes" / child.id)
    except Exception as exc:
        log.warning("Informations Pronote indisponibles pour %s : %s", child.id, exc)
        informations = None
        informations_error = f"{type(exc).__name__}: {exc}"
    else:
        informations_error = None

    try:
        observations = fetch_observations(client, today)
    except Exception as exc:
        log.warning("Observations non récupérées pour %s : %s", child.id, exc)
        observations = None

    from . import revision

    extra: dict[str, Any] = {}
    try:  # interros à venir, pour chaque enfant
        extra["tests"] = revision.find_tests(client, today, tests_days, homework=raw_homework)
    except Exception as exc:
        log.warning("Interros non récupérées pour %s : %s", child.id, exc)
        extra["tests"] = []
    if child.revision:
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
        "discussions": discussions,
        "informations": informations,
        "informations_error": informations_error,
        "observations": observations,
        **_school(client),
    }


# Éléments de la vie scolaire (« PagePresence ») : 13 absence, 14 retard, 41 punition.
# Les autres genres (observations, encouragements…) sont gardés comme observations.
PRESENCE_SKIP = {13, 14, 41}


def presence_items(client: Any) -> list[dict]:
    """Éléments bruts de la vie scolaire de toutes les périodes, sans doublon."""
    seen: dict[str, dict] = {}
    for period in client.periods:
        try:
            resp = client.post("PagePresence", 19, {
                "periode": {"N": period.id, "L": period.name, "G": 2},
                "DateDebut": {"_T": 7, "V": period.start.strftime("%d/%m/%Y %H:%M:%S")},
                "DateFin": {"_T": 7, "V": period.end.strftime("%d/%m/%Y %H:%M:%S")},
            })
            items = resp["dataSec"]["data"]["listeAbsences"]["V"]
        except Exception as exc:
            log.debug("Vie scolaire illisible pour la période %s : %s", getattr(period, "name", "?"), exc)
            continue
        for item in items:
            seen.setdefault(f"{item.get('G')}|{item.get('N')}", item)
    return list(seen.values())


def _pronote_date(value: Any) -> dt.datetime | None:
    if isinstance(value, dict):
        value = value.get("V")
    if not isinstance(value, str):
        return None
    for fmt in ("%d/%m/%Y %H:%M:%S", "%d/%m/%Y"):
        try:
            return dt.datetime.strptime(value.strip(), fmt)
        except ValueError:
            continue
    return None


def _label(value: Any) -> str:
    if isinstance(value, dict):
        inner = value.get("V", value)
        if isinstance(inner, dict):
            return str(inner.get("L") or "")
        return str(inner or "") if not isinstance(inner, list) else ""
    return str(value or "")


def _observation_read(item: dict) -> bool:
    """Observation cochée « lue » dans Pronote (prise de connaissance du parent).
    Sans information, elle est considérée comme non lue pour rester visible."""
    for key in ("estLue", "lue", "estVue", "priseDeConnaissance", "avecPriseDeConnaissance"):
        value = item.get(key)
        if isinstance(value, dict):
            value = value.get("V")
        if value is True:
            return True
    return any(item.get(k) for k in ("dateLecture", "datePriseDeConnaissance", "dateAR"))


def fetch_observations(client: Any, today: dt.date) -> list[dict]:
    """Observations des professeurs (oubli de matériel, travail non fait, encouragements…)."""
    out = []
    for item in presence_items(client):
        if item.get("G") in PRESENCE_SKIP:
            continue
        when = _pronote_date(item.get("date")) or _pronote_date(item.get("dateDebut"))
        kind = _label(item.get("section")) or str(item.get("L") or "") or "Observation"
        text = _label(item.get("commentaire")) or _label(item.get("observation"))
        out.append({
            "id": str(item.get("N")),
            "genre": item.get("G"),
            "kind": kind,
            "title": str(item.get("L") or kind),
            "text": _clean_text(html_to_text(text)),
            "date": when.date().isoformat() if when else "",
            "subject": _label(item.get("matiere")),
            "author": _label(item.get("demandeur")) or _label(item.get("professeur")),
            "read": _observation_read(item),
        })
    out.sort(key=lambda o: o["date"], reverse=True)
    return out


def _school(client: Any) -> dict[str, str]:
    """Établissement et classe de l'enfant sélectionné (affichés sous son prénom)."""
    info = getattr(client, "_selected_child", None) or getattr(client, "info", None)
    out = {}
    for key, attr in (("school", "establishment"), ("class_name", "class_name")):
        try:
            value = getattr(info, attr, None)
            if value:
                out[key] = str(value)
        except Exception:
            pass
    return out


def fetch_informations(client: Any, today: dt.date, days: int, max_items: int,
                       files_dir: Any = None) -> list[dict]:
    """Informations reçues (onglet « Informations & sondages ») depuis `days` jours.
    Lire le contenu ne les marque pas comme lues dans Pronote."""
    since = dt.datetime.combine(today - dt.timedelta(days=days), dt.time())
    items = []
    for info in client.information_and_surveys():
        when = info.start_date or info.creation_date
        if when is None or _naive(when) < since:
            continue
        items.append((_naive(when), info))
    items.sort(key=lambda pair: pair[0], reverse=True)
    # Le texte est souvent déjà dans la liste renvoyée par Pronote : on le lit là d'abord,
    # la requête de détail de pronotepy échoue sur certains comptes parents.
    try:
        inline = _inline_information_contents(client)
    except Exception as exc:  # le texte est un plus : la liste doit toujours s'afficher
        log.warning("Textes des informations non lus : %s: %s", type(exc).__name__, exc)
        inline = {}
    result = []
    for when, info in items[:max_items]:
        entry = {
            "id": str(info.id),
            "title": (getattr(info, "title", None) or "").strip() or "(sans titre)",
            "author": getattr(info, "author", None) or "",
            "category": getattr(info, "category", None) or "",
            "date": when.isoformat(timespec="minutes"),
            "read": bool(getattr(info, "read", True)),
            "survey": bool(getattr(info, "survey", False)),
            "content": "",
            "attachments": [],
        }
        result.append(entry)
        try:
            content, attachments = inline.get(entry["id"], ("", []))
            if not content:
                detail = information_detail(client, entry["id"])
                if detail.get("text") or detail.get("attachments"):
                    content = detail["text"]
                    attachments = attachments or detail["attachments"]
                else:
                    try:  # méthode de pronotepy, en dernier recours
                        content = info.content
                        attachments = attachments or list(info.attachments)
                    except Exception as exc:
                        log.warning("Texte de l'information « %s » illisible : %s ; %s: %s", entry["title"],
                                    detail.get("errors"), type(exc).__name__, exc)
            entry["content"] = _clean_text(html_to_text(str(content or "")))[:MAX_MESSAGE_CHARS]
            entry["attachments"] = [_keep_attachment(client, a, files_dir, entry["id"]) for a in attachments]
        except Exception as exc:
            log.warning("Information « %s » incomplète : %s: %s", entry["title"], type(exc).__name__, exc)
    return result


def _detail_variants(client: Any) -> list[tuple[str, dict]]:
    """Destinataires possibles de la requête de détail. pronotepy envoie l'identifiant du
    compte connecté ; sur un compte parent, Pronote attend parfois celui de l'enfant."""
    variants = []
    info_id = getattr(getattr(client, "info", None), "id", None)
    child = getattr(client, "_selected_child", None)
    if child is not None:
        variants += [("enfant/4", {"N": child.id, "G": 4}), ("enfant/3", {"N": child.id, "G": 3})]
    if info_id:
        variants.append(("compte/4", {"N": info_id, "G": 4}))
    return variants


def information_detail(client: Any, info_id: str, debug: bool = False) -> dict:
    """Texte et pièces jointes d'une information, par la requête de détail de Pronote."""
    errors = []
    for name, public in _detail_variants(client):
        try:
            resp = client.post("PageActualites", 8, {
                "actualite": {"N": info_id, "genrePublic": 4, "public": public},
                "genreRequeteActualite": 1, "modeAffActu": 0,
            })
            data = resp["dataSec"]["data"]
            questions = ((data.get("detailsActualite") or {}).get("listeQuestions") or {}).get("V", [])
            texts = [str((q.get("texte") or {}).get("V") or "") for q in questions]
            attachments = []
            for q in questions:
                for pj in (q.get("listePiecesJointes") or {}).get("V", []):
                    try:
                        attachments.append(pronotepy.dataClasses.Attachment(client, pj))
                    except Exception:
                        pass
            text = "\n\n".join(t for t in texts if t)
            if text or attachments:
                result = {"variant": name, "text": text, "attachments": attachments, "errors": errors}
                if debug:
                    result["raw_keys"] = sorted(data)
                return result
            errors.append(f"{name}: vide (clés {sorted(data)})" if debug else f"{name}: vide")
        except Exception as exc:
            errors.append(f"{name}: {type(exc).__name__}: {exc}")
    return {"text": "", "attachments": [], "errors": errors}


MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024


def _keep_attachment(client: Any, att: Any, files_dir: Any, info_id: str) -> dict:
    """Les liens Pronote des pièces jointes expirent avec la session : on garde une copie."""
    entry = {"name": att.name, "url": att.url}
    if files_dir is None or getattr(att, "type", 1) != 1:
        return entry
    import re
    from pathlib import Path

    safe = re.sub(r"[^\w.\- ()]+", "_", att.name).strip(". ") or "fichier"
    folder = Path(files_dir) / re.sub(r"[^\w-]+", "_", info_id)
    path = folder / safe
    try:
        if not path.exists():
            response = client.communication.session.get(att.url, stream=True, timeout=60)
            response.raise_for_status()
            folder.mkdir(parents=True, exist_ok=True)
            size = 0
            with open(path.with_suffix(path.suffix + ".part"), "wb") as handle:
                for block in response.iter_content(65536):
                    size += len(block)
                    if size > MAX_ATTACHMENT_BYTES:
                        raise ValueError("pièce jointe trop grosse")
                    handle.write(block)
            path.with_suffix(path.suffix + ".part").replace(path)
        entry["local"] = f"{folder.name}/{safe}"
    except Exception as exc:
        log.warning("Pièce jointe « %s » non téléchargée : %s", att.name, exc)
    return entry


def _inline_information_contents(client: Any) -> dict[str, tuple[str, list]]:
    """Texte et pièces jointes de chaque information, lus dans la liste « PageActualites »."""
    try:
        resp = client.post("PageActualites", 8, {"modesAffActus": {"_T": 26, "V": "[0..3]"}})
        modes = resp["dataSec"]["data"]["listeModesAff"]
    except Exception as exc:
        log.debug("Liste brute des informations indisponible : %s", exc)
        return {}
    out: dict[str, tuple[str, list[dict]]] = {}
    for mode in modes:
        for raw in (mode.get("listeActualites") or {}).get("V", []):
            texts, attachments = [], []
            for question in (raw.get("listeQuestions") or {}).get("V", []):
                text = (question.get("texte") or {}).get("V")
                if text:
                    texts.append(str(text))
                for pj in (question.get("listePiecesJointes") or {}).get("V", []):
                    try:
                        attachments.append(pronotepy.dataClasses.Attachment(client, pj))
                    except Exception as exc:
                        log.debug("Pièce jointe illisible : %s", exc)
            if "N" in raw and (texts or attachments):
                out[str(raw["N"])] = ("\n\n".join(texts), attachments)
    return out


def html_to_text(html: str | None) -> str:
    """HTML de Pronote -> texte, en gardant les retours à la ligne."""
    import re
    from html import unescape

    text = re.sub(r"(?i)<br\s*/?>|</(p|div|li|h[1-6]|tr)>", "\n", html or "")
    text = re.sub(r"(?i)<li[^>]*>", "- ", text)
    return unescape(re.sub(r"<[^>]+>", "", text)).replace("\xa0", " ")


def fetch_discussions(client: Any, today: dt.date, days: int, max_checked: int) -> list[dict]:
    """Discussions de la messagerie Pronote dont le dernier message date de moins de
    `days` jours. Chaque discussion demande une requête pour lire ses messages : on en
    examine au plus `max_checked`, dans l'ordre où Pronote les liste."""
    since = dt.datetime.combine(today - dt.timedelta(days=days), dt.time())
    result = []
    for discussion in list(client.discussions())[:max_checked]:
        if {"Trash", "Drafts"} & set(getattr(discussion, "labels", []) or []):
            continue
        messages = discussion.messages
        if not messages or _naive(messages[-1].created) < since:
            continue
        result.append(
            {
                "id": str(discussion.id),
                "subject": (discussion.subject or "").strip() or "(sans objet)",
                "creator": discussion.creator,
                "unread": int(discussion.unread or 0),
                "closed": bool(getattr(discussion, "closed", False)),
                "last_date": _naive(messages[-1].created).isoformat(timespec="minutes"),
                "messages": [
                    {
                        "author": m.author or "Moi",
                        "date": _naive(m.created).isoformat(timespec="minutes"),
                        "content": _clean_text(m.content)[:MAX_MESSAGE_CHARS],
                    }
                    for m in messages[-MAX_MESSAGES:]
                ],
            }
        )
    result.sort(key=lambda d: d["last_date"], reverse=True)
    return result


def mark_read_in_pronote(client: Any, keys: set[str], max_checked: int = 40) -> int:
    """Marque comme lus dans Pronote les messages marqués « ✓ Lu » dans l'appli.
    Les identifiants Pronote changent à chaque connexion : on retrouve chaque message par
    la même clé que l'appli (date, titre, auteur). Renvoie le nombre d'éléments marqués."""
    from .daily import stable_key

    done = 0
    if any(k.startswith("i:") for k in keys):
        for info in client.information_and_surveys():
            when = info.start_date or info.creation_date
            if when is None or getattr(info, "read", True):
                continue
            title = (getattr(info, "title", None) or "").strip() or "(sans titre)"
            key = stable_key("i", _naive(when).isoformat(timespec="minutes"), title, getattr(info, "author", None) or "")
            if key in keys:
                info.mark_as_read(True)
                done += 1
    if any(k.startswith("d:") for k in keys):
        for discussion in list(client.discussions())[:max_checked]:
            if not discussion.unread:
                continue
            subject = (discussion.subject or "").strip() or "(sans objet)"
            mine = {stable_key("d", subject, _naive(m.created).isoformat(timespec="minutes")[:16], m.author or "Moi")
                    for m in discussion.messages[-MAX_MESSAGES:]}
            if mine & keys:
                discussion.mark_as(True)
                done += 1
    return done


MAX_MESSAGES = 20          # derniers messages gardés par discussion
MAX_MESSAGE_CHARS = 6000   # au-delà, le message est coupé


def _naive(value: dt.datetime) -> dt.datetime:
    return value.replace(tzinfo=None) if value.tzinfo else value


def _clean_text(text: str | None) -> str:
    lines = [" ".join(line.split()) for line in (text or "").replace("\r", "").split("\n")]
    cleaned = "\n".join(lines)
    while "\n\n\n" in cleaned:
        cleaned = cleaned.replace("\n\n\n", "\n\n")
    return cleaned.strip()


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
