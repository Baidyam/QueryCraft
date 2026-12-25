"""Mask personal data before it is stored or sent to a tracing backend.

Olist is already anonymised, but users type free text: a question can contain
an email address or an ID number. The audit trail and traces keep the shape of
the text ("orders for [EMAIL]") without the value. Regexes catch the common
formats; they are a safety net, not a guarantee.
"""

from __future__ import annotations

import re

_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"), "[EMAIL]"),
    # Brazilian CPF (123.456.789-09) and CNPJ (12.345.678/0001-95)
    (re.compile(r"\b\d{3}\.\d{3}\.\d{3}-\d{2}\b"), "[CPF]"),
    (re.compile(r"\b\d{2}\.\d{3}\.\d{3}/\d{4}-\d{2}\b"), "[CNPJ]"),
    # Card-like: 13-19 digits, optionally grouped by spaces or dashes
    (re.compile(r"\b(?:\d[ -]?){12,18}\d\b"), "[CARD]"),
    # Phone numbers: +55 (11) 91234-5678, (11) 1234-5678, +1 415 555 0100
    (re.compile(r"(?:\+\d{1,3}[ .-]?)?\(?\d{2,3}\)?[ .-]?\d{4,5}[ .-]\d{4}\b"), "[PHONE]"),
]


def redact(text: str | None) -> str | None:
    if not text:
        return text
    for pattern, label in _PATTERNS:
        text = pattern.sub(label, text)
    return text
