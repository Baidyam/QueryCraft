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


def _clean_partial(text: str) -> str:
    """sanitize() without the final strip, so a growing text keeps its spacing."""
    clean = _MD_IMAGE.sub("", text)
    clean = _MD_LINK.sub(r"\1", clean)
    clean = _HTML.sub("", clean)
    clean = _URL.sub(REMOVED, clean)
    return _SPACES.sub(" ", clean)


def _open_constructs(text: str) -> int:
    """Start of the first `[`, `![` or `<` in text that isn't settled yet."""
    cut = len(text)
    i = text.rfind("[")
    while i != -1:
        rest = text[i:]
        close = rest.find("]")
        settled = (
            close != -1
            and (
                (close + 1 < len(rest) and rest[close + 1] != "(")  # "[x] text": not a link
                or (rest[close + 1 : close + 2] == "(" and ")" in rest[close + 2 :])  # link done
            )
        )
        if not settled:
            cut = min(cut, i - 1 if i > 0 and text[i - 1] == "!" else i)
        i = text.rfind("[", 0, i)
    for m in re.finditer(r"<(?=[A-Za-z/]|$)", text):
        if ">" not in text[m.start() :]:
            cut = min(cut, m.start())
            break
    return cut


def _open_from(text: str) -> int:
    """Where the text stops being safe to show yet: the start of anything that
    could still turn into a link, an image or an HTML tag once more text arrives.

    * the last, unfinished word (`http://exa` may become a URL);
    * a `[` that isn't settled yet (`[click](http://…` becomes a link only at `)`);
      with a `!` in front, from the `!` (an image);
    * a `<` followed by a letter, `/` or nothing yet (a tag until its `>`).

    Checked again on the shortened text until nothing moves: cutting at a space
    can split a link (`See [the report](…)` cut after "the" leaves `See [the `,
    an open `[`), so the cut moves back to the `[`.
    """
    cut = max(text.rfind(" "), text.rfind("\n"), text.rfind("\t")) + 1
    while True:
        tighter = _open_constructs(text[:cut])
        if tighter >= cut:
            return cut
        cut = tighter


class SafeStream:
    """Stream model text to a user without ever showing a link or a tag.

    A filter that checks each piece on its own can be beaten by splitting:
    `http://exa` + `mple.com`. This one filters everything received so far and
    sends only the part that can no longer change (see _open_from), so a link
    is removed before any of it is shown. finish() returns the rest; the
    caller still stores sanitize(full text), the one source of truth.
    """

    def __init__(self) -> None:
        self._raw = ""
        self._sent = ""

    def feed(self, piece: str) -> str:
        """Add the next piece; return the newly safe text to show (may be "")."""
        self._raw += piece
        return self._emit(_clean_partial(self._raw[: _open_from(self._raw)]))

    def finish(self) -> str:
        """The model is done: return whatever is left, fully filtered."""
        return self._emit(_clean_partial(self._raw))

    def restart(self) -> None:
        """The model failed mid-answer and another starts over: forget everything."""
        self._raw = ""
        self._sent = ""

    def _emit(self, safe: str) -> str:
        if not safe.startswith(self._sent):
            return ""  # never rewrite what was shown; the final answer replaces it
        new = safe[len(self._sent) :]
        self._sent = safe
        return new
