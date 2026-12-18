"""Chargement de la configuration (config.yaml + variables d'environnement).

Les identifiants ne sont jamais écrits dans config.yaml : ils sont lus dans
l'environnement (fichier .env passé à Docker).
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml


FEATURES = ("cours", "fiches", "entrainement")


def set_features(child, cours=None, fiches=None, entrainement=None) -> None:
    """Options de révision d'un enfant. Une option non précisée reprend l'ancienne case unique « revision »."""
    for name, value in zip(FEATURES, (cours, fiches, entrainement)):
        setattr(child, name, bool(child.revision if value is None else value))
    child.revision = any(getattr(child, name) for name in FEATURES)


@dataclass
class Child:
    id: str
    display_name: str
    pronote_url: str
    ent: str | None = "ent_auvergnerhonealpe"
    child_name: str | None = None  # nom de l'enfant tel qu'affiché dans Pronote
    first_name: str = ""  # prénom (réglable dans ⚙ Réglages)
    last_name: str = ""   # nom de famille : sert à choisir l'enfant si le compte parent en a plusieurs
    credentials_prefix: str = "PRONOTE"
    revision: bool = False  # au moins une des trois options ci-dessous (calculé)
    level: str = ""          # « collège » ou « lycée » (réglable dans ⚙ Réglages)
    cours: bool | None = None         # cours récupérés et résumés, visibles par matière
    fiches: bool | None = None        # fiches de révision avant les interros
    entrainement: bool | None = None  # exercices « S'entraîner » avant les interros

    def __post_init__(self) -> None:
        set_features(self, self.cours, self.fiches, self.entrainement)

    @property
    def username(self) -> str:
        return _env(f"{self.credentials_prefix}_USERNAME")

    @property
    def password(self) -> str:
        return _env(f"{self.credentials_prefix}_PASSWORD")


@dataclass
class Notifications:
    ntfy_url: str | None = None  # ex. http://192.168.1.10:8090/pronote
    ntfy_token: str | None = None
    smtp_host: str | None = None
    smtp_port: int = 587
    smtp_user: str | None = None
    smtp_password: str | None = None
    mail_from: str | None = None
    mail_to: list[str] = field(default_factory=list)

    @property
    def ntfy_enabled(self) -> bool:
        return bool(self.ntfy_url)

    @property
    def mail_enabled(self) -> bool:
        return bool(self.smtp_host and self.mail_to)


@dataclass
class Settings:
    children: list[Child]
    timezone: str = "Europe/Paris"
    refresh_minutes: int = 30
    summary_time: str = "19:00"  # HH:MM, heure locale
    homework_days: int = 7
    grades_days: int = 14
    discussions_days: int = 30   # discussions dont le dernier message a moins de N jours
    discussions_max: int = 40    # nombre maximal de discussions examinées à chaque mise à jour
    informations_days: int = 14  # informations reçues depuis N jours
    informations_max: int = 40
    auto_summary: bool = True     # résumer les discussions avec Claude après chaque mise à jour
    data_dir: Path = Path("data")
    notifications: Notifications = field(default_factory=Notifications)
    # Préparation des interros (enfants avec revision: true)
    tests_days: int = 21             # interros repérées sur N jours
    courses_days: int = 0            # cours PDF récupérés sur N jours (0 = depuis la rentrée)
    questions_days_before: int = 4   # questions préparées N jours avant l'interro
    ai_max_per_run: int = 5          # résumés de PDF au plus par passage
    revision_level: str = "collège"
    public_url: str | None = None    # adresse du tableau de bord, pour les liens des notifications


def _env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise RuntimeError(f"Variable d'environnement manquante : {name}")
    return value


def load_settings(path: str | os.PathLike | None = None) -> Settings:
    path = Path(path or os.environ.get("PRONOTE_CONFIG", "config.yaml"))
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}

    children = [
        Child(
            id=str(c["id"]),
            display_name=c.get("display_name") or c.get("first_name") or str(c["id"]),
            first_name=str(c.get("first_name") or ""),
            last_name=str(c.get("last_name") or ""),
            pronote_url=c["pronote_url"],
            ent=c.get("ent", "ent_auvergnerhonealpe") or None,
            child_name=c.get("child_name") or None,
            credentials_prefix=c.get("credentials", "PRONOTE"),
            revision=bool(c.get("revision", False)),
            cours=c.get("cours"), fiches=c.get("fiches"), entrainement=c.get("entrainement"),
            level=str(c.get("level") or ""),
        )
        for c in raw.get("children", [])
    ]
    if not children:
        raise RuntimeError("config.yaml doit déclarer au moins un enfant")

    n = raw.get("notifications", {}) or {}
    mail_to = os.environ.get("MAIL_TO") or n.get("mail_to") or []
    if isinstance(mail_to, str):
        mail_to = [m.strip() for m in mail_to.split(",") if m.strip()]
    notifications = Notifications(
        ntfy_url=os.environ.get("NTFY_URL") or n.get("ntfy_url"),
        ntfy_token=os.environ.get("NTFY_TOKEN"),
        smtp_host=os.environ.get("SMTP_HOST") or n.get("smtp_host"),
        smtp_port=int(os.environ.get("SMTP_PORT") or n.get("smtp_port") or 587),
        smtp_user=os.environ.get("SMTP_USER"),
        smtp_password=os.environ.get("SMTP_PASSWORD"),
        mail_from=os.environ.get("MAIL_FROM") or n.get("mail_from"),
        mail_to=mail_to,
    )

    rev = raw.get("revision", {}) or {}
    return Settings(
        children=children,
        timezone=raw.get("timezone", "Europe/Paris"),
        refresh_minutes=int(raw.get("refresh_minutes", 30)),
        summary_time=str(raw.get("summary_time", "19:00")),
        homework_days=int(raw.get("homework_days", 7)),
        grades_days=int(raw.get("grades_days", 14)),
        discussions_days=int(raw.get("discussions_days", 30)),
        discussions_max=int(raw.get("discussions_max", 40)),
        informations_days=int(raw.get("informations_days", 14)),
        informations_max=int(raw.get("informations_max", 40)),
        auto_summary=bool(raw.get("auto_summary", True)),
        data_dir=Path(os.environ.get("PRONOTE_DATA_DIR") or raw.get("data_dir", "data")),
        notifications=notifications,
        tests_days=int(rev.get("tests_days", 21)),
        courses_days=int(rev.get("courses_days", 0)),
        questions_days_before=int(rev.get("questions_days_before", 4)),
        ai_max_per_run=int(rev.get("ai_max_per_run", 5)),
        revision_level=str(rev.get("level", "collège")),
        public_url=os.environ.get("PUBLIC_URL") or raw.get("public_url"),
    )
