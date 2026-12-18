"""Réglages des enfants modifiables depuis ⚙ Réglages (prénom, nom, ENT, adresse Pronote).

Ils sont enregistrés dans <data_dir>/children.json et remplacent, pour chaque enfant, les
valeurs de config.yaml. Les identifiants ENT, eux, restent dans les variables d'environnement.
"""

from __future__ import annotations

import functools
import inspect
import json
import threading
from pathlib import Path
from typing import Any

from .config import FEATURES, Child, Settings, set_features

FIELDS = ("first_name", "last_name", "ent", "pronote_url")

# Noms lisibles des ENT les plus courants (les autres s'affichent sous leur nom pronotepy)
ENT_LABELS = {
    "ent_auvergnerhonealpe": "Auvergne-Rhône-Alpes (ENT AURA)",
    "laclasse_lyon": "Lyon (laclasse.com)",
    "laclasse_educonnect": "Lyon (laclasse.com, ÉduConnect)",
    "monbureaunumerique": "Grand Est (Mon Bureau Numérique)",
    "ile_de_france": "Île-de-France (Mon Lycée)",
    "paris_classe_numerique": "Paris Classe Numérique",
    "occitanie_montpellier": "Occitanie (Montpellier)",
    "occitanie_toulouse_edu": "Occitanie (Toulouse)",
    "ent_hdf": "Hauts-de-France",
    "eclat_bfc": "Bourgogne-Franche-Comté (Eclat)",
    "l_normandie": "Normandie",
    "ent_elyco": "Pays de la Loire (e-lyco)",
    "lyceeconnecte_aquitaine": "Nouvelle-Aquitaine (Lycée connecté)",
}


def ent_choices() -> list[dict[str, str]]:
    """ENT reconnus par pronotepy, plus « aucun » (connexion directe à Pronote)."""
    try:
        from pronotepy import ent as ent_module

        names = sorted(
            n for n in dir(ent_module)
            if not n.startswith("_")
            and (isinstance(getattr(ent_module, n), functools.partial) or inspect.isfunction(getattr(ent_module, n)))
        )
    except Exception:  # pronotepy absent (tests) : liste réduite
        names = sorted(ENT_LABELS)
    choices = [{"value": "", "label": "Aucun (identifiants Pronote directs)"}]
    known = [n for n in names if n in ENT_LABELS]
    others = [n for n in names if n not in ENT_LABELS]
    choices += [{"value": n, "label": ENT_LABELS[n]} for n in sorted(known, key=ENT_LABELS.get)]
    choices += [{"value": n, "label": n} for n in others]
    return choices


LEVELS = ("collège", "lycée")


def guess_level(child: Child) -> str:
    if child.level in LEVELS:
        return child.level
    return "lycée" if "lyc" in (child.id + child.pronote_url).lower() else "collège"


def _slug(text: str) -> str:
    import re
    import unicodedata

    plain = "".join(c for c in unicodedata.normalize("NFD", text.lower()) if unicodedata.category(c) != "Mn")
    return re.sub(r"[^a-z0-9]+", "-", plain).strip("-") or "enfant"


class ChildrenStore:
    """children.json : réglages des enfants de config.yaml, enfants ajoutés (« added ») et
    enfants retirés (« removed ») depuis ⚙ Réglages."""

    def __init__(self, data_dir: Path):
        self.path = Path(data_dir) / "children.json"
        self._lock = threading.Lock()

    def load(self) -> dict[str, dict[str, Any]]:
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}

    def apply(self, settings: Settings) -> None:
        """Applique les réglages enregistrés : valeurs modifiées, enfants ajoutés ou retirés."""
        saved = self.load()
        known = {c.id for c in settings.children}
        for cid, values in saved.items():
            if values.get("added") and cid not in known and not values.get("removed"):
                settings.children.append(Child(id=cid, display_name=values.get("first_name") or cid,
                                               pronote_url=values.get("pronote_url") or ""))
        settings.children[:] = [c for c in settings.children if not (saved.get(c.id) or {}).get("removed")] \
            or settings.children[:1]
        for child in settings.children:
            values = saved.get(child.id)
            if values:
                _apply(child, values)

    def save(self, settings: Settings, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """items : un dict par enfant ; sans « id » = nouvel enfant ; « removed »: true = à retirer."""
        with self._lock:
            saved = self.load()
            by_id = {c.id: c for c in settings.children}
            kept = [i for i in items if not i.get("removed")]
            if not kept:
                raise ValueError("Il faut garder au moins un enfant")
            for item in items:
                cid = str(item.get("id") or "")
                if item.get("removed"):
                    if cid in by_id:
                        saved[cid] = {**saved.get(cid, {}), "removed": True}
                    continue
                values = {k: str(item.get(k) or "").strip() for k in FIELDS}
                if not values["first_name"]:
                    raise ValueError("Le prénom est obligatoire")
                url = values["pronote_url"]
                if url and not url.startswith(("http://", "https://")):
                    raise ValueError(f"Adresse Pronote invalide pour {values['first_name']} : elle doit commencer par https://")
                if cid not in by_id and not url:
                    raise ValueError(f"Indique l'adresse Pronote de {values['first_name']}")
                if values["ent"] and values["ent"] not in {c["value"] for c in ent_choices()}:
                    raise ValueError(f"ENT inconnu : {values['ent']}")
                current = by_id.get(cid)
                level = str(item.get("level") or (guess_level(current) if current else "collège"))
                if level not in LEVELS:
                    raise ValueError(f"Niveau inconnu pour {values['first_name']} : {level}")
                old = bool(item["revision"]) if "revision" in item else None
                for name in FEATURES:
                    if name in item:
                        values[name] = bool(item[name])
                    elif old is not None:
                        values[name] = old
                    else:
                        values[name] = bool(current and getattr(current, name))
                values.update(level=level, revision=any(values[n] for n in FEATURES))
                if cid not in by_id:  # nouvel enfant
                    base = _slug(values["first_name"])
                    cid, n = base, 2
                    while cid in by_id or cid in saved:
                        cid, n = f"{base}-{n}", n + 1
                    values["added"] = True
                    child = Child(id=cid, display_name=values["first_name"], pronote_url=url)
                    settings.children.append(child)
                    by_id[cid] = child
                elif saved.get(cid, {}).get("added"):
                    values["added"] = True
                saved[cid] = values
                _apply(by_id[cid], values)
            removed = {cid for cid, v in saved.items() if v.get("removed")}
            settings.children[:] = [c for c in settings.children if c.id not in removed]
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(saved, ensure_ascii=False, indent=1), encoding="utf-8")
            tmp.replace(self.path)
        return public(settings)


def _apply(child: Child, values: dict[str, Any]) -> None:
    child.first_name = values.get("first_name") or child.first_name
    child.last_name = values.get("last_name", child.last_name)
    child.display_name = child.first_name or child.display_name
    child.ent = values.get("ent") or None
    if values.get("pronote_url"):
        child.pronote_url = values["pronote_url"]
    if child.last_name:
        child.child_name = None  # le nom + prénom suffisent pour choisir l'enfant
    if values.get("level") in LEVELS:
        child.level = values["level"]
    if any(n in values for n in FEATURES):
        set_features(child, *(values.get(n) for n in FEATURES))
    elif "revision" in values:  # réglages enregistrés avant les trois cases
        child.revision = bool(values["revision"])
        set_features(child)


def public(settings: Settings) -> list[dict[str, Any]]:
    return [
        {"id": c.id, "first_name": c.first_name or c.display_name, "last_name": c.last_name,
         "ent": c.ent or "", "pronote_url": c.pronote_url, "revision": c.revision, "level": guess_level(c),
         **{n: getattr(c, n) for n in FEATURES}}
        for c in settings.children
    ]
