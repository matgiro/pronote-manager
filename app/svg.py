"""Schémas SVG écrits par Claude (figures de géométrie, schémas de sciences…).

Le SVG est affiché tel quel dans les pages : on ne garde que des éléments de dessin
et des attributs de présentation (pas de script, d'événements, de liens ni d'images
externes).
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET

SVG_NS = "http://www.w3.org/2000/svg"
TAGS = {"svg", "g", "line", "polyline", "polygon", "rect", "circle", "ellipse", "path", "text", "tspan",
        "title", "defs", "marker", "lineargradient", "radialgradient", "stop"}
ATTRS = {"viewbox", "width", "height", "x", "y", "x1", "y1", "x2", "y2", "cx", "cy", "r", "rx", "ry",
         "points", "d", "fill", "stroke", "stroke-width", "stroke-dasharray", "stroke-linecap",
         "stroke-linejoin", "fill-opacity", "stroke-opacity", "opacity", "font-size", "font-weight",
         "font-family", "font-style", "text-anchor", "dominant-baseline", "transform", "id",
         "marker-end", "marker-start", "markerwidth", "markerheight", "refx", "refy", "orient",
         "markerunits", "offset", "stop-color", "stop-opacity", "dx", "dy", "preserveaspectratio",
         "class", "letter-spacing"}
_URL_OK = re.compile(r"^\s*url\(#[\w-]+\)\s*$")
BLOCK = re.compile(r"```svg\s*\n(.*?)```", re.S | re.I)
MAX_LEN = 40_000


def _local(name: str) -> str:
    return name.rsplit("}", 1)[-1].lower()


def sanitize(text: str | None) -> str:
    """SVG sûr à insérer dans une page, ou "" s'il n'est pas lisible."""
    text = (text or "").strip()
    if not text or len(text) > MAX_LEN:
        return ""
    start = text.lower().find("<svg")
    end = text.lower().rfind("</svg>")
    if start < 0 or end < 0:
        return ""
    text = text[start:end + 6]
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return ""
    if _local(root.tag) != "svg":
        return ""

    def clean(el: ET.Element) -> ET.Element | None:
        tag = _local(el.tag)
        if tag not in TAGS:
            return None
        out = ET.Element(tag)
        for key, value in el.attrib.items():
            k = _local(key)
            if k not in ATTRS:
                continue
            if "url(" in value and not _URL_OK.match(value):
                continue
            if any(bad in value.lower() for bad in ("javascript:", "expression(", "<")):
                continue
            out.set(k, value)
        out.text = el.text
        for child in el:
            c = clean(child)
            if c is not None:
                c.tail = child.tail
                out.append(c)
        return out

    svg = clean(root)
    svg.set("xmlns", SVG_NS)
    if not svg.get("viewbox") and svg.get("width") and svg.get("height"):
        svg.set("viewbox", f"0 0 {svg.get('width')} {svg.get('height')}")
    for k in ("width", "height"):
        svg.attrib.pop(k, None)  # s'adapte à la largeur de la page
    svg.set("class", "schema")
    out = ET.tostring(svg, encoding="unicode", short_empty_elements=True)
    # ElementTree écrit les attributs en minuscules : SVG attend viewBox, refX… (sensible à la casse)
    for low, real in (("viewbox", "viewBox"), ("markerwidth", "markerWidth"), ("markerheight", "markerHeight"),
                      ("refx", "refX"), ("refy", "refY"), ("markerunits", "markerUnits"),
                      ("preserveaspectratio", "preserveAspectRatio"), ("lineargradient", "linearGradient"),
                      ("radialgradient", "radialGradient")):
        out = re.sub(rf"(?<=[\s<])({low})(?=[\s=>/])", real, out)
        out = out.replace(f"</{low}>", f"</{real}>")
    return out


def split_blocks(text: str) -> tuple[str, list[str]]:
    """Remplace les blocs ```svg``` d'un texte Markdown par des repères @@SVGn@@."""
    schemas: list[str] = []

    def repl(m: re.Match) -> str:
        schemas.append(sanitize(m.group(1)))
        return f"\n\n@@SVG{len(schemas) - 1}@@\n\n"

    return BLOCK.sub(repl, text or ""), schemas
