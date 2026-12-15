"""Appel à Claude via Claude Code (`claude -p`), avec le jeton d'abonnement.

Le jeton vient de `claude setup-token` (abonnement Claude, pas de clé API).
Il est lu dans <data_dir>/settings.json (clé « claude_token », enregistrée par
la page Réglages du résumé des discussions) ou dans CLAUDE_CODE_OAUTH_TOKEN.
Il n'est jamais affiché ni renvoyé par l'application. Une clé ANTHROPIC_API_KEY
fonctionne aussi.

Si le module app.claude (résumé des discussions) est présent, c'est lui qui
fait l'appel : un seul mécanisme Claude dans l'application.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

log = logging.getLogger(__name__)


class AIError(RuntimeError):
    pass


def _stored(data_dir: Path | None) -> dict:
    if not data_dir:
        return {}
    try:
        return json.loads((Path(data_dir) / "settings.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _token(data_dir: Path | None) -> str | None:
    token = _stored(data_dir).get("claude_token") or os.environ.get("CLAUDE_CODE_OAUTH_TOKEN")
    return token.strip() if token else None


def available(data_dir: Path | None = None) -> bool:
    has_cli = shutil.which(os.environ.get("CLAUDE_BIN", "claude")) is not None
    return has_cli and bool(_token(data_dir) or os.environ.get("ANTHROPIC_API_KEY"))


def ask_claude(
    prompt: str,
    *,
    data_dir: Path | None = None,
    files_dir: Path | None = None,
    allow_read: bool = False,
    model: str | None = None,
    timeout: int = 600,
) -> str:
    """Envoie `prompt` à Claude et renvoie la réponse texte.

    `files_dir` devient le dossier de travail ; avec `allow_read`, Claude peut
    y lire des fichiers (utile pour un PDF scanné sans texte extractible).
    """
    try:
        from . import claude as shared  # module du résumé des discussions
    except ImportError:
        shared = None
    if shared is not None and data_dir is not None:
        try:
            cfg = shared.ClaudeSettings(data_dir).config()
            return shared.ask(prompt, cfg, files_dir=files_dir, allow_read=allow_read)
        except shared.ClaudeError as exc:
            raise AIError(str(exc)) from exc

    env = dict(os.environ)
    token = _token(data_dir)
    if token:
        env["CLAUDE_CODE_OAUTH_TOKEN"] = token
    elif not env.get("ANTHROPIC_API_KEY"):
        raise AIError("Jeton Claude absent (CLAUDE_CODE_OAUTH_TOKEN ou data/claude_token)")

    home = env.get("HOME")
    if home:
        Path(home).mkdir(parents=True, exist_ok=True)  # /data/claude-home dans le conteneur
    cmd = [os.environ.get("CLAUDE_BIN", "claude"), "-p", "--output-format", "text"]
    if allow_read:
        cmd += ["--allowedTools", "Read", "--max-turns", "20"]
    model = model or _stored(data_dir).get("model") or os.environ.get("CLAUDE_MODEL")
    if model:
        cmd += ["--model", model]

    try:
        with tempfile.TemporaryDirectory() as empty:
            cwd = str(files_dir) if (allow_read and files_dir) else empty
            proc = subprocess.run(
                cmd, input=prompt, capture_output=True, text=True, timeout=timeout, cwd=cwd, env=env,
            )
    except FileNotFoundError as exc:
        raise AIError("Claude Code n'est pas installé dans le conteneur") from exc
    except subprocess.TimeoutExpired as exc:
        raise AIError(f"Claude n'a pas répondu en {timeout} s") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[-300:]
        raise AIError(f"Claude a échoué (code {proc.returncode}) : {detail}")
    answer = proc.stdout.strip()
    if not answer:
        raise AIError("Réponse vide de Claude")
    return answer
