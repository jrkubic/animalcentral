"""Vendor file parsers. Each module has parse(text) -> Parsed (see common.py and docs/vendor-formats.md)."""
from __future__ import annotations

from typing import Callable

from animalcentral.vendors import argos, kineis, lotek, wc
from animalcentral.vendors.common import Parsed, norm

PARSERS: dict[str, Callable[[str], Parsed]] = {
    "wildlife_computers": wc.parse, "lotek": lotek.parse, "argos": argos.parse, "kineis": kineis.parse,
}
# Another id a team file may use for a fix's tag, kept in the fix's extras: a WC DeployID, a Kinéis deviceUid.
ALIASES = {"wildlife_computers": "deploy_id", "kineis": "device_uid"}
HEAD_LINES = 50  # headers sit on line 1, or after a short preamble (old WC comma lines, Lotek 'Product ID:' block)


def parse(vendor: str, text: str, date_order: str | None = None) -> Parsed:
    """Parse with the vendor's parser. `date_order` ('dmy' | 'mdy') settles ambiguous Lotek slash dates."""
    if vendor == "lotek":
        return lotek.parse(text, date_order=date_order)
    return PARSERS[vendor](text)


def tag_ids(vendor: str, fix: dict) -> list[str]:
    """The ids to look a fix up by in the team file: its tag, then its alias."""
    alias = (fix.get("extras") or {}).get(ALIASES.get(vendor, ""))
    return [fix["tag"]] + ([str(alias)] if alias else [])


def detect(name: str, text: str) -> str | None:
    """The vendor whose format this file is, from its headers (and the .json extension), or None."""
    if name.lower().endswith(".json") or text.lstrip()[:1] in ("{", "["):
        try:
            return "kineis" if kineis.looks_like(kineis.load(text)) else None
        except ValueError:
            return None
    if argos.is_diag(text[:20_000]):
        return "argos"
    for line in text.splitlines()[:HEAD_LINES]:
        for delimiter in (",", ";"):
            cells = {norm(c.strip().strip('"')) for c in line.split(delimiter)}
            if wc.is_header(cells):
                return "wildlife_computers"
            if lotek.is_header(cells):
                return "lotek"
            if argos.is_getcsv_header(cells):
                return "argos"
    return None
