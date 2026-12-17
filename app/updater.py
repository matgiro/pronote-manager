"""Mise à jour automatique de l'appli sur CasaOS.

Au démarrage, la commande CasaOS (deploy/docker-compose.casaos.yml) installe le
pronote-manager*.zip le plus récent déposé dans /DATA/AppData/pronote-manager.
L'appli peut donc se mettre à jour seule : elle télécharge le code de la branche
principale sur GitHub, l'enregistre sous ce nom, puis s'arrête ; Docker la relance
(restart: unless-stopped) et le nouveau zip est installé.
"""

from __future__ import annotations

import datetime as dt
import io
import json
import logging
import os
import threading
import zipfile
from pathlib import Path
from typing import Any

import requests

log = logging.getLogger(__name__)

REPO = os.environ.get("PRONOTE_REPO", "matgiro/pronote-manager")
BRANCH = os.environ.get("PRONOTE_BRANCH", "main")
CHECK_EVERY = dt.timedelta(hours=6)
NIGHT = range(3, 5)  # mise à jour automatique entre 3 h et 5 h


class UpdateError(Exception):
    pass


def installed_version() -> str | None:
    """Commit du code en place (fichier app/VERSION rempli par git archive / GitHub)."""
    try:
        text = (Path(__file__).parent / "VERSION").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return None if not text or text.startswith("$Format") else text


class Updater:
    def __init__(self, data_dir: Path, root: Path | None = None, now=None):
        self.root = Path(root or os.environ.get("PRONOTE_INSTALL_DIR", "/pm"))
        self.path = Path(data_dir) / "mise-a-jour.json"
        self.now = now or (lambda: dt.datetime.now(dt.timezone.utc))
        self._lock = threading.Lock()

    # ---------- état ----------

    @property
    def available(self) -> bool:
        """Seulement sur CasaOS : le code est dans <root>/app, installé depuis un zip."""
        return (self.root / "app").is_dir() and os.access(self.root, os.W_OK)

    def state(self) -> dict[str, Any]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        data.setdefault("auto", True)
        return data

    def _save(self, **values) -> dict[str, Any]:
        data = {**self.state(), **values}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        return data

    def public(self) -> dict[str, Any]:
        st = self.state()
        current = installed_version() or st.get("installed_sha")
        latest = st.get("latest_sha")
        return {
            "available": self.available, "auto": st["auto"],
            "current": current, "current_short": (current or "")[:7] or None,
            "latest": latest, "latest_short": (latest or "")[:7] or None,
            "latest_date": st.get("latest_date"), "latest_message": st.get("latest_message"),
            "checked_at": st.get("checked_at"), "error": st.get("error"),
            "installing": st.get("installing"),
            "new": bool(latest and latest != current and st.get("relation") == "ahead"),
            "relation": st.get("relation"),
        }

    def set_auto(self, auto: bool) -> dict[str, Any]:
        self._save(auto=bool(auto))
        return self.public()

    # ---------- GitHub ----------

    def check(self) -> dict[str, Any]:
        try:
            res = requests.get(f"https://api.github.com/repos/{REPO}/commits/{BRANCH}",
                               headers={"Accept": "application/vnd.github+json"}, timeout=20)
            res.raise_for_status()
            data = res.json()
        except (requests.RequestException, ValueError) as exc:
            self._save(checked_at=self.now().isoformat(timespec="minutes"), error=f"GitHub injoignable : {exc}")
            raise UpdateError(f"GitHub injoignable : {exc}") from None
        commit = data.get("commit") or {}
        latest, current = data.get("sha"), installed_version() or self.state().get("installed_sha")
        # Plus récente que la version en place ? (évite de revenir en arrière si le code
        # installé vient d'une branche pas encore fusionnée)
        relation = "identical" if latest == current else "ahead" if not current else self._compare(current, latest)
        self._save(latest_sha=latest, relation=relation, latest_date=(commit.get("committer") or {}).get("date"),
                   latest_message=(commit.get("message") or "").split("\n")[0][:200],
                   checked_at=self.now().isoformat(timespec="minutes"), error=None)
        return self.public()

    @staticmethod
    def _compare(current: str, latest: str) -> str:
        """« ahead » si `latest` contient `current` et plus ; « behind », « diverged » sinon."""
        try:
            res = requests.get(f"https://api.github.com/repos/{REPO}/compare/{current}...{latest}",
                               headers={"Accept": "application/vnd.github+json"}, timeout=20)
            res.raise_for_status()
            return res.json().get("status") or "unknown"
        except (requests.RequestException, ValueError):
            return "unknown"

    def install(self, restart: bool = True) -> dict[str, Any]:
        """Télécharge la branche principale, la dépose en pronote-manager-<commit>.zip et relance l'appli."""
        if not self.available:
            raise UpdateError("Mise à jour automatique possible seulement dans l'installation CasaOS")
        if not self._lock.acquire(blocking=False):
            raise UpdateError("Mise à jour déjà en cours")
        try:
            info = self.check()
            if info["relation"] == "identical":
                raise UpdateError("Déjà à jour")
            if info["relation"] == "behind":
                raise UpdateError("La version installée est plus récente que celle de GitHub (pas encore fusionnée) : rien à faire")
            sha = info["latest"]
            try:
                res = requests.get(f"https://codeload.github.com/{REPO}/zip/{sha}", timeout=120)
                res.raise_for_status()
            except requests.RequestException as exc:
                self._save(error=f"Téléchargement impossible : {exc}")
                raise UpdateError(f"Téléchargement impossible : {exc}") from None
            target = self.root / f"pronote-manager-{sha[:7]}.zip"
            _rezip(res.content, target, sha)
            for old in self.root.glob("pronote-manager*.zip"):
                if old != target:
                    old.unlink(missing_ok=True)
            os.utime(target)  # le plus récent : installé au prochain démarrage
            self._save(installing=sha, installed_sha=sha, error=None,
                       installed_at=self.now().isoformat(timespec="minutes"))
            log.info("Mise à jour %s téléchargée, redémarrage", sha[:7])
            if restart:
                threading.Timer(3, os._exit, [0]).start()  # Docker relance le conteneur
            return self.public()
        finally:
            self._lock.release()

    def tick(self, local_now: dt.datetime) -> None:
        """Appelé chaque heure : vérifie (toutes les 6 h) et installe la nuit si c'est activé."""
        if not self.available:
            return
        st = self.state()
        if st.get("installing") and st.get("installing") == installed_version():
            self._save(installing=None)
        last = st.get("checked_at")
        try:
            due = not last or self.now() - dt.datetime.fromisoformat(last) >= CHECK_EVERY
        except ValueError:
            due = True
        try:
            info = self.check() if due else self.public()
            if st["auto"] and info["new"] and local_now.hour in NIGHT and not st.get("installing"):
                self.install()
        except UpdateError as exc:
            log.warning("Mise à jour : %s", exc)


def _rezip(content: bytes, target: Path, sha: str) -> None:
    """Le zip de GitHub a pour dossier « <dépôt>-<commit>/ » : on le renomme en « pronote-manager/ »
    comme celui que la commande CasaOS attend, et on y inscrit le numéro de version."""
    src = zipfile.ZipFile(io.BytesIO(content))
    names = [n for n in src.namelist() if not n.endswith("/")]
    if not names or not any(n.split("/", 1)[-1] == "app/main.py" for n in names):
        raise UpdateError("Archive GitHub inattendue")
    tmp = target.with_suffix(".tmp")
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as out:
        for name in names:
            rel = name.split("/", 1)[1] if "/" in name else name
            if rel == "app/VERSION":
                continue
            out.writestr("pronote-manager/" + rel, src.read(name))
        out.writestr("pronote-manager/app/VERSION", sha + "\n")
    tmp.replace(target)
