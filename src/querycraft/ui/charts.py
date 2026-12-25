"""Pick a chart from a result's shape (pure logic, unit tested).

    one number                  -> a hero number, not a chart
    date-like column + numbers  -> line (change over time)
    text labels + numbers       -> horizontal bars, sorted (magnitude by category)
    small integer codes + nums  -> vertical bars in code order (weekday, quarter, year)
    anything else               -> no chart; the table is the answer

Only one measure is drawn at a time (never two y-axes); when a result has
several numeric columns the UI offers a selector.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Literal

ChartKind = Literal["number", "line", "bar", "column", "none"]
_DATE = re.compile(r"^\d{4}-\d{2}(-\d{2})?([T ][\d:.+\-Z]*)?$")
MAX_BARS = 30


@dataclass(frozen=True)
class ChartSpec:
    kind: ChartKind
    x: int | None = None  # column index of the category / time axis
    measures: list[int] = field(default_factory=list)  # numeric column indexes


def _is_num(v: Any) -> bool:
    return isinstance(v, int | float) and not isinstance(v, bool)


def _numeric_cols(rows: list[list[Any]], n: int) -> list[int]:
    out = []
    for i in range(n):
        vals = [r[i] for r in rows if r[i] is not None]
        if vals and all(_is_num(v) for v in vals):
            out.append(i)
    return out


def _date_col(rows: list[list[Any]], n: int) -> int | None:
    for i in range(n):
        vals = [r[i] for r in rows if r[i] is not None]
        if vals and all(isinstance(v, str) and _DATE.match(v) for v in vals):
            return i
    return None


def _label_col(rows: list[list[Any]], n: int, numeric: list[int]) -> int | None:
    for i in range(n):
        if i in numeric:
            continue
        vals = [r[i] for r in rows if r[i] is not None]
        if vals and all(isinstance(v, str) for v in vals):
            return i
    return None


def choose_chart(columns: list[str], rows: list[list[Any]]) -> ChartSpec:
    n = len(columns)
    if not rows or n == 0 or any(len(r) != n for r in rows):
        return ChartSpec("none")
    numeric = _numeric_cols(rows, n)
    if not numeric:
        return ChartSpec("none")

    if len(rows) == 1 and len(numeric) == 1 and n <= 2:
        return ChartSpec("number", measures=numeric)

    date = _date_col(rows, n)
    if date is not None and len(rows) >= 2:
        return ChartSpec("line", x=date, measures=[i for i in numeric if i != date])

    label = _label_col(rows, n, numeric)
    if label is not None and 2 <= len(rows) <= MAX_BARS:
        return ChartSpec("bar", x=label, measures=numeric)

    first = numeric[0]
    codes = [r[first] for r in rows]
    others = [i for i in numeric if i != first]
    if (
        others
        and 2 <= len(rows) <= MAX_BARS
        and all(isinstance(v, int) or (_is_num(v) and float(v).is_integer()) for v in codes)
        and len(set(codes)) == len(codes)
    ):
        return ChartSpec("column", x=first, measures=others)

    return ChartSpec("none")
