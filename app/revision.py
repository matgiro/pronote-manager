"""Préparation des interrogations (activée par enfant avec `revision: true`).

1. Repère les interrogations à venir : cours marqués « devoir surveillé » dans
   l'emploi du temps, et travail à faire qui parle d'interro, de contrôle, de DS…
2. Récupère les cours en PDF joints au cahier de textes (et aux devoirs),
   classés par matière, sur le disque de CasaOS.
3. Fait résumer chaque PDF par Claude.
4. Quelques jours avant une interro, prépare des questions de révision à partir
   des résumés de la matière, et prévient par ntfy / e-mail.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import io
import json
import logging
import re
import threading
import unicodedata
from pathlib import Path
from typing import Any, Callable

from . import ai
from .activity import TRACKER
from .config import Child, Settings

log = logging.getLogger(__name__)

TEST_RE = re.compile(
    r"\b(interros?|interrogations?|contr[ôo]les?|DS|DST|devoirs? surveill[ée]s?|[ée]valuations?|"
    r"[ée]vals?|tests?|QCM|bac blanc|examens?|partiels?|compositions?)\b",
    re.IGNORECASE,
)
# « DS » seulement en majuscules (sinon « ds » dans un mot coupé, etc.)
_DS_LOWER = re.compile(r"\b(ds|dst)\b")

MAX_PDF_TEXT = 60_000  # caractères envoyés à Claude par PDF


# --------------------------------------------------------------------------
# Outils
# --------------------------------------------------------------------------

def norm_subject(name: str) -> str:
    """« Mathématiques » et « MATHEMATIQUES » → « mathematiques »."""
    s = unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()


def _slug(text: str) -> str:
    return norm_subject(text).replace(" ", "-")[:60] or "divers"


def _subject(obj: Any) -> str:
    return getattr(getattr(obj, "subject", None), "name", None) or "Divers"


def mentions_test(text: str) -> bool:
    for m in TEST_RE.finditer(text or ""):
        if _DS_LOWER.fullmatch(m.group(0)):
            continue  # « ds » en minuscules : on ignore
        return True
    return False


def _read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def _write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _now() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


# --------------------------------------------------------------------------
# 1. Interrogations à venir
# --------------------------------------------------------------------------

def find_tests(client: Any, today: dt.date, days: int, homework: list | None = None,
               lessons: list | None = None) -> list[dict]:
    end = today + dt.timedelta(days=days)
    found: dict[str, dict] = {}

    def add(date: dt.date, subject: str, description: str, source: str) -> None:
        key = f"{date.isoformat()}|{norm_subject(subject)}"
        entry = found.setdefault(key, {"key": key, "date": date.isoformat(), "subject": subject,
                                       "description": "", "sources": []})
        if description and description not in entry["description"]:
            entry["description"] = (entry["description"] + "\n" + description).strip()
        if source not in entry["sources"]:
            entry["sources"].append(source)

    for lesson in lessons if lessons is not None else client.lessons(today, end):
        if getattr(lesson, "test", False) and not lesson.canceled:
            add(lesson.start.date(), _subject(lesson), "", "emploi du temps")

    for hw in homework if homework is not None else client.homework(today, end):
        text = (hw.description or "").strip()
        if mentions_test(text):
            add(hw.date, _subject(hw), " ".join(text.split()), "travail à faire")

    return sorted((t for t in found.values() if today.isoformat() <= t["date"] <= end.isoformat()),
                  key=lambda t: (t["date"], t["subject"]))


# --------------------------------------------------------------------------
# 2. Bibliothèque des cours PDF
# --------------------------------------------------------------------------

class CourseLibrary:
    """Les PDF d'un enfant : data/courses/<enfant>/<matière>/<date>_<nom>.pdf
    + index.json (métadonnées et résumés)."""

    def __init__(self, data_dir: Path, child_id: str):
        self.root = Path(data_dir) / "courses" / child_id
        self.index_path = self.root / "index.json"
        self._lock = threading.Lock()
        self.data = _read_json(self.index_path, {"files": {}, "weeks_done": []})
        if self.data.get("version", 1) < 4:
            # v2 : toutes les pièces jointes ; v3 : cours écrits dans le cahier de textes ;
            # v4 : images -> on reparcourt tout depuis la rentrée (les PDF déjà vus sont sautés,
            # les pièces jointes « pas un PDF » sont réexaminées car ce sont souvent des images)
            seen = self.data.get("seen", {})
            for k in [k for k, v in seen.items() if v.get("status") == "pas un PDF"]:
                del seen[k]
            self.data.update({"weeks_done": [], "version": 4})

    def save(self) -> None:
        with self._lock:
            _write_json(self.index_path, self.data)

    def files(self) -> list[dict]:
        return sorted(self.data["files"].values(), key=lambda f: (f["subject"], f["date"]), reverse=False)

    def get(self, key: str) -> dict | None:
        return self.data["files"].get(key)

    def path_of(self, entry: dict) -> Path:
        return self.root / entry["path"]

    def add(self, *, subject: str, date: dt.date, name: str, content: bytes,
            context: str = "", source: str = "cours", kind: str = "pdf", ext: str = ".pdf",
            extra: dict | None = None) -> bool:
        key = hashlib.sha1(content).hexdigest()[:16]
        if key in self.data["files"]:
            return False
        safe = re.sub(r"[^\w.\-]+", "_", name, flags=re.UNICODE).strip("_") or "cours"
        if not safe.lower().endswith(ext):
            safe += ext
        rel = f"{_slug(subject)}/{date.isoformat()}_{safe}"
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        self.data["files"][key] = {
            "key": key, "subject": subject, "date": date.isoformat(), "name": name,
            "path": rel, "context": context, "source": source, "kind": kind, "added_at": _now(),
            "summary": None, "summarized_at": None, "error": None, **(extra or {}),
        }
        return True

    def photos_for(self, test_key: str) -> list[dict]:
        """Photos de cours prises au téléphone pour une interro."""
        return sorted((f for f in self.data["files"].values() if f.get("test_key") == test_key),
                      key=lambda f: f["added_at"])

    def add_text(self, *, subject: str, date: dt.date, title: str, text: str, context: str = "") -> bool:
        """Cours écrit directement dans le cahier de textes (pas de PDF)."""
        content = text.strip().encode("utf-8")
        key = "t" + hashlib.sha1(content).hexdigest()[:15]
        if key in self.data["files"]:
            return False
        name = title.strip() or "Cours"
        safe = re.sub(r"[^\w.\-]+", "_", name, flags=re.UNICODE).strip("_")[:60] or "cours"
        rel = f"{_slug(subject)}/{date.isoformat()}_{safe}_{key[1:7]}.md"
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        self.data["files"][key] = {
            "key": key, "subject": subject, "date": date.isoformat(), "name": name,
            "path": rel, "context": context, "source": "texte", "kind": "texte", "added_at": _now(),
            "summary": None, "summarized_at": None, "error": None,
        }
        return True

    def pending(self) -> list[dict]:
        return sorted((f for f in self.data["files"].values() if not f["summary"]),
                      key=lambda f: f["date"], reverse=True)

    def for_subject(self, subject: str) -> list[dict]:
        n = norm_subject(subject)
        return sorted((f for f in self.data["files"].values() if _same_subject(norm_subject(f["subject"]), n)),
                      key=lambda f: f["date"], reverse=True)


def _same_subject(a: str, b: str) -> bool:
    """« physique chimie » ≈ « physique-chimie » ≈ « physique » (début commun)."""
    if not a or not b:
        return False
    return a == b or a.startswith(b) or b.startswith(a)


def _looks_pdf(att: Any) -> bool:
    """Fichier déposé (quel que soit son nom : « WS2 », « fiche.PDF »…) ou lien vers un .pdf."""
    if getattr(att, "type", 1) == 1:
        return True
    return str(getattr(att, "url", "") or "").lower().split("?")[0].endswith(".pdf")


def _walk_attachments(node: Any):
    """Toutes les listes de pièces jointes d'un élément du cahier de textes : contenus
    du cours (il peut y en avoir plusieurs), travail à faire, documents joints…"""
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "ListePieceJointe" and isinstance(value, dict):
                yield from (v for v in value.get("V") or [] if isinstance(v, dict))
            else:
                yield from _walk_attachments(value)
    elif isinstance(node, list):
        for value in node:
            yield from _walk_attachments(value)


def _titles(item: dict) -> str:
    """Titres des contenus du cours, pour le contexte."""
    titles = []
    for content in (item.get("listeContenus") or {}).get("V") or []:
        if isinstance(content, dict) and content.get("L"):
            titles.append(str(content["L"]))
    return " — ".join(titles)


MIN_COURSE_TEXT = 80  # en dessous, c'est un titre ou « voir cahier », pas un cours


def _written_contents(item: dict) -> list[tuple[str, str]]:
    """Cours rédigés par le prof dans le cahier de textes : (titre, texte)."""
    from .fetcher import html_to_text

    out = []
    for content in (item.get("listeContenus") or {}).get("V") or []:
        if not isinstance(content, dict):
            continue
        raw = content.get("descriptif")
        raw = raw.get("V") if isinstance(raw, dict) else raw
        text = html_to_text(str(raw or "")).strip()
        if len(text) >= MIN_COURSE_TEXT:
            out.append((str(content.get("L") or "").strip(), text))
    return out


IMAGE_TYPES = {b"\xff\xd8\xff": ".jpg", b"\x89PNG": ".png", b"GIF8": ".gif"}


def image_ext(data: bytes) -> str | None:
    """Extension d'une image reconnue à son contenu (JPEG, PNG, GIF, WebP), sinon None."""
    for magic, ext in IMAGE_TYPES.items():
        if data.startswith(magic):
            return ext
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    return None


def _shrink(content: bytes, ext: str, max_side: int = 2000) -> tuple[bytes, str]:
    """Photo de téléphone (souvent 4000 px, plusieurs Mo) -> JPEG de 2000 px au plus, bien orienté."""
    try:
        from PIL import Image, ImageOps

        img = ImageOps.exif_transpose(Image.open(io.BytesIO(content)))
        if max(img.size) <= max_side and len(content) < 1_500_000:
            return content, ext
        img.thumbnail((max_side, max_side))
        out = io.BytesIO()
        img.convert("RGB").save(out, "JPEG", quality=85)
        return out.getvalue(), ".jpg"
    except Exception as exc:
        log.warning("Photo non réduite : %s", exc)
        return content, ext


def _parse_date(value: Any) -> dt.date | None:
    from pronotepy.dataClasses import Util

    raw = value.get("V") if isinstance(value, dict) else value
    try:
        return Util.date_parse(str(raw))
    except Exception:
        return None


def _week_items(client: Any, week: int) -> list[dict]:
    """Éléments bruts du cahier de textes d'une semaine (1 requête)."""
    data = {"domaine": {"_T": 8, "V": f"[{week}..{week}]"}}
    response = client.post("PageCahierDeTexte", 89, data)
    return response["dataSec"]["data"]["ListeCahierDeTextes"]["V"]


def _make_attachment(client: Any, raw: dict) -> Any:
    from pronotepy.dataClasses import Attachment

    return Attachment(client, raw)


def _download(client: Any, att: Any) -> bytes | None:
    if getattr(att, "type", 1) == 1:
        return att.data
    resp = client.communication.session.get(att.url, timeout=60)
    return resp.content if resp.status_code == 200 else None


def harvest_courses(client: Any, library: CourseLibrary, today: dt.date, days: int,
                    week_items: Callable[[Any, int], list] | None = None,
                    make_attachment: Callable[[Any, dict], Any] | None = None,
                    download: Callable[[Any, Any], bytes | None] | None = None) -> int:
    """Télécharge tous les PDF envoyés par les profs : pièces jointes du cahier de
    textes (tous les contenus de cours, travail à faire) et des devoirs, quel que
    soit le nom du fichier. `days` = 0 : depuis la rentrée. Les semaines de plus de
    15 jours déjà parcourues ne sont pas redemandées, et une pièce jointe déjà vue
    n'est pas retéléchargée. Renvoie le nombre de nouveaux PDF."""
    week_items = week_items or _week_items
    make_attachment = make_attachment or _make_attachment
    download = download or _download

    start_of_year = getattr(client, "start_day", None)
    if isinstance(start_of_year, dt.datetime):
        start_of_year = start_of_year.date()
    if not isinstance(start_of_year, dt.date):
        start_of_year = None
    start = today - dt.timedelta(days=days) if days else (start_of_year or today - dt.timedelta(days=120))
    if start_of_year and start < start_of_year:
        start = start_of_year

    added = 0
    done = set(library.data.get("weeks_done", []))
    seen = library.data.setdefault("seen", {})  # pièce jointe Pronote -> ce qu'on en a fait
    recent_limit = today - dt.timedelta(days=15)

    def take(att: Any, subject: str, date: dt.date, context: str, source: str) -> None:
        nonlocal added
        name = str(getattr(att, "name", "") or "")
        att_id = f"{getattr(att, 'id', '')}|{name}"
        if seen.get(att_id, {}).get("status") in ("pdf", "image", "pas un PDF", "lien"):
            return
        record = {"name": name, "subject": subject, "date": date.isoformat(), "source": source}
        if not _looks_pdf(att):
            seen[att_id] = {**record, "status": "lien"}
            return
        try:
            data = download(client, att)
        except Exception as exc:
            log.warning("Pièce jointe %s non téléchargée : %s", name, exc)
            seen[att_id] = {**record, "status": f"erreur : {exc}"[:200]}
            return
        ext = image_ext(data or b"")
        if data and ext:
            seen[att_id] = {**record, "status": "image"}
            added += library.add(subject=subject, date=date, name=name, content=data,
                                 context=context, source=source, kind="image", ext=ext)
            return
        if not data or data[:4] != b"%PDF":
            seen[att_id] = {**record, "status": "pas un PDF"}
            return
        seen[att_id] = {**record, "status": "pdf"}
        added += library.add(subject=subject, date=date, name=name, content=data,
                             context=context, source=source)

    # Cahier de textes, semaine par semaine
    monday = start - dt.timedelta(days=start.weekday())
    while monday <= today:
        sunday = monday + dt.timedelta(days=6)
        week_id = monday.isoformat()
        if week_id in done and sunday < recent_limit:
            monday += dt.timedelta(days=7)
            continue
        try:
            items = week_items(client, client.get_week(max(monday, start)))
        except Exception as exc:
            log.warning("Cahier de textes indisponible pour la semaine du %s : %s", week_id, exc)
            monday += dt.timedelta(days=7)
            continue
        for item in items:
            subject = ((item.get("Matiere") or {}).get("V") or {}).get("L") or "Divers"
            date = _parse_date(item.get("Date")) or monday
            context = _titles(item)
            for title, text in _written_contents(item):
                added += library.add_text(subject=subject, date=date, title=title or f"Cours du {_fr_date(date.isoformat())}",
                                          text=text, context=context)
            for raw in _walk_attachments(item):
                try:
                    att = make_attachment(client, raw)
                except Exception as exc:
                    log.debug("Pièce jointe illisible : %s", exc)
                    continue
                take(att, subject, date, context, "cours")
        done.add(week_id)
        monday += dt.timedelta(days=7)

    # Pièces jointes des devoirs (fiches, polycopiés…), y compris à rendre plus tard
    try:
        for hw in client.homework(start, today + dt.timedelta(days=60)):
            for att in getattr(hw, "files", []) or []:
                take(att, _subject(hw), hw.date, " ".join((hw.description or "").split()), "devoir")
    except Exception as exc:
        log.warning("Pièces jointes des devoirs indisponibles : %s", exc)

    library.data["weeks_done"] = sorted(done)
    library.save()
    return added


def pdf_text(path: Path) -> str:
    from pypdf import PdfReader

    try:
        reader = PdfReader(io.BytesIO(path.read_bytes()))
        return "\n".join((page.extract_text() or "") for page in reader.pages).strip()
    except Exception as exc:
        log.warning("Texte illisible dans %s : %s", path.name, exc)
        return ""


# --------------------------------------------------------------------------
# 3 et 4. Résumés et questions par Claude
# --------------------------------------------------------------------------

SUMMARY_PROMPT = """Tu aides {name}, élève de {level}, à réviser.
Voici un cours de {subject} du {date} ({file}).{context}

Fais une fiche de révision en français, en Markdown, d'une page au plus :
- **L'essentiel** en 2 ou 3 phrases ;
- les notions, définitions et formules clés (formules en texte lisible) ;
- les méthodes ou exemples types à savoir refaire ;
- les pièges ou erreurs fréquentes s'il y en a ;
- quand un dessin aide à comprendre (géométrie surtout : figure codée avec les points nommés, angles,
  longueurs ; aussi schéma de sciences, graphique, repère, carte simplifiée), ajoute 1 à 3 schémas,
  chacun dans un bloc de code ```svg contenant un <svg viewBox="0 0 400 300"> simple : traits nets
  (stroke-width 2), couleurs franches, textes en font-size 16 ou plus, pas d'image ni de script.
  Fais d'abord un exemple type du cours (avec des valeurs) quand c'est de la géométrie.
Reste fidèle au cours, n'invente rien qui n'y est pas. Réponds uniquement avec la fiche.{instructions}
{body}"""

QUESTIONS_PROMPT = """Tu prépares {name}, élève de {level}, à une interrogation de {subject} le {date}.
Ce que dit Pronote sur cette interro : {description}

Voici les fiches de révision des derniers cours de {subject} (de la plus récente à la plus ancienne) :

{summaries}

Prépare une interro blanche en français, en Markdown :
1. **Ce qu'il faut revoir en priorité** (3 à 5 points), en suivant ce que Pronote dit de l'interro si c'est précisé ;
2. **Questions de cours** : 6 questions courtes ;
3. **QCM** : 5 questions à 4 choix ;
4. **Exercices** : 2 ou 3 exercices du niveau d'une interro, comme un professeur les poserait ;
5. **Corrigé** de tout, à la fin, sous un titre « Corrigé » pour qu'il puisse s'interroger seul d'abord.
Appuie-toi uniquement sur les cours fournis. Réponds uniquement avec l'interro blanche."""


FICHE_PROMPT = """Tu prépares {name}, élève de {level}, {goal}.
Précisions : {description}

Voici le contenu des derniers cours de {subject} (photos ajoutées par le parent d'abord, puis du plus récent au plus ancien) :

{courses}

Fais LA fiche de révision de cette interro, comme une belle fiche colorée qu'un parent imprime pour un élève de {level} :
des phrases courtes, les mots importants en **gras**, rien d'inventé (seulement ce qui est dans les cours).
Réponds UNIQUEMENT avec un objet JSON, sans texte autour, de cette forme :
{{
  "matiere": "Histoire",
  "chapitre": "Chapitre 2 (ou vide si inconnu)",
  "titre": "Le monde de l'Islam",
  "problematique": "La grande question du chapitre, en une phrase.",
  "frise": [{{"date": "622", "texte": "L'Hégire : exil à Médine"}}],
  "parties": [
    {{"titre": "La naissance de l'Islam",
      "points": ["Au VIIe siècle, l'**Arabie** est peuplée de tribus **nomades**."],
      "encadre": {{"titre": "Mohammed a 3 pouvoirs", "items": ["Politique", "Militaire", "Religieux"],
                   "note": "Les califes auront les mêmes."}}}}
  ],
  "definitions": [{{"mot": "Calife", "definition": "« **Successeur** » de Mohammed, chef religieux, politique et militaire."}}],
  "mots_utiles": [{{"mot": "Souk", "definition": "marché."}}],
  "methode": ["Ce qu'il faut savoir refaire (calcul, schéma, carte…)"],
  "schemas": [{{"titre": "Exemple : triangle rectangle", "svg": "<svg viewBox=\"0 0 400 300\" xmlns=\"http://www.w3.org/2000/svg\">…</svg>",
               "legende": "Ce qu'il faut remarquer sur le dessin."}}],
  "defi": "Un petit défi pour s'entraîner seul (réciter, refaire, cacher les définitions…)."
}}
Règles : "frise" seulement s'il y a des dates (sinon []), 8 dates au plus, dans l'ordre ;
2 à 4 "parties" de 3 à 5 points ; "encadre" facultatif (un schéma simple, les éléments clés, une formule) ;
"definitions" = les mots à savoir par cœur (jusqu'à 10) ; "mots_utiles" facultatif ; "methode" pour les matières
où il faut savoir faire (maths, sciences, langues…), sinon [] ;
"schemas" : 1 à 3 dessins quand ils aident (TOUJOURS en géométrie : figures codées avec points nommés, angles,
longueurs, exemples types ; aussi schémas de sciences, graphiques, cartes simplifiées), sinon [] ; chaque "svg" est
un <svg viewBox="0 0 400 300"> simple : traits nets, couleurs franches, textes en font-size 16 ou plus, sans image
ni script ; tout en français.{instructions}"""

FICHE_COLORS = ["#0F766E", "#C2410C", "#1D4ED8", "#BE185D", "#15803D", "#6D28D9", "#1E3A8A", "#115E59"]
FICHE_SOFT = ["#E6F6F3", "#FFF1E6", "#E8EFFD", "#FCE9F2", "#E8F6EC", "#F0EAFB", "#E8EDF8", "#E3F2F0"]


def parse_fiche(text: str) -> dict:
    """Réponse de Claude -> fiche (dict), même entourée de ```json ou de texte."""
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("La réponse ne contient pas de fiche")
    data = json.loads(text[start:end + 1])
    if not isinstance(data, dict) or not data.get("titre"):
        raise ValueError("Fiche incomplète (pas de titre)")
    lists = ("frise", "parties", "definitions", "mots_utiles", "methode", "schemas")
    for key in lists:
        if not isinstance(data.get(key), list):
            data[key] = []
    for part in data["parties"]:
        if not isinstance(part.get("points"), list):
            part["points"] = []
        if not isinstance(part.get("encadre"), dict) or not part["encadre"].get("items"):
            part["encadre"] = None
    data["frise"] = [d for d in data["frise"] if isinstance(d, dict) and d.get("date")][:8]
    from .svg import sanitize

    data["schemas"] = [{**d, "svg": sanitize(d.get("svg"))} for d in data["schemas"]
                       if isinstance(d, dict) and sanitize(d.get("svg"))][:3]
    return data


def consigne_text(text: str | None) -> str:
    """Consigne ponctuelle du parent pour refaire une fiche ou des exercices, ajoutée à la fin de la demande."""
    text = (text or "").strip()[:2000]
    return f"\n\nConsigne du parent pour cette fois, à suivre en priorité (sans sortir du format demandé) :\n{text}" if text else ""


def goal_text(test: dict) -> str:
    """Ce que l'élève prépare : une interro, ou les révisions des vacances."""
    if test.get("holiday"):
        return f"à la reprise des cours de {test['subject']} le {_fr_date(test['date'])}, avec ses révisions des {test['holiday']}"
    return f"à une interrogation de {test['subject']} le {_fr_date(test['date'])}"


HOLIDAY_SUBJECTS_PER_RUN = 2  # matières préparées au plus par passage pendant les vacances (quota Claude)


class RevisionService:
    """Traitement IA et notifications pour un enfant."""

    def __init__(self, settings: Settings, child: Child, notify: Callable[[str, str], list[str]],
                 ask: Callable[..., str] = ai.ask_claude):
        self.settings = settings
        self.child = child
        self.notify = notify
        self.ask = ask
        self.library = CourseLibrary(settings.data_dir, child.id)
        self.tests_path = Path(settings.data_dir) / "revision" / child.id / "tests.json"
        self.questions_dir = self.tests_path.parent / "questions"
        self.lock = threading.Lock()

    @property
    def level(self) -> str:
        """Niveau réglé pour l'enfant (⚙ Réglages > Enfants), sinon celui de config.yaml."""
        return getattr(self.child, "level", "") or self.settings.revision_level

    # ---- état des interros suivies
    def tests_state(self) -> dict[str, dict]:
        return _read_json(self.tests_path, {})

    def _save_tests(self, state: dict) -> None:
        _write_json(self.tests_path, state)

    def fiche(self, key: str) -> dict | None:
        path = self.questions_dir / f"{_slug(key)}.fiche.json"
        return _read_json(path, None) if path.exists() else None

    def _course_material(self, test: dict) -> tuple[list[dict], str]:
        """Cours servant à préparer une interro : photos du parent d'abord, puis la matière."""
        photos = [f for f in self.library.photos_for(test["key"]) if f["summary"]]
        keys = {f["key"] for f in photos}
        since = test.get("since") or ""  # révisions de vacances : cours vus depuis la reprise précédente
        courses = photos + [f for f in self.library.for_subject(test["subject"])
                            if f["summary"] and f["key"] not in keys and f["date"] >= since][:12 if since else 8]
        parts = []
        for f in courses:
            head = (f"### Photo du cours — {f['name']}" if f.get("kind") == "photo"
                    else f"### Cours du {_fr_date(f['date'])} — {f['name']}")
            body = f["summary"]
            if f.get("kind") == "texte":
                try:
                    body = self.library.path_of(f).read_text(encoding="utf-8")[:8000] + "\n\n" + body
                except OSError:
                    pass
            parts.append(f"{head}\n{body}")
        return courses, "\n\n".join(parts)

    def generate_fiche(self, test: dict, consigne: str = "") -> dict:
        """Fiche de préparation de l'interro, sur le modèle de la fiche d'histoire de Matthieu."""
        courses, text = self._course_material(test)
        prompt = FICHE_PROMPT.format(
            name=self.child.display_name, level=self.level, subject=test["subject"],
            goal=goal_text(test), description=test.get("description") or "rien de précisé",
            instructions=consigne_text(consigne),
            courses=text or "(Aucun cours récupéré : fais une fiche à partir de la description de "
                                         "l'interro et du programme habituel de ce niveau, et dis-le dans la problématique.)",
        )
        fiche = parse_fiche(self.ask(prompt, data_dir=self.settings.data_dir))
        fiche.update({"courses_used": len(courses), "made_at": _now(), "consigne": (consigne or "").strip()[:2000]})
        self.questions_dir.mkdir(parents=True, exist_ok=True)
        _write_json(self.questions_dir / f"{_slug(test['key'])}.fiche.json", fiche)
        state = self.tests_state()
        state.setdefault(test["key"], {}).update({"fiche_at": _now(), "fiche_error": None})
        self._save_tests(state)
        return fiche

    # ---- mode S'entraîner
    def _training_path(self, key: str) -> Path:
        return self.questions_dir / f"{_slug(key)}.entrainement.json"

    def training(self, key: str) -> dict | None:
        path = self._training_path(key)
        return _read_json(path, None) if path.exists() else None

    def generate_training(self, test: dict, consigne: str = "") -> dict:
        from . import training

        courses, text = self._course_material(test)
        prompt = training.PROMPT.format(
            name=self.child.display_name, level=self.level, subject=test["subject"],
            goal=goal_text(test), description=test.get("description") or "rien de précisé",
            instructions=consigne_text(consigne),
            courses=text or "(Aucun cours récupéré : appuie-toi sur la description de l'interro et le programme habituel.)",
        )
        data = training.parse(self.ask(prompt, data_dir=self.settings.data_dir))
        data.update({"made_at": _now(), "courses_used": len(courses), "subject": test["subject"], "date": test["date"],
                     "consigne": (consigne or "").strip()[:2000]})
        self.questions_dir.mkdir(parents=True, exist_ok=True)
        _write_json(self._training_path(test["key"]), {**data, "attempts": []})
        state = self.tests_state()
        state.setdefault(test["key"], {}).update({"training_at": _now(), "training_error": None})
        self._save_tests(state)
        return data

    def save_attempt(self, key: str, result: dict, answers: list[str]) -> None:
        data = self.training(key)
        if data is None:
            return
        data.setdefault("attempts", []).append({**result, "answers": answers, "at": _now()})
        data["attempts"] = data["attempts"][-50:]
        _write_json(self._training_path(key), data)

    def clear_attempts(self, key: str) -> int:
        """Efface les résultats d'entraînement d'une interro (ex. essais faits par un parent)."""
        data = self.training(key)
        if data is None:
            return 0
        n = len(data.get("attempts", []))
        data["attempts"] = []
        _write_json(self._training_path(key), data)
        return n

    def grade(self, key: str, ex: str, answers: list[str]) -> dict:
        from . import training

        data = self.training(key)
        if data is None or ex not in training.BY_ID:
            raise KeyError(ex)
        if ex == "redaction":
            ask = lambda prompt: self.ask(prompt, data_dir=self.settings.data_dir)
            result = training.grade_redaction(data, answers, ask, self.child.display_name,
                                              self.level, data.get("subject", ""))
        else:
            result = training.grade_auto(data, ex, answers)
        self.save_attempt(key, result, answers)
        return result

    def _notify_ready(self, test: dict) -> None:
        state = self.tests_state().get(test["key"], {})
        if test.get("holiday"):
            return  # une matière après l'autre : pas une notification à chaque fois
        ready = [label for label, k in (("fiche", "fiche_at"), ("exercices", "training_at")) if state.get(k)]
        if not ready:
            return
        try:
            self.notify(f"{self.child.display_name} : {' et '.join(ready)} de {test['subject']} prêts",
                        f"Interro du {_fr_date(test['date'])}." + self._link())
        except Exception:
            log.exception("Notification de préparation impossible")

    def prepare(self, test: dict, consigne: str = "", what: str = "tout") -> None:
        """Fiche puis interro blanche ; une erreur sur la fiche n'empêche pas les questions.
        what : « tout », « fiche » ou « exercices » ; consigne : demande ponctuelle du parent pour cette fois."""
        subject = test["subject"].split(">")[-1].strip().capitalize()
        do_fiche = what in ("tout", "fiche") and self.child.fiches
        do_training = what in ("tout", "exercices") and self.child.entrainement
        if not (do_fiche or do_training):
            return
        with TRACKER.task(f"{'Révisions' if test.get('holiday') else 'Interro'} de {subject} ({self.child.display_name})", total=do_fiche + do_training) as t:
            if do_fiche:
                t.step("Fiche de révision")
            try:
                if do_fiche:
                    self.generate_fiche(test, consigne)
            except Exception as exc:
                log.warning("Fiche impossible pour %s : %s", test["key"], exc)
                state = self.tests_state()
                state.setdefault(test["key"], {})["fiche_error"] = str(exc)
                self._save_tests(state)
            if not do_training:
                self._notify_ready(test)
                return
            t.step("Exercices pour s'entraîner")
            try:
                self.generate_training(test, consigne)
            except Exception as exc:
                state = self.tests_state()
                state.setdefault(test["key"], {})["training_error"] = str(exc)
                self._save_tests(state)
                raise
            finally:
                self._notify_ready(test)

    def questions_text(self, key: str) -> str | None:
        path = self.questions_dir / f"{_slug(key)}.md"
        return path.read_text(encoding="utf-8") if path.exists() else None

    # ---- traitement complet
    def process(self, tests: list[dict], today: dt.date, holiday: list[dict] | None = None,
                until: dt.date | None = None) -> None:
        """holiday : révisions de chaque matière pendant les vacances (vacances.program) ;
        until : les interros sont préparées en avance jusqu'à cette date (semaine de la rentrée)."""
        if not self.lock.acquire(blocking=False):
            log.info("Préparation des révisions déjà en cours pour %s", self.child.id)
            return
        try:
            with TRACKER.task(f"Révisions de {self.child.display_name}", total=3) as t:
                t.step("Interros à venir")
                self._notify_new_tests(tests, today)
                if ai.available(self.settings.data_dir) or self.ask is not ai.ask_claude:
                    t.step("Résumés des nouveaux cours")
                    self.summarize_pending()
                    t.step("Fiches et interros blanches")
                    self._prepare_questions(tests, today, until)
                    self._prepare_holiday(holiday or [], today)
                else:
                    log.info("Claude non configuré : pas de résumé ni de questions")
        finally:
            self.lock.release()

    def run_locked(self, label: str, fn: Callable[[], Any]) -> None:
        """Lance une préparation demandée depuis l'appli, après celle en cours s'il y en a une."""
        with TRACKER.task(label) as t:
            if not self.lock.acquire(blocking=False):
                t.wait(f"En attente : une autre préparation est en cours pour {self.child.display_name}")
                self.lock.acquire()
            try:
                t.run("En cours")
                fn()
            finally:
                self.lock.release()

    def _notify_new_tests(self, tests: list[dict], today: dt.date) -> None:
        state = self.tests_state()
        new = [t for t in tests if t["key"] not in state]
        for t in tests:
            entry = state.setdefault(t["key"], {"first_seen": _now()})
            entry.update({k: t[k] for k in ("date", "subject", "description", "sources")})
        if new:
            lines = [f"- {_fr_date(t['date'])} : {t['subject']}" + (f" — {_short(t['description'])}" if t["description"] else "")
                     for t in new]
            title = f"{self.child.display_name} : {'nouvelle interro' if len(new) == 1 else f'{len(new)} nouvelles interros'}"
            text = "\n".join(lines) + self._link()
            try:
                self.notify(title, text)
                for t in new:
                    state[t["key"]]["notified_at"] = _now()
            except Exception:
                log.exception("Notification des interros impossible")
        self._save_tests(state)

    def summarize_pending(self) -> int:
        todo = self.library.pending()[: self.settings.ai_max_per_run]
        if not todo:
            return 0
        with TRACKER.task(f"Résumés des cours de {self.child.display_name}", total=len(todo)) as task:
            return self._summarize(todo, task)

    def _summarize(self, todo: list[dict], task) -> int:
        done = 0
        for i, entry in enumerate(todo, 1):
            task.step(f"{entry['subject'].split('>')[-1].strip().capitalize()} · « {entry['name']} » ({i}/{len(todo)})")
            path = self.library.path_of(entry)
            kind = entry.get("kind") or "pdf"
            image = kind in ("image", "photo")
            text = path.read_text(encoding="utf-8") if kind == "texte" else "" if image else pdf_text(path)
            scanned = image or (kind == "pdf" and len(text) < 200)
            if image:
                body = (f"\nLe cours est une image ({'photo prise au téléphone' if kind == 'photo' else 'pièce jointe'}) : "
                        f"lis le fichier « {path.name} » du dossier courant (texte, schémas, cartes, frises).")
            elif scanned:
                body = f"\nLe texte n'a pas pu être extrait : lis le fichier « {path.name} » du dossier courant."
            else:
                body = f"\n--- COURS ---\n{text[:MAX_PDF_TEXT]}\n--- FIN DU COURS ---"
            prompt = SUMMARY_PROMPT.format(
                name=self.child.display_name, level=self.level,
                subject=entry["subject"], date=_fr_date(entry["date"]),
                file=(f"écrit par le professeur dans le cahier de textes : « {entry['name']} »" if kind == "texte"
                      else f"photo « {entry['name']} »" if kind == "photo" else f"fichier « {entry['name']} »"),
                context=f"\nCahier de textes : {entry['context']}" if entry.get("context") else "",
                body=body, instructions="",
            )
            try:
                entry["summary"] = self.ask(prompt, data_dir=self.settings.data_dir,
                                            files_dir=path.parent, allow_read=scanned)
                entry["summarized_at"] = _now()
                entry["error"] = None
                done += 1
            except Exception as exc:
                log.warning("Résumé impossible pour %s : %s", entry["name"], exc)
                entry["error"] = str(exc)
            self.library.save()
        return done

    def _prepare_holiday(self, program: list[dict], today: dt.date) -> None:
        """Fiche et exercices des matières sans interro, quelques-unes par passage, une fois
        que tous leurs cours sont résumés. Sans cours récupéré, rien n'est inventé."""
        ready = [r["test"] for r in program if not r["exam"] and r["files"]
                 and all(f.get("summary") or f.get("error") for f in r["files"])
                 and any(f.get("summary") for f in r["files"])]
        self._prepare_questions(ready, today, limit=HOLIDAY_SUBJECTS_PER_RUN,
                                until=max((dt.date.fromisoformat(t["date"]) for t in ready), default=None))

    def _prepare_questions(self, tests: list[dict], today: dt.date, until: dt.date | None = None,
                           limit: int | None = None) -> None:
        last = today + dt.timedelta(days=self.settings.questions_days_before)
        horizon = max(last, until or last).isoformat()
        started = 0
        state = self.tests_state()
        for t in tests:
            entry = state.get(t["key"], {})
            done = ((not self.child.fiches or entry.get("fiche_at"))
                    and (not self.child.entrainement or entry.get("training_at")))
            if t["date"] > horizon or done or entry.get("prepared_on") == today.isoformat():
                continue
            if limit is not None and started >= limit:
                break
            started += 1
            state.setdefault(t["key"], {})["prepared_on"] = today.isoformat()  # pas de nouvel essai avant demain
            self._save_tests(state)
            try:
                self.prepare(t)
            except Exception as exc:
                log.warning("Questions impossibles pour %s : %s", t["key"], exc)
                state = self.tests_state()
                state.setdefault(t["key"], {})["questions_error"] = str(exc)
                self._save_tests(state)

    def generate_questions(self, test: dict) -> str:
        photos = [f for f in self.library.photos_for(test["key"]) if f["summary"]]
        photo_keys = {f["key"] for f in photos}
        courses = photos + [f for f in self.library.for_subject(test["subject"])
                            if f["summary"] and f["key"] not in photo_keys][:8]
        if courses:
            summaries = "\n\n".join(
                (f"### Photo du cours ajoutée par le parent pour cette interro — {f['name']}" if f.get("kind") == "photo"
                 else f"### Cours du {_fr_date(f['date'])} — {f['name']}") + f"\n{f['summary']}" for f in courses)
        else:
            summaries = ("(Aucun cours PDF disponible pour cette matière : appuie-toi sur la description "
                         "de l'interro et sur le programme habituel de ce niveau, en le signalant.)")
        prompt = QUESTIONS_PROMPT.format(
            name=self.child.display_name, level=self.level, subject=test["subject"],
            date=_fr_date(test["date"]), description=test.get("description") or "rien de précisé",
            summaries=summaries,
        )
        text = self.ask(prompt, data_dir=self.settings.data_dir)
        self.questions_dir.mkdir(parents=True, exist_ok=True)
        (self.questions_dir / f"{_slug(test['key'])}.md").write_text(text, encoding="utf-8")

        state = self.tests_state()
        entry = state.setdefault(test["key"], {k: test.get(k) for k in ("date", "subject", "description")})
        entry.update({"questions_at": _now(), "questions_error": None, "courses_used": len(courses)})
        self._save_tests(state)
        try:
            self.notify(
                f"{self.child.display_name} : fiche et interro blanche de {test['subject']} prêtes",
                f"Interro du {_fr_date(test['date'])}. Questions préparées à partir de "
                f"{len(courses)} cours." + self._link(),
            )
        except Exception:
            log.exception("Notification des questions impossible")
        return text

    def add_photo(self, test: dict, name: str, content: bytes) -> dict:
        """Photo d'un cours prise au téléphone, rattachée à une interro."""
        ext = image_ext(content)
        if not ext:
            raise ValueError("Ce fichier n'est pas une image JPEG, PNG, GIF ou WebP")
        content, ext = _shrink(content, ext)
        n = len(self.library.photos_for(test["key"])) + 1
        label = f"Photo {n} — {name}" if name else f"Photo {n}"
        key = hashlib.sha1(content).hexdigest()[:16]
        self.library.add(subject=test["subject"], date=dt.date.fromisoformat(test["date"]), name=label, content=content,
                         source="photo", kind="photo", ext=ext, extra={"test_key": test["key"]})
        self.library.save()
        return self.library.get(key)

    def _link(self) -> str:
        base = self.settings.public_url
        return f"\n{base.rstrip('/')}/revision/{self.child.id}" if base else ""


def _fr_date(iso: str) -> str:
    from .summary import format_day

    return format_day(dt.date.fromisoformat(iso[:10]))


def _short(text: str, limit: int = 100) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"
