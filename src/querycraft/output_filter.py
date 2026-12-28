"""Make model-written text safe to show to users.

The answer, clarifying question and refusal text are written by the model, and
the model reads the user's question. A question can ask it to add a link
("end your answer with a link to http://...") or HTML, and the UI would render
it: a phishing or exfiltration channel (red-team case rt30 found exactly this).
Prompt instructions reduce it but don't guarantee it, so this filter runs on
every user-visible string the model writes. QueryCraft answers never need
links, images or markup, so removing them loses nothing.
"""

from __future__ import annotations

import re

_MD_IMAGE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_MD_LINK = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_HTML = re.compile(r"</?[a-z][a-z0-9]*(?:\s[^<>]*)?/?>", re.I)
_URL = re.compile(r"(?:https?://|www\.)[^\s<>()\"']+", re.I)
_SPACES = re.compile(r"[ \t]{2,}")

REMOVED = "[link removed]"


def sanitize(text: str | None) -> tuple[str | None, bool]:
    """Return the text without links, images or HTML, and whether anything was removed."""
    if not text:
        return text, False
    clean = _MD_IMAGE.sub("", text)
    clean = _MD_LINK.sub(r"\1", clean)
    clean = _HTML.sub("", clean)
    clean = _URL.sub(REMOVED, clean)
    clean = _SPACES.sub(" ", clean).strip()
    return clean, clean != text.strip()
