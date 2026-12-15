"""Connexion à Pronote par QR code, sans passer par l'ENT ni EduConnect.

Comme l'application mobile Pronote : dans Pronote (navigateur), le parent affiche un QR code
avec un code à 4 chiffres. On le lit une seule fois ; Pronote donne alors un jeton qui sert
aux connexions suivantes et change à chaque connexion (on l'enregistre à chaque fois).

Les jetons sont dans <data_dir>/pronote-tokens.json (lisible seulement par l'appli).
"""

from __future__ import annotations

import io
import json
import logging
import os
import threading
import uuid as uuid_mod
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

DEVICE_NAME = "Pronote manager"


class QRCodeError(ValueError):
    pass


class TokenStore:
    def __init__(self, data_dir: Path):
        self.path = Path(data_dir) / "pronote-tokens.json"
        self._lock = threading.Lock()

    def _load(self) -> dict[str, dict[str, Any]]:
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}

    def _write(self, data: dict[str, dict[str, Any]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        os.chmod(tmp, 0o600)
        tmp.replace(self.path)

    def get(self, child_id: str) -> dict[str, Any] | None:
        entry = self._load().get(child_id)
        return entry if entry and entry.get("password") else None

    def uuid(self, child_id: str) -> str:
        """Identifiant d'appareil propre à chaque enfant ; ne doit jamais changer."""
        with self._lock:
            data = self._load()
            entry = data.setdefault(child_id, {})
            if not entry.get("uuid"):
                entry["uuid"] = str(uuid_mod.uuid4())
                self._write(data)
            return entry["uuid"]

    def save(self, child_id: str, credentials: dict[str, Any]) -> None:
        with self._lock:
            data = self._load()
            entry = data.setdefault(child_id, {})
            entry.update({k: v for k, v in credentials.items() if v is not None})
            self._write(data)

    def forget(self, child_id: str) -> None:
        with self._lock:
            data = self._load()
            entry = data.get(child_id) or {}
            data[child_id] = {"uuid": entry["uuid"]} if entry.get("uuid") else {}
            self._write(data)

    def status(self, child_id: str) -> bool:
        return self.get(child_id) is not None


def decode_image(image: bytes) -> dict[str, Any]:
    """Lit le QR code Pronote dans une capture d'écran ou une photo."""
    try:
        import zxingcpp
        from PIL import Image
    except ImportError as exc:  # pragma: no cover - dépendances manquantes
        raise QRCodeError("Lecture de QR code indisponible (zxing-cpp / Pillow manquants)") from exc
    try:
        img = Image.open(io.BytesIO(image))
        img.load()
    except Exception:
        raise QRCodeError("Ce fichier n'est pas une image lisible") from None
    results = zxingcpp.read_barcodes(img.convert("RGB"))
    for result in results:
        try:
            return parse(result.text)
        except QRCodeError:
            continue
    raise QRCodeError("Aucun QR code Pronote trouvé dans l'image : recadre-la sur le QR code et réessaie")


def parse(text: str) -> dict[str, Any]:
    try:
        data = json.loads(text)
    except (TypeError, json.JSONDecodeError):
        raise QRCodeError("Ce QR code n'est pas un QR code Pronote") from None
    if not isinstance(data, dict) or not all(k in data for k in ("login", "jeton", "url")):
        raise QRCodeError("Ce QR code n'est pas un QR code Pronote")
    return data


def register(child, qr_code: dict[str, Any], pin: str, store: TokenStore, client_cls=None):
    """Première connexion avec le QR code ; enregistre le jeton pour les suivantes."""
    import pronotepy

    pin = (pin or "").strip()
    if not (pin.isdigit() and len(pin) == 4):
        raise QRCodeError("Le code de confirmation doit faire 4 chiffres")
    cls = client_cls or pronotepy.ParentClient
    try:
        client = cls.qrcode_login(qr_code, pin, store.uuid(child.id), device_name=DEVICE_NAME)
    except pronotepy.QRCodeDecryptError:
        raise QRCodeError("Code à 4 chiffres incorrect") from None
    except Exception as exc:
        raise QRCodeError(
            f"Pronote a refusé le QR code ({type(exc).__name__}). Il n'est valable que quelques minutes : "
            "génères-en un nouveau et réessaie."
        ) from None
    if not client.logged_in:
        raise QRCodeError("Pronote a refusé le QR code")
    store.save(child.id, client.export_credentials())
    return client


def token_client(child, store: TokenStore, client_cls=None):
    """Connexion avec le jeton enregistré, ou None s'il n'y en a pas."""
    creds = store.get(child.id)
    if not creds:
        return None
    import pronotepy

    cls = client_cls or pronotepy.ParentClient
    args = {k: creds.get(k) for k in ("pronote_url", "username", "password", "uuid", "client_identifier")}
    try:
        client = cls.token_login(**args, device_name=DEVICE_NAME)
    except Exception as exc:
        log.warning("Jeton Pronote refusé pour %s : %s", child.id, exc)
        raise RuntimeError(
            "La connexion par QR code a expiré : refais-la dans ⚙ Réglages > Enfants"
        ) from None
    if not client.logged_in:
        raise RuntimeError("La connexion par QR code a expiré : refais-la dans ⚙ Réglages > Enfants")
    store.save(child.id, client.export_credentials())  # le jeton change à chaque connexion
    return client
