"""Mode « S'entraîner » : quatre exercices de niveau croissant pour préparer une interro,
corrigés seulement quand l'élève valide.

1. QCM (/10)
2. Texte à trous avec choix proposés (/10)
3. Texte à trous sans choix (/10)
4. Questions où l'on répond par des phrases (/20) : le fond est noté par Claude,
   la forme (majuscule, point final) par l'appli, comme le demande la consigne.
"""

from __future__ import annotations

import json
import re
import unicodedata
from typing import Any, Callable

BLANK = "___"

EXERCISES = [
    {"id": "qcm", "level": 1, "title": "QCM", "max": 10,
     "help": "Choisis la bonne réponse pour chaque question."},
    {"id": "trous_choix", "level": 2, "title": "Texte à trous avec choix", "max": 10,
     "help": "Complète chaque phrase en choisissant le bon mot."},
    {"id": "trous_libres", "level": 3, "title": "Texte à trous sans aide", "max": 10,
     "help": "Complète chaque phrase avec le mot qui manque."},
    {"id": "redaction", "level": 4, "title": "Questions : réponds par des phrases", "max": 20,
     "help": "Réponds à chaque question par une ou deux phrases complètes, "
             "qui commencent par une majuscule et finissent par un point."},
]
BY_ID = {e["id"]: e for e in EXERCISES}

PROMPT = """Tu prépares {name}, élève de {level}, à une interrogation de {subject} le {date}.
Ce que dit Pronote sur cette interro : {description}

Voici le contenu des cours de {subject} à réviser :

{courses}

Prépare un entraînement en 4 niveaux, uniquement sur ce qui est dans ces cours, au niveau {level}.
Réponds UNIQUEMENT avec un objet JSON, sans texte autour, de cette forme :
{{
  "qcm": [{{"question": "…", "choix": ["…", "…", "…", "…"], "reponse": 0, "explication": "Une phrase."}}],
  "trous_choix": [{{"phrase": "En 622, Mohammed part à ___ : c'est l'Hégire.", "choix": ["Médine", "La Mecque", "Bagdad"],
                    "reponse": "Médine"}}],
  "trous_libres": [{{"phrase": "Le livre sacré de l'Islam est le ___.", "reponses": ["Coran"], "indice": "un mot"}}],
  "redaction": [{{"question": "Pourquoi Mohammed part-il à Médine en 622 ?",
                  "elements": ["il est rejeté par les habitants de La Mecque", "c'est l'Hégire"],
                  "exemple": "Mohammed part à Médine en 622 car il est rejeté par les habitants de La Mecque : c'est l'Hégire."}}]
}}
Règles :
- "qcm" : exactement 10 questions, 4 choix, "reponse" = numéro du bon choix (0 à 3), bonnes réponses à des places variées ;
- "trous_choix" : exactement 10 phrases avec UN seul trou noté ___, 3 ou 4 choix dont la bonne réponse ;
- "trous_libres" : exactement 10 autres phrases avec UN seul trou ___, "reponses" = les écritures acceptées (1 à 3 mots) ;
- "redaction" : exactement 5 questions de cours, "elements" = 1 à 3 idées attendues, "exemple" = une réponse modèle en phrases ;
- tout en français, du plus facile au plus difficile dans chaque niveau.{instructions}"""

GRADE_PROMPT = """Tu corriges les réponses de {name}, élève de {level}, à des questions de {subject}.
La consigne était : « Réponds par des phrases complètes, avec une majuscule et un point. »
Pour chaque question, note le FOND sur 2,5 (par demi-points) d'après les idées attendues,
et dis si la réponse est une phrase complète (avec un verbe, pas seulement quelques mots).
La majuscule et le point sont vérifiés à part : ne les compte pas dans le fond.

{items}

Réponds UNIQUEMENT avec un objet JSON :
{{"notes": [{{"n": 1, "fond": 2.0, "phrase_complete": true, "commentaire": "Une phrase gentille et utile pour progresser."}}]}}"""


class TrainingError(ValueError):
    pass


def _json_object(text: str) -> dict:
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise TrainingError("La réponse de Claude ne contient pas d'exercices")
    try:
        data = json.loads(text[start:end + 1])
    except ValueError as exc:
        raise TrainingError(f"Réponse de Claude illisible : {exc}") from None
    if not isinstance(data, dict):
        raise TrainingError("Réponse de Claude inattendue")
    return data


def _blank(phrase: str) -> str:
    """Un seul trou par phrase, toujours écrit ___."""
    return re.sub(r"_{2,}|\.{3,}|…", BLANK, str(phrase or ""), count=1)


def parse(text: str) -> dict:
    """Réponse de Claude -> entraînement validé (les éléments mal formés sont écartés)."""
    data = _json_object(text)
    out: dict[str, list] = {"qcm": [], "trous_choix": [], "trous_libres": [], "redaction": []}
    for q in data.get("qcm") or []:
        choix = [str(c) for c in q.get("choix") or []] if isinstance(q, dict) else []
        try:
            rep = int(q.get("reponse"))
        except (TypeError, ValueError):
            continue
        if q.get("question") and 2 <= len(choix) <= 5 and 0 <= rep < len(choix):
            out["qcm"].append({"question": str(q["question"]), "choix": choix, "reponse": rep,
                               "explication": str(q.get("explication") or "")})
    for q in data.get("trous_choix") or []:
        if not isinstance(q, dict):
            continue
        phrase, choix, rep = _blank(q.get("phrase")), [str(c) for c in q.get("choix") or []], str(q.get("reponse") or "")
        if BLANK in phrase and rep and rep in choix:
            out["trous_choix"].append({"phrase": phrase, "choix": choix, "reponse": rep})
    for q in data.get("trous_libres") or []:
        if not isinstance(q, dict):
            continue
        phrase = _blank(q.get("phrase"))
        reps = [str(r) for r in (q.get("reponses") or ([q["reponse"]] if q.get("reponse") else [])) if str(r).strip()]
        if BLANK in phrase and reps:
            out["trous_libres"].append({"phrase": phrase, "reponses": reps, "indice": str(q.get("indice") or "")})
    for q in data.get("redaction") or []:
        if isinstance(q, dict) and q.get("question"):
            out["redaction"].append({"question": str(q["question"]),
                                     "elements": [str(e) for e in q.get("elements") or []],
                                     "exemple": str(q.get("exemple") or "")})
    for key, n in (("qcm", 10), ("trous_choix", 10), ("trous_libres", 10), ("redaction", 5)):
        out[key] = out[key][:n]
        if not out[key]:
            raise TrainingError(f"Exercice « {BY_ID[key]['title']} » manquant dans la réponse de Claude")
    return out


def public(training: dict, ex: str) -> list[dict]:
    """Ce que voit l'élève : jamais les réponses."""
    items = training.get(ex) or []
    if ex == "qcm":
        return [{"question": q["question"], "choix": q["choix"]} for q in items]
    if ex == "trous_choix":
        return [{"avant": q["phrase"].split(BLANK, 1)[0], "apres": q["phrase"].split(BLANK, 1)[1],
                 "choix": sorted(q["choix"], key=lambda c: c.lower())} for q in items]
    if ex == "trous_libres":
        return [{"avant": q["phrase"].split(BLANK, 1)[0], "apres": q["phrase"].split(BLANK, 1)[1],
                 "indice": q.get("indice", "")} for q in items]
    return [{"question": q["question"]} for q in items]


def _norm(text: str) -> str:
    text = unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode().lower()
    text = re.sub(r"[^a-z0-9]+", " ", text).strip()
    return re.sub(r"^(le|la|les|l|un|une|des|du|de|d) ", "", text)


def _scale(points: float, count: int, maximum: int) -> float:
    return round(points * maximum / count * 2) / 2 if count else 0


def grade_auto(training: dict, ex: str, answers: list[str]) -> dict:
    """Correction des niveaux 1 à 3 (réponses fermées)."""
    items = training[ex]
    details, good = [], 0
    for i, q in enumerate(items):
        given = answers[i] if i < len(answers) else ""
        if ex == "qcm":
            ok = given.isdigit() and int(given) == q["reponse"]
            details.append({"ok": ok, "question": q["question"],
                            "donne": q["choix"][int(given)] if given.isdigit() and int(given) < len(q["choix"]) else "",
                            "attendu": q["choix"][q["reponse"]], "explication": q.get("explication", "")})
        elif ex == "trous_choix":
            ok = given == q["reponse"]
            details.append({"ok": ok, "question": q["phrase"], "donne": given, "attendu": q["reponse"]})
        else:
            ok = bool(given.strip()) and _norm(given) in {_norm(r) for r in q["reponses"]}
            details.append({"ok": ok, "question": q["phrase"], "donne": given, "attendu": " / ".join(q["reponses"])})
        good += ok
    maximum = BY_ID[ex]["max"]
    return {"ex": ex, "score": _scale(good, len(items), maximum), "max": maximum,
            "good": good, "count": len(items), "details": details}


def form_check(answer: str) -> dict:
    """Ce que la consigne demande et que l'appli vérifie elle-même."""
    text = answer.strip()
    first = next((c for c in text if c.isalpha()), "")
    return {"majuscule": bool(first) and first.isupper(), "point": text.endswith((".", "!", "?", "…"))}


def grade_redaction(training: dict, answers: list[str], ask: Callable[[str], str], name: str, level: str,
                    subject: str) -> dict:
    """Niveau 4, sur 20 : par question 2,5 pts de fond (Claude), 0,5 phrase complète (Claude),
    0,5 majuscule et 0,5 point (appli)."""
    items = training["redaction"]
    answers = [(answers[i] if i < len(answers) else "").strip() for i in range(len(items))]
    blocks = []
    for i, (q, a) in enumerate(zip(items, answers), 1):
        blocks.append(f"Question {i} : {q['question']}\nIdées attendues : {' ; '.join(q['elements']) or 'voir le cours'}\n"
                      f"Réponse de l'élève : {a or '(pas de réponse)'}")
    notes: dict[int, dict] = {}
    if any(answers):
        data = _json_object(ask(GRADE_PROMPT.format(name=name, level=level, subject=subject, items="\n\n".join(blocks))))
        for n in data.get("notes") or []:
            try:
                notes[int(n.get("n"))] = n
            except (TypeError, ValueError, AttributeError):
                continue
    details, total = [], 0.0
    per_question = 20 / len(items)
    for i, (q, a) in enumerate(zip(items, answers), 1):
        if not a:
            details.append({"ok": False, "question": q["question"], "donne": "", "points": 0, "sur": per_question,
                            "attendu": q["exemple"], "commentaire": "Pas de réponse.", "forme": {}})
            continue
        n = notes.get(i, {})
        try:
            fond = max(0.0, min(2.5, round(float(n.get("fond", 0)) * 2) / 2))
        except (TypeError, ValueError):
            fond = 0.0
        forme = {**form_check(a), "phrase_complete": bool(n.get("phrase_complete"))}
        points = fond + 0.5 * sum(forme.values())
        points = points * per_question / 4
        total += points
        details.append({"ok": points >= per_question * 0.75, "question": q["question"], "donne": a,
                        "points": round(points * 2) / 2, "sur": per_question, "fond": fond, "forme": forme,
                        "attendu": q["exemple"], "commentaire": str(n.get("commentaire") or "")})
    return {"ex": "redaction", "score": round(total * 2) / 2, "max": 20, "count": len(items), "details": details,
            "good": sum(d["ok"] for d in details)}


class ParentCode:
    """Code parent pour voir les réponses : seulement son empreinte est gardée sur le serveur."""

    def __init__(self, data_dir) -> None:
        from pathlib import Path

        self.path = Path(data_dir) / "code-parent.json"

    def _load(self) -> dict:
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    @staticmethod
    def _hash(code: str, salt: str) -> str:
        import hashlib

        return hashlib.pbkdf2_hmac("sha256", code.encode(), salt.encode(), 100_000).hex()

    def is_set(self) -> bool:
        return bool(self._load().get("hash"))

    def check(self, code: str) -> bool:
        import hmac

        data = self._load()
        if not data.get("hash") or not code:
            return False
        return hmac.compare_digest(self._hash(code.strip(), data["salt"]), data["hash"])

    def set(self, code: str, old: str = "") -> None:
        import secrets

        code = code.strip()
        if not re.fullmatch(r"[0-9]{4,8}", code):
            raise ValueError("Le code parent doit faire 4 à 8 chiffres")
        if self.is_set() and not self.check(old):
            raise ValueError("Ancien code parent incorrect")
        salt = secrets.token_hex(8)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps({"salt": salt, "hash": self._hash(code, salt)}), encoding="utf-8")
