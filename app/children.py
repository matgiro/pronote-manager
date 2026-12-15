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

from .config import Child, Settings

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


class ChildrenStore:
    def __init__(self, data_dir: Path):
        self.path = Path(data_dir) / "children.json"
        self._lock = threading.Lock()

    def load(self) -> dict[str, dict[str, Any]]:
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}

    def apply(self, settings: Settings) -> None:
        """Applique les réglages enregistrés aux enfants de la configuration."""
        saved = self.load()
        for child in settings.children:
            values = saved.get(child.id)
            if values:
                _apply(child, values)

    def save(self, settings: Settings, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        by_id = {c.id: c for c in settings.children}
        with self._lock:
            saved = self.load()
            for item in items:
                child = by_id.get(str(item.get("id")))
                if child is None:
                    raise ValueError(f"Enfant inconnu : {item.get('id')}")
                values = {k: str(item.get(k) or "").strip() for k in FIELDS}
                if not values["first_name"]:
                    raise ValueError("Le prénom est obligatoire")
                url = values["pronote_url"]
                if url and not url.startswith(("http://", "https://")):
                    raise ValueError(f"Adresse Pronote invalide pour {values['first_name']} : elle doit commencer par https://")
                if values["ent"] and values["ent"] not in {c["value"] for c in ent_choices()}:
                    raise ValueError(f"ENT inconnu : {values['ent']}")
                saved[child.id] = values
                _apply(child, values)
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


def public(settings: Settings) -> list[dict[str, Any]]:
    return [
        {"id": c.id, "first_name": c.first_name or c.display_name, "last_name": c.last_name,
         "ent": c.ent or "", "pronote_url": c.pronote_url, "revision": c.revision}
        for c in settings.children
    ]
