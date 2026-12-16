"""Mise en forme très simple du texte renvoyé par Claude (titres « ## » et listes « - »)."""

from __future__ import annotations

import re

from markupsafe import Markup, escape


def _inline(text: str) -> str:
    html = str(escape(text))
    return re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", html)


def mini_markdown(text: str | None) -> Markup:
    out: list[str] = []
    in_list = False
    for raw in (text or "").splitlines():
        line = raw.strip()
        item = re.match(r"^[-*•]\s+(.*)", line)
        if item:
            if not in_list:
                out.append("<ul>")
                in_list = True
            out.append(f"<li>{_inline(item.group(1))}</li>")
            continue
        if in_list:
            out.append("</ul>")
            in_list = False
        if not line:
            continue
        heading = re.match(r"^#{1,6}\s+(.*)", line)
        if heading:
            out.append(f"<h4>{_inline(heading.group(1))}</h4>")
        else:
            out.append(f"<p>{_inline(line)}</p>")
    if in_list:
        out.append("</ul>")
    return Markup("\n".join(out))


def section(text: str | None, title: str) -> str:
    """Contenu de la section « ## title » (sans le titre), ou chaîne vide."""
    match = re.search(rf"^#+\s*{re.escape(title)}\s*$(.*?)(?=^#+\s|\Z)", text or "",
                      flags=re.MULTILINE | re.DOTALL | re.IGNORECASE)
    return match.group(1).strip() if match else ""


def fr_datetime(value: str | None) -> str:
    """« 2026-12-15T16:38:00+01:00 » -> « 15/12 à 16h38 »."""
    if value and len(value) == 10 and value[4] == "-":
        return f"{value[8:10]}/{value[5:7]}"
    if not value or len(value) < 16:
        return value or ""
    return f"{value[8:10]}/{value[5:7]} à {value[11:13]}h{value[14:16]}"
