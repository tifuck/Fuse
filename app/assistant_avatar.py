"""Assistant avatar specs: the small JSON the server stores and the page draws
(docs/assistant.md › Avatar). Every id comes from the shared catalog,
static/assistant/avatar/catalog.json, which static/assistant/avatar/render.js
reads too; normalize here mirrors its normalize there."""
from __future__ import annotations

import functools
import hashlib
import json
import re

from .config import ROOT

CATALOG = ROOT / "static" / "assistant" / "avatar" / "catalog.json"
SPEC_MAX = 400
_COLOR = re.compile(r"^#[0-9a-f]{6}$")
_DEFAULTS = {"style": "dot", "animal": "cat", "accessory": "none", "motion": "lively"}
_LISTS = {"style": "styles", "animal": "animals", "accessory": "accessories", "motion": "motions"}


class AvatarError(ValueError):
    pass


@functools.cache
def catalog() -> dict:
    return json.loads(CATALOG.read_text(encoding="utf-8"))


def _ids(items) -> list[str]:
    """Catalog entries are ids or objects with an id."""
    out = []
    for item in items or []:
        ident = item.get("id") if isinstance(item, dict) else item
        if isinstance(ident, str):
            out.append(ident)
    return out


def _presets(cat: dict) -> list[str]:
    return [p for p in _ids(cat.get("palettes")) if p != "custom"]


def normalize(spec) -> dict:
    """spec with unknown keys dropped and every bad value defaulted or removed."""
    if not isinstance(spec, dict):
        raise AvatarError("avatar must be an object")
    cat = catalog()
    out = {"v": 1}
    for key in ("style", "animal", "palette", "body", "accent", "accessory", "motion"):
        value = spec.get(key)
        if key == "palette":
            presets = _presets(cat)
            out[key] = value if isinstance(value, str) and (value == "custom" or value in presets) else (
                presets[0] if presets else "custom")
        elif key in ("body", "accent"):
            color = value.lower() if isinstance(value, str) else ""
            if _COLOR.fullmatch(color):
                out[key] = color
        else:
            out[key] = value if isinstance(value, str) and value in _ids(cat.get(_LISTS[key])) else _DEFAULTS[key]
    if out["palette"] != "custom":
        out.pop("body", None)
        out.pop("accent", None)
    return out


def _pick(user_id, salt: str, options: list):
    digest = hashlib.sha256(f"{salt}:{user_id}".encode()).digest()
    return options[int.from_bytes(digest[:4], "big") % len(options)] if options else None


def default_for(user_id) -> dict:
    """The avatar a new profile starts with, the same every time for a user."""
    cat = catalog()
    favorites = cat.get("favorites") or {}
    style = _pick(user_id, "style", _ids(favorites.get("styles")))
    return normalize({
        "style": style,
        "animal": _pick(user_id, "animal", _ids(favorites.get("animals"))),
        "palette": "natural" if style == "story" else _pick(user_id, "palette", _presets(cat)),
        "accessory": "none",
        "motion": "lively",
    })


def random_name(user_id) -> str:
    return str(_pick(user_id, "name", [n for n in catalog().get("names") or [] if isinstance(n, str) and n.strip()])
               or "Dot").strip()[:40]


def encode(spec: dict) -> str:
    """A normalized spec as stored: compact JSON, at most SPEC_MAX bytes."""
    text = json.dumps(spec, separators=(",", ":"))
    if len(text.encode()) > SPEC_MAX:
        raise AvatarError("avatar is too large")
    return text
