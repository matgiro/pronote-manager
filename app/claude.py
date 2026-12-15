"""Résumé des discussions Pronote avec Claude, comme pour l'appli Rameur.

Mode par défaut : Claude Code en ligne de commande (`claude -p`) avec l'abonnement Claude
(jeton `claude setup-token` collé dans ⚙ Réglages) : rien n'est facturé à l'usage.
Mode optionnel : si une clé API Anthropic est enregistrée, appel direct de l'API (payant).

Les réglages sont gardés sur le serveur (data/settings.json) et les secrets ne sont jamais
renvoyés au navigateur. Les résumés sont mis en cache selon le contenu résumé : Claude n'est
rappelé que quand un nouveau message arrive.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

MODELS = ["sonnet", "opus", "haiku"]
API_MODELS = {"sonnet": "claude-sonnet-5-5", "opus": "claude-opus-5-5", "haiku": "claude-haiku-5-5"}
CLAUDE_BIN = os.environ.get("CLAUDE_BIN", "claude")
TIMEOUT_S = int(os.environ.get("CLAUDE_TIMEOUT_S", "600"))
# Claude Code doit seulement répondre en texte : aucun outil (fichiers, commandes, web)
NO_TOOLS = ["Bash", "Edit", "Write", "MultiEdit", "NotebookEdit", "Read", "Glob", "Grep",
            "WebFetch", "WebSearch", "Task", "TodoWrite"]


class ClaudeError(RuntimeError):
    pass


# ---------- Réglages ----------

class ClaudeSettings:
    def __init__(self, data_dir: Path):
        self.path = Path(data_dir) / "settings.json"
        self._lock = threading.Lock()

    def load(self) -> dict[str, Any]:
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}

    def config(self) -> dict[str, str]:
        """Réglages effectifs : appli d'abord, puis variables d'environnement."""
        s = self.load()
        return {
            "token": s.get("claude_token") or os.environ.get("CLAUDE_CODE_OAUTH_TOKEN", ""),
            "api_key": s.get("api_key") or os.environ.get("ANTHROPIC_API_KEY", ""),
            "model": s.get("model") or os.environ.get("CLAUDE_MODEL", "sonnet"),
        }

    def public(self) -> dict[str, Any]:
        """Vue sans secret pour la page Réglages."""
        s = self.load()
        cfg = self.config()

        def shown(key: str, env: str) -> str | None:
            if s.get(key):
                return "…" + s[key][-4:]
            return "défini dans CasaOS" if os.environ.get(env) else None

        return {
            "claude_token": shown("claude_token", "CLAUDE_CODE_OAUTH_TOKEN"),
            "api_key": shown("api_key", "ANTHROPIC_API_KEY"),
            "model": cfg["model"],
            "mode": "api" if cfg["api_key"] else "abonnement",
            "models": MODELS,
        }

    def update(self, claude_token: str | None = None, api_key: str | None = None,
               model: str | None = None) -> dict[str, Any]:
        """None = inchangé ; chaîne vide = effacer."""
        with self._lock:
            s = self.load()
            for key, value, prefix, label in (
                ("claude_token", claude_token, "sk-ant-oat", "un jeton « claude setup-token » (sk-ant-oat…)"),
                ("api_key", api_key, "sk-ant-api", "une clé API Anthropic (sk-ant-api…)"),
            ):
                if value is None:
                    continue
                value = value.strip()
                if not value:
                    s.pop(key, None)
                elif not value.startswith(prefix):
                    raise ClaudeError(f"Ça ne ressemble pas à {label}")
                else:
                    s[key] = value
            if model in MODELS:
                s["model"] = model
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(s, indent=1), encoding="utf-8")
            os.chmod(tmp, 0o600)
            tmp.replace(self.path)
        return self.public()


# ---------- Appel de Claude ----------

def ask(prompt: str, cfg: dict[str, str], system: str = "",
        files_dir: Path | None = None, allow_read: bool = False) -> str:
    """Envoie `prompt` à Claude et renvoie sa réponse texte.

    `cfg` vient de `ClaudeSettings(data_dir).config()`. Avec `files_dir` et `allow_read`,
    Claude Code est lancé dans ce dossier et peut seulement y lire des fichiers (mode
    abonnement uniquement)."""
    if cfg.get("api_key") and not allow_read:
        return _via_api(prompt, cfg, system)
    return _via_cli(prompt, cfg, system, files_dir, allow_read)


def _via_cli(prompt: str, cfg: dict[str, str], system: str,
             files_dir: Path | None = None, allow_read: bool = False) -> str:
    env = dict(os.environ)
    env.pop("ANTHROPIC_API_KEY", None)  # sinon Claude Code facturerait l'API au lieu de l'abonnement
    if cfg.get("token"):
        env["CLAUDE_CODE_OAUTH_TOKEN"] = cfg["token"]
    append = "Réponds directement dans ta réponse texte. N'utilise aucun outil et n'écris aucun fichier."
    if system:
        append = system + "\n" + append
    if allow_read and files_dir:
        append = system or "Réponds directement dans ta réponse texte. Tu peux seulement lire des fichiers."
        blocked = [t for t in NO_TOOLS if t not in ("Read", "Glob", "Grep")]
        turns = "20"
    else:
        blocked, turns = NO_TOOLS, "3"
    args = [CLAUDE_BIN, "-p", "--output-format", "json", "--model", cfg.get("model") or "sonnet",
            "--max-turns", turns, "--append-system-prompt", append, "--disallowedTools", *blocked]
    # Par défaut, dossier vide : Claude Code n'a accès à aucun fichier du serveur
    with tempfile.TemporaryDirectory(prefix="pronote-claude-") as tmp:
        cwd = str(files_dir) if (allow_read and files_dir) else tmp
        try:
            proc = subprocess.run(args, input=prompt, capture_output=True, text=True,
                                  cwd=cwd, env=env, timeout=TIMEOUT_S)
        except FileNotFoundError:
            raise ClaudeError(f"Claude Code introuvable sur le serveur (« {CLAUDE_BIN} »)") from None
        except subprocess.TimeoutExpired:
            raise ClaudeError(f"Claude n'a pas répondu en {TIMEOUT_S // 60} min") from None
    try:
        res = json.loads(proc.stdout)
    except json.JSONDecodeError:
        detail = (proc.stderr or proc.stdout).strip()[:300] or "réponse vide"
        raise ClaudeError(f"Claude Code (code {proc.returncode}) : {detail}") from None
    if res.get("is_error") or proc.returncode != 0:
        msg = str(res.get("result") or res.get("subtype") or proc.stderr).strip()
        if any(w in msg.lower() for w in ("auth", "login", "401", "token", "credit")):
            raise ClaudeError(f"Claude n'est pas connecté à ton abonnement : vérifie le jeton dans "
                              f"⚙ Réglages ({msg[:150]})")
        raise ClaudeError(f"Claude Code : {msg[:300]}")
    return str(res.get("result") or "").strip()


def _via_api(prompt: str, cfg: dict[str, str], system: str) -> str:
    import anthropic

    model = API_MODELS.get(cfg.get("model") or "sonnet", cfg.get("model") or "claude-sonnet-5-5")
    client = anthropic.Anthropic(api_key=cfg["api_key"])
    kwargs: dict[str, Any] = {"system": system} if system else {}
    if model != "claude-haiku-5-5":
        # En cas de refus du modèle, l'API relance automatiquement sur un modèle de secours
        kwargs |= {"betas": ["server-side-fallback-2026-07-01"], "fallbacks": "default"}
    try:
        response = client.beta.messages.create(
            model=model,
            max_tokens=16000,
            messages=[{"role": "user", "content": prompt}],
            **kwargs,
        )
    except anthropic.AuthenticationError:
        raise ClaudeError("Clé API refusée : vérifie-la dans ⚙ Réglages") from None
    except anthropic.RateLimitError:
        raise ClaudeError("Limite de l'API Anthropic atteinte, réessaie plus tard") from None
    except anthropic.APIStatusError as exc:
        raise ClaudeError(f"API Anthropic ({exc.status_code}) : {exc.message}") from None
    except anthropic.APIConnectionError:
        raise ClaudeError("API Anthropic injoignable depuis le serveur") from None
    if response.stop_reason == "refusal":
        raise ClaudeError("Claude a refusé de résumer ce contenu")
    return "".join(b.text for b in response.content if b.type == "text").strip()


def test(cfg: dict[str, str]) -> str:
    """Bouton « Tester » des Réglages."""
    ask("Réponds juste OK", cfg)
    return "api" if cfg.get("api_key") else "abonnement"


# ---------- Résumés des discussions ----------

SYSTEM = """Tu aides un parent à suivre la messagerie Pronote de ses enfants (collège, lycée).
On te donne les discussions récentes (messages des professeurs, de la vie scolaire, de
l'administration, et les réponses du parent signées « Moi »). Fais un résumé en français,
clair et court, pour un parent pressé qui le lit sur son téléphone.
- Ne parle que de ce qui est écrit dans les messages ; n'invente rien.
- Donne les dates, heures, montants et documents demandés quand ils sont dans les messages.
- Écris du texte simple : titres précédés de « ## », listes précédées de « - », pas de tableau."""

CHILD_FORMAT = """Format attendu :
## En bref
2 à 4 phrases sur ce qui compte le plus.
## À faire
- une ligne par action pour le parent ou l'enfant (répondre, signer, payer, apporter…), avec l'échéance. Écris « Rien à faire. » s'il n'y a rien.
## À noter
- dates, sorties, absences de professeurs, changements, informations utiles. Omets cette partie s'il n'y a rien.
## Discussion par discussion
- « Objet » (auteur, date du dernier message) : une phrase. Marque [non lu] les discussions avec des messages non lus."""


def discussions_text(discussions: list[dict]) -> str:
    blocks = []
    for d in discussions:
        head = f"### Discussion « {d['subject']} »"
        if d.get("unread"):
            head += f" — {d['unread']} message(s) non lu(s)"
        lines = [head]
        for m in d.get("messages", []):
            lines.append(f"[{m['date'].replace('T', ' ')}] {m['author']} :\n{m['content']}")
        blocks.append("\n\n".join(lines))
    return "\n\n".join(blocks)


def child_prompt(child_name: str, discussions: list[dict], today: str, days: int) -> str:
    return (f"Date du jour : {today}\nEnfant : {child_name}\n"
            f"Discussions Pronote des {days} derniers jours ({len(discussions)}) :\n\n"
            f"{discussions_text(discussions)}\n\n{CHILD_FORMAT}")


def discussion_prompt(child_name: str, discussion: dict, today: str) -> str:
    return (f"Date du jour : {today}\nEnfant : {child_name}\n\n{discussions_text([discussion])}\n\n"
            "Résume cette discussion en 3 à 6 lignes : de quoi il s'agit, ce qui est demandé "
            "et pour quand, et si une réponse du parent est attendue.")


class SummaryCache:
    """Résumés déjà calculés, indexés par l'empreinte du texte envoyé à Claude."""

    def __init__(self, data_dir: Path, keep: int = 200):
        self.path = Path(data_dir) / "summaries.json"
        self.keep = keep
        self._lock = threading.Lock()

    @staticmethod
    def key(prompt: str, cfg: dict[str, str]) -> str:
        mode = "api" if cfg.get("api_key") else "cli"
        return hashlib.sha256(f"{mode}|{cfg.get('model')}|{prompt}".encode()).hexdigest()

    def _load(self) -> dict[str, Any]:
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}

    def get(self, key: str) -> dict | None:
        with self._lock:
            return self._load().get(key)

    def put(self, key: str, value: dict) -> None:
        with self._lock:
            data = self._load()
            data[key] = value
            if len(data) > self.keep:  # on garde les plus récents
                data = dict(sorted(data.items(), key=lambda kv: kv[1].get("at", ""))[-self.keep:])
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self.path)
