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
            context: str = "", source: str = "cours") -> bool:
        key = hashlib.sha1(content).hexdigest()[:16]
        if key in self.data["files"]:
            return False
        safe = re.sub(r"[^\w.\-]+", "_", name, flags=re.UNICODE).strip("_") or "cours.pdf"
        rel = f"{_slug(subject)}/{date.isoformat()}_{safe}"
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        self.data["files"][key] = {
            "key": key, "subject": subject, "date": date.isoformat(), "name": name,
            "path": rel, "context": context, "source": source, "added_at": _now(),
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


def _is_pdf(att: Any) -> bool:
    return getattr(att, "type", 1) == 1 and str(getattr(att, "name", "")).lower().endswith(".pdf")


def _week_contents(client: Any, week: int) -> dict[str, Any]:
    """Contenus du cahier de textes d'une semaine, par id de cours (1 requête)."""
    from pronotepy.dataClasses import LessonContent

    data = {"domaine": {"_T": 8, "V": f"[{week}..{week}]"}}
    response = client.post("PageCahierDeTexte", 89, data)
    out = {}
    for item in response["dataSec"]["data"]["ListeCahierDeTextes"]["V"]:
        contents = item.get("listeContenus", {}).get("V") or []
        if contents:
            out[item["cours"]["V"]["N"]] = LessonContent(client, contents[0])
    return out


def harvest_courses(client: Any, library: CourseLibrary, today: dt.date, days: int,
                    week_contents: Callable[[Any, int], dict] | None = None) -> int:
    """Télécharge les PDF des cours passés. Les semaines de plus de 15 jours
    déjà parcourues ne sont pas redemandées. Renvoie le nombre de nouveaux PDF."""
    week_contents = week_contents or _week_contents
    start = today - dt.timedelta(days=days)
    added = 0
    done = set(library.data.get("weeks_done", []))
    recent_limit = today - dt.timedelta(days=15)

    monday = start - dt.timedelta(days=start.weekday())
    while monday <= today:
        sunday = monday + dt.timedelta(days=6)
        week_id = monday.isoformat()
        if week_id in done and sunday < recent_limit:
            monday += dt.timedelta(days=7)
            continue
        try:
            lessons = {l.id: l for l in client.lessons(monday, sunday)}
            contents = week_contents(client, client.get_week(monday)) if lessons else {}
        except Exception as exc:
            log.warning("Cahier de textes indisponible pour la semaine du %s : %s", week_id, exc)
            monday += dt.timedelta(days=7)
            continue
        for lesson_id, content in contents.items():
            lesson = lessons.get(lesson_id)
            if lesson is None:
                continue
            context = " — ".join(x for x in (content.title, content.description) if x)
            for att in content.files:
                if not _is_pdf(att):
                    continue
                try:
                    data = att.data
                except Exception as exc:
                    log.warning("PDF %s non téléchargé : %s", att.name, exc)
                    continue
                if data[:4] != b"%PDF":
                    continue
                added += library.add(subject=_subject(lesson), date=lesson.start.date(),
                                     name=att.name, content=data, context=context)
        done.add(week_id)
        monday += dt.timedelta(days=7)

    # PDF joints aux devoirs (fiches de révision, polycopiés…)
    try:
        for hw in client.homework(start, today + dt.timedelta(days=21)):
            for att in getattr(hw, "files", []) or []:
                if _is_pdf(att):
                    data = att.data
                    if data[:4] == b"%PDF":
                        added += library.add(subject=_subject(hw), date=hw.date, name=att.name,
                                             content=data, context=" ".join((hw.description or "").split()),
                                             source="devoir")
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
Voici un cours de {subject} du {date} (fichier « {file} »).{context}

Fais une fiche de révision en français, en Markdown, d'une page au plus :
- **L'essentiel** en 2 ou 3 phrases ;
- les notions, définitions et formules clés (formules en texte lisible) ;
- les méthodes ou exemples types à savoir refaire ;
- les pièges ou erreurs fréquentes s'il y en a.
Reste fidèle au cours, n'invente rien qui n'y est pas. Réponds uniquement avec la fiche.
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

    # ---- état des interros suivies
    def tests_state(self) -> dict[str, dict]:
        return _read_json(self.tests_path, {})

    def _save_tests(self, state: dict) -> None:
        _write_json(self.tests_path, state)

    def questions_text(self, key: str) -> str | None:
        path = self.questions_dir / f"{_slug(key)}.md"
        return path.read_text(encoding="utf-8") if path.exists() else None

    # ---- traitement complet
    def process(self, tests: list[dict], today: dt.date) -> None:
        if not self.lock.acquire(blocking=False):
            log.info("Préparation des révisions déjà en cours pour %s", self.child.id)
            return
        try:
            self._notify_new_tests(tests, today)
            if ai.available(self.settings.data_dir) or self.ask is not ai.ask_claude:
                self.summarize_pending()
                self._prepare_questions(tests, today)
            else:
                log.info("Claude non configuré : pas de résumé ni de questions")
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
        done = 0
        for entry in self.library.pending()[: self.settings.ai_max_per_run]:
            path = self.library.path_of(entry)
            text = pdf_text(path)
            scanned = len(text) < 200
            body = (f"\nLe texte n'a pas pu être extrait : lis le fichier « {path.name} » du dossier courant."
                    if scanned else f"\n--- COURS ---\n{text[:MAX_PDF_TEXT]}\n--- FIN DU COURS ---")
            prompt = SUMMARY_PROMPT.format(
                name=self.child.display_name, level=self.settings.revision_level,
                subject=entry["subject"], date=_fr_date(entry["date"]), file=entry["name"],
                context=f"\nCahier de textes : {entry['context']}" if entry.get("context") else "",
                body=body,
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

    def _prepare_questions(self, tests: list[dict], today: dt.date) -> None:
        horizon = (today + dt.timedelta(days=self.settings.questions_days_before)).isoformat()
        state = self.tests_state()
        for t in tests:
            entry = state.get(t["key"], {})
            if t["date"] > horizon or entry.get("questions_at"):
                continue
            try:
                self.generate_questions(t)
            except Exception as exc:
                log.warning("Questions impossibles pour %s : %s", t["key"], exc)
                state = self.tests_state()
                state.setdefault(t["key"], {})["questions_error"] = str(exc)
                self._save_tests(state)

    def generate_questions(self, test: dict) -> str:
        courses = [f for f in self.library.for_subject(test["subject"]) if f["summary"]][:8]
        if courses:
            summaries = "\n\n".join(f"### Cours du {_fr_date(f['date'])} — {f['name']}\n{f['summary']}" for f in courses)
        else:
            summaries = ("(Aucun cours PDF disponible pour cette matière : appuie-toi sur la description "
                         "de l'interro et sur le programme habituel de ce niveau, en le signalant.)")
        prompt = QUESTIONS_PROMPT.format(
            name=self.child.display_name, level=self.settings.revision_level, subject=test["subject"],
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
                f"{self.child.display_name} : interro blanche de {test['subject']} prête",
                f"Interro du {_fr_date(test['date'])}. Questions préparées à partir de "
                f"{len(courses)} cours." + self._link(),
            )
        except Exception:
            log.exception("Notification des questions impossible")
        return text

    def _link(self) -> str:
        base = self.settings.public_url
        return f"\n{base.rstrip('/')}/revision/{self.child.id}" if base else ""


def _fr_date(iso: str) -> str:
    from .summary import format_day

    return format_day(dt.date.fromisoformat(iso[:10]))


def _short(text: str, limit: int = 100) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"
