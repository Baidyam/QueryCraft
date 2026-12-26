"""Generate docs/images/system-design.svg, the full system design diagram.

    python scripts/make_system_design.py > docs/images/system-design.svg

Edit the boxes here, not the SVG: positions are coordinates in a 2000 x 1125
canvas, and every number on the diagram should match the docs.
"""

# ruff: noqa: E501  (inline SVG icon paths read better unbroken)
from __future__ import annotations

import sys
from html import escape

W, H = 2000, 1125
CYAN, AMBER, PURPLE = "#22d3ee", "#fbbf24", "#a78bfa"
BG, PANEL, PANEL_STROKE = "#0a1020", "#0e1930", "#1e3a5f"
BOX, BOX_STROKE = "#111f3a", "#2d4f7c"
TITLE, BODY, MUTED = "#f1f5f9", "#c3d0e6", "#8ea3c4"
FONT = "Inter, -apple-system, 'Segoe UI', Helvetica, Arial, sans-serif"

out: list[str] = []


def add(s: str) -> None:
    out.append(s)


def text(
    x: float,
    y: float,
    s: str,
    size: float = 14.5,
    fill: str = BODY,
    weight: int = 400,
    anchor: str = "start",
    italic: bool = False,
) -> None:
    style = ' font-style="italic"' if italic else ""
    add(
        f'<text x="{x}" y="{y}" font-size="{size}" fill="{fill}" font-weight="{weight}"'
        f' text-anchor="{anchor}"{style}>{escape(s)}</text>'
    )


def badge(
    x: float, y: float, label: str, fill: str = "#3b82f6", r: float = 15, size: float = 14
) -> None:
    add(f'<circle cx="{x}" cy="{y}" r="{r}" fill="{fill}"/>')
    text(x, y + size * 0.36, label, size=size, fill="#0a1020", weight=700, anchor="middle")


def panel(y: float, h: float, letter: str, title: str) -> None:
    add(
        f'<rect x="20" y="{y}" width="{W - 40}" height="{h}" rx="14" fill="{PANEL}"'
        f' stroke="{PANEL_STROKE}" stroke-width="1.5"/>'
    )
    badge(52, y + 34, letter, fill="#60a5fa", r=17, size=17)
    text(82, y + 41, title, size=22, fill=TITLE, weight=700)


ICONS = {
    "user": '<circle cx="0" cy="-7" r="7"/><path d="M-12 12 a12 10 0 0 1 24 0 z"/>',
    "shield": '<path d="M0 -14 L12 -9 V1 C12 8 6 12 0 15 C-6 12 -12 8 -12 1 V-9 Z" fill="none" stroke-width="2.4"/>',
    "db": '<ellipse cx="0" cy="-9" rx="11" ry="4.5"/><path d="M-11 -9 V9 a11 4.5 0 0 0 22 0 V-9 a11 4.5 0 0 1 -22 0z" opacity=".85"/>',
    "brain": '<circle cx="0" cy="0" r="12" fill="none" stroke-width="2.4"/><path d="M0 -12 V12 M-7 -5 h7 M0 5 h7" fill="none" stroke-width="2.2"/>',
    "route": '<circle cx="0" cy="-10" r="4"/><circle cx="-10" cy="9" r="4"/><circle cx="10" cy="9" r="4"/><path d="M0 -6 L-9 6 M0 -6 L9 6" fill="none" stroke-width="2.2"/>',
    "doc": '<rect x="-9" y="-12" width="18" height="24" rx="2" fill="none" stroke-width="2.2"/><path d="M-5 -5 h10 M-5 0 h10 M-5 5 h7" fill="none" stroke-width="2"/>',
    "chat": '<rect x="-12" y="-10" width="24" height="17" rx="3" fill="none" stroke-width="2.3"/><path d="M-4 7 L-6 13 L2 7" fill="none" stroke-width="2.3"/>',
    "person": '<circle cx="0" cy="-7" r="6"/><path d="M-11 12 a11 9 0 0 1 22 0 z"/>',
    "lock": '<rect x="-10" y="-2" width="20" height="15" rx="2"/><path d="M-6 -2 V-7 a6 6 0 0 1 12 0 V-2" fill="none" stroke-width="2.4"/>',
    "check": '<rect x="-11" y="-11" width="22" height="22" rx="3" fill="none" stroke-width="2.3"/><path d="M-6 0 L-1 5 L7 -5" fill="none" stroke-width="2.6"/>',
    "bars": '<rect x="-11" y="-2" width="5" height="13"/><rect x="-3" y="-10" width="5" height="21"/><rect x="5" y="-5" width="5" height="16"/>',
    "gear": '<circle cx="0" cy="0" r="7" fill="none" stroke-width="5" stroke-dasharray="4 2.3"/><circle cx="0" cy="0" r="3"/>',
    "cycle": '<path d="M10 -4 A11 11 0 0 0 -9 -6 M-10 4 A11 11 0 0 0 9 6" fill="none" stroke-width="2.6"/><path d="M-12 -11 L-9 -6 L-4 -8 M12 11 L9 6 L4 8" fill="none" stroke-width="2.4"/>',
    "load": '<path d="M0 -12 V6 M-7 0 L0 7 L7 0" fill="none" stroke-width="2.6"/><path d="M-11 12 H11" fill="none" stroke-width="2.6"/>',
}


def icon(name: str, x: float, y: float, color: str = "#93c5fd") -> None:
    add(
        f'<g transform="translate({x},{y})" fill="{color}" stroke="{color}"'
        f' stroke-linecap="round" stroke-linejoin="round">{ICONS[name]}</g>'
    )


def box(
    x: float,
    y: float,
    w: float,
    h: float,
    title: str,
    lines: list[str],
    ico: str | None = None,
    num: str | None = None,
    title_size: float = 19,
    stroke: str = BOX_STROKE,
) -> None:
    add(
        f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="10" fill="{BOX}"'
        f' stroke="{stroke}" stroke-width="1.5"/>'
    )
    tx = x + 18
    if ico:
        icon(ico, x + 30, y + 34)
        tx = x + 56
    text(tx, y + 41, title, size=title_size, fill=TITLE, weight=700)
    if num:
        badge(x + w - 30, y, num, fill="#38bdf8", r=14, size=13)
    for i, line in enumerate(lines):
        text(x + 18, y + 72 + i * 22, line)


def store(x: float, y: float, w: float, h: float, title: str, sub: str | None = None) -> None:
    add(
        f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="10" fill="{BOX}"'
        f' stroke="{BOX_STROKE}" stroke-width="1.5"/>'
    )
    icon("db", x + 30, y + h / 2 + 1)
    if sub:
        text(x + 56, y + h / 2 - 4, title, size=17, fill=TITLE, weight=700)
        text(x + 56, y + h / 2 + 17, sub, size=13.5)
    else:
        text(x + 56, y + h / 2 + 6, title, size=17, fill=TITLE, weight=700)


def arrow(
    points: list[tuple[float, float]],
    color: str = CYAN,
    dashed: bool = False,
    both: bool = False,
    width: float = 3,
) -> None:
    d = "M" + " L".join(f"{px},{py}" for px, py in points)
    marker = {CYAN: "c", AMBER: "a", PURPLE: "p"}[color]
    dash = ' stroke-dasharray="8 6"' if dashed else ""
    start = f' marker-start="url(#{marker}s)"' if both else ""
    add(
        f'<path d="{d}" fill="none" stroke="{color}" stroke-width="{width}"{dash}'
        f' marker-end="url(#{marker})"{start} stroke-linejoin="round"/>'
    )


def label(
    x: float,
    y: float,
    s: str,
    color: str = TITLE,
    size: float = 14.5,
    anchor: str = "middle",
    weight: int = 600,
) -> None:
    text(x, y, s, size=size, fill=color, weight=weight, anchor=anchor)


# ------------------------------------------------------------------ document
add(
    f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W} {H}" width="{W}" height="{H}"'
    f' font-family="{FONT}" role="img" aria-labelledby="t d">'
)
add("<title id='t'>QueryCraft system design</title>")
add(
    "<desc id='d'>Request path from analyst through API gateway, answer cache, engine, SQL guard"
    " and safe executor to the answer; controlled execution with prompt context, model gateway,"
    " read-only Postgres and human in the loop; state stores; production operations.</desc>"
)
add("<defs>")
for key, color in (("c", CYAN), ("a", AMBER), ("p", PURPLE)):
    add(
        f'<marker id="{key}" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="5.5"'
        f' markerHeight="5.5" orient="auto"><path d="M0 0 L10 5 L0 10 z" fill="{color}"/></marker>'
    )
    add(
        f'<marker id="{key}s" viewBox="0 0 10 10" refX="1.5" refY="5" markerWidth="5.5"'
        f' markerHeight="5.5" orient="auto"><path d="M10 0 L0 5 L10 10 z" fill="{color}"/></marker>'
    )
add("</defs>")
add(f'<rect width="{W}" height="{H}" fill="{BG}"/>')
text(40, 38, "QueryCraft: text-to-SQL for e-commerce analytics", size=24, fill=TITLE, weight=700)
text(
    1960,
    38,
    "an internal analytics tool: ask in plain English, get safe SQL, a chart and an answer",
    size=15,
    fill=MUTED,
    anchor="end",
)

# ======================================================= A. online request path
panel(60, 270, "A", "ONLINE REQUEST PATH")
Y, BH = 120, 150
box(40, Y, 200, BH, "Analyst", ["Streamlit UI", "HTTP API / CLI", "PM · ops · finance"], ico="user")
box(
    285,
    Y,
    285,
    BH,
    "API gateway + identity",
    [
        "API keys (SHA-256 hashed)",
        "per-key rate limit · daily $ limit",
        "1,000-char cap · CSP headers",
    ],
    ico="shield",
    num="1",
)
box(
    615,
    Y,
    285,
    BH,
    "Answer cache",
    [
        "exact match · Redis · 24 h TTL",
        "key: question + prompt + glossary",
        "+ model + data version",
    ],
    ico="db",
    num="2",
)
box(
    965,
    Y,
    300,
    BH,
    "Engine (orchestrator)",
    [
        "intent: answer · clarify · refuse",
        "schema + glossary context",
        "repair loop ≤ 2 · $ budget",
    ],
    ico="route",
    num="3",
)
box(
    1330,
    Y,
    290,
    BH,
    "SQL guard",
    [
        "model output never trusted",
        "one SELECT · 9-table allowlist",
        "no writes · no risky functions",
    ],
    ico="shield",
    num="4",
)
box(
    1665,
    Y,
    295,
    BH,
    "Answer to analyst",
    ["SQL shown · auto chart", "plain-language summary", "clarifying question / refusal"],
    ico="chat",
)

arrow([(240, 195), (283, 195)])
arrow([(570, 195), (613, 195)])
arrow([(900, 195), (963, 195)])
label(932, 185, "MISS", size=13.5)
arrow([(1265, 195), (1328, 195)])
label(1297, 178, "draft", size=13)
label(1297, 211, "SQL", size=13)
# HIT path over the top
arrow([(757, Y), (757, 100), (1812, 100), (1812, Y - 2)])
label(
    1285, 93, "HIT · single-flight: 100 identical questions → 1 model call · still audited", size=14
)
text(
    757,
    296,
    "stored only if answered and its SQL passed the guard · 👎 evicts it",
    size=13.5,
    fill=MUTED,
    anchor="middle",
    italic=True,
)
text(
    1490,
    296,
    "rejected → back to the model with the reason",
    size=13.5,
    fill=MUTED,
    anchor="start",
    italic=True,
)

# ===================================================== B. controlled execution
panel(345, 345, "B", "CONTROLLED EXECUTION")
BY, BBH = 430, 120
box(
    60,
    BY,
    400,
    BBH,
    "Prompt context",
    ["schema catalog (9 tables, join traps)", "glossary: 9 terms · 8 pitfalls · 7 examples"],
    ico="doc",
    num="5",
)
store(60, 590, 400, 62, "Semantic layer", "semantic/ YAML · eval-validated")
box(
    520,
    BY,
    430,
    BBH,
    "Model gateway",
    ["budget check fails closed · max_tokens", "timeouts · retries · failover"],
    ico="brain",
    num="6",
)
store(520, 590, 430, 62, "OpenRouter", "gpt-5.6-luna → fallback mistral-small")
box(
    1265,
    BY,
    420,
    BBH,
    "Safe executor",
    ["read-only role · READ ONLY transaction", "EXPLAIN cost gate · timeout · 1,000 rows"],
    ico="shield",
    num="7",
)
store(1265, 590, 420, 62, "Olist Postgres (read replica)", "role text2sql_reader · 9 tables")
box(
    1715,
    BY,
    245,
    BBH,
    "Human in loop",
    ["ambiguous → asks back", "👎 → evict + eval case"],
    ico="person",
    num="8",
    stroke="#a16207",
)

# engine <-> context and model gateway
arrow([(1085, 272), (1085, 408), (260, 408), (260, BY - 2)], both=True)
arrow([(1085, 408), (735, 408), (735, BY - 2)])
# guard -> executor, rows back to the engine
arrow([(1475, 272), (1475, BY - 2)])
label(1488, 418, "only validated SQL", size=13, anchor="start")
arrow([(1265, 490), (1115, 490), (1115, 274)], width=2.5)
label(1125, 480, "rows / errors", size=13, anchor="start")
for cx in (260, 735, 1475):
    arrow([(cx, 552), (cx, 588)], both=True, width=2.5)
# human loop (amber)
arrow([(1200, 272), (1200, 375), (1837, 375), (1837, BY - 2)], color=AMBER)
label(1825, 366, "CLARIFY / REFUSE", color=AMBER, size=14, weight=700, anchor="end")

# ================================================ C. state + data freshness
panel(705, 180, "C", "STATE + DATA FRESHNESS")
CY, CH = 765, 105
box(
    40,
    CY,
    360,
    CH,
    "Redis",
    ["cache · single-flight locks · rate counters", "rejection markers · LRU 128 MB"],
    ico="db",
)
box(
    430,
    CY,
    470,
    CH,
    "Audit DB (system of record)",
    ["every question, SQL attempt, LLM call, 👎", "append-only · PII redacted · 90-day retention"],
    ico="db",
)
box(930, CY, 305, CH, "Keys + spend ledger", ["hashed API keys", "shared $ budget = SUM"], ico="db")
box(
    1265,
    CY,
    420,
    CH,
    "Data loader",
    ["Kaggle CSVs → validated load (admin)", "DATA_VERSION bump → new cache keys"],
    ico="load",
)
box(
    1715,
    CY,
    245,
    CH,
    "Secrets + roles",
    ["SecretStr · secret store", "4 least-privilege roles"],
    ico="lock",
)
arrow([(1475, CY - 2), (1475, 654)], color=PURPLE, dashed=True)
label(1488, 748, "load", color=PURPLE, size=13, anchor="start")
arrow([(1000, 272), (1000, 724), (665, 724), (665, CY - 2)], color=PURPLE, dashed=True, width=2.5)
label(
    1012,
    742,
    "audit every request · append-only · fails open",
    color=PURPLE,
    size=13,
    anchor="start",
)

# ================================================== D. production operations
panel(900, 160, "D", "PRODUCTION OPERATIONS")
DY, DH, DW = 960, 85, 460
box(
    40,
    DY,
    DW,
    DH,
    "Observability",
    ["Langfuse traces · Grafana · Prometheus · 14 alerts"],
    ico="bars",
)
box(
    520,
    DY,
    DW,
    DH,
    "Evaluation",
    ["165 golden questions (97.2%) · CI gate · 33 red-team"],
    ico="check",
)
box(
    1000,
    DY,
    DW,
    DH,
    "Reliability + scale",
    ["DB pools · 100 threads · fail-open · 50 q/s tested"],
    ico="gear",
)
box(
    1480,
    DY,
    480,
    DH,
    "Release + recovery",
    ["Trivy scan · SBOM · SHA tags · rollback · retention job"],
    ico="cycle",
)

# ------------------------------------------------------------------- legend
LY = 1095
arrow([(40, LY), (100, LY)])
text(112, LY + 5, "request / response", size=15, fill=BODY)
arrow([(300, LY), (360, LY)], color=AMBER)
text(372, LY + 5, "human / safety path", size=15, fill=BODY)
arrow([(570, LY), (630, LY)], color=PURPLE, dashed=True)
text(642, LY + 5, "state / data", size=15, fill=BODY)
text(
    1960,
    LY + 5,
    "internal tool: ~5 questions/s at peak even at very large company scale · one instance ≈ 25/s",
    size=15,
    fill=MUTED,
    anchor="end",
)

add("</svg>")
sys.stdout.write("\n".join(out) + "\n")
