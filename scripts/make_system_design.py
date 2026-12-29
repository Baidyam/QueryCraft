"""Generate docs/images/system-design.svg, the full system design diagram.

    python scripts/make_system_design.py > docs/images/system-design.svg

Edit the boxes here, not the SVG: positions are coordinates in a 2000 x 1250
canvas, and every number on the diagram should match the docs. The numbered
cyan badges are the route of one uncached question, step 1 to step 10.
docs/ARCHITECTURE.md explains how to render the PNG from the SVG.
"""

# ruff: noqa: E501  (inline SVG icon paths read better unbroken)
from __future__ import annotations

import sys
from html import escape

W, H = 2000, 1250
CYAN, AMBER, PURPLE, GREEN = "#22d3ee", "#fbbf24", "#a78bfa", "#34d399"
BG, PANEL, PANEL_STROKE = "#0a1020", "#0e1930", "#1e3a5f"
BOX, BOX_STROKE, OBS_STROKE = "#111f3a", "#2d4f7c", "#0f766e"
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
    add(f'<circle cx="{x}" cy="{y}" r="{r}" fill="{fill}" stroke="{BG}" stroke-width="2"/>')
    text(x, y + size * 0.36, label, size=size, fill="#0a1020", weight=700, anchor="middle")


def step(x: float, y: float, n: str) -> None:
    """A numbered stop on the route of one uncached question."""
    badge(x, y, n, fill=CYAN, r=13, size=13 if len(n) == 1 else 12)


def pill(cx: float, cy: float, s: str) -> None:
    """A small green tag: this component sends telemetry (trace or metrics)."""
    w = 16 + len(s) * 7.6
    add(
        f'<rect x="{cx - w / 2}" y="{cy - 11}" width="{w}" height="22" rx="11"'
        f' fill="#052e2b" stroke="{GREEN}" stroke-width="1.5"/>'
    )
    text(cx, cy + 4.5, s, size=12.5, fill=GREEN, weight=700, anchor="middle")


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
    "cycle": '<path d="M10 -4 A11 11 0 0 0 -9 -6 M-10 4 A11 11 0 0 0 9 6" fill="none" stroke-width="2.6"/><path d="M-12 -11 L-9 -6 L-4 -8 M12 11 L9 6 L4 8" fill="none" stroke-width="2.4"/>',
    "load": '<path d="M0 -12 V6 M-7 0 L0 7 L7 0" fill="none" stroke-width="2.6"/><path d="M-11 12 H11" fill="none" stroke-width="2.6"/>',
    "gauge": '<path d="M-12 6 A12 12 0 0 1 12 6" fill="none" stroke-width="2.6"/><path d="M0 6 L6 -5" fill="none" stroke-width="2.6"/><circle cx="0" cy="6" r="2.6"/>',
    "chart": '<rect x="-12" y="-11" width="24" height="22" rx="3" fill="none" stroke-width="2.2"/><path d="M-8 6 L-3 0 L2 3 L8 -6" fill="none" stroke-width="2.4"/>',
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
    stroke: str = BOX_STROKE,
    ico_color: str = "#93c5fd",
) -> None:
    add(
        f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="10" fill="{BOX}"'
        f' stroke="{stroke}" stroke-width="1.5"/>'
    )
    tx = x + 18
    if ico:
        icon(ico, x + 30, y + 34, ico_color)
        tx = x + 56
    text(tx, y + 41, title, size=19, fill=TITLE, weight=700)
    for i, line in enumerate(lines):
        text(x + 18, y + 72 + i * 22, line)


def store(x: float, y: float, w: float, h: float, title: str, sub: str) -> None:
    add(
        f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="10" fill="{BOX}"'
        f' stroke="{BOX_STROKE}" stroke-width="1.5"/>'
    )
    icon("db", x + 30, y + h / 2 + 1)
    text(x + 56, y + h / 2 - 4, title, size=17, fill=TITLE, weight=700)
    text(x + 56, y + h / 2 + 17, sub, size=13.5)


MARKERS = {CYAN: "c", AMBER: "a", PURPLE: "p", GREEN: "g"}


def arrow(
    points: list[tuple[float, float]],
    color: str = CYAN,
    dashed: bool = False,
    both: bool = False,
    width: float = 3,
) -> None:
    d = "M" + " L".join(f"{px},{py}" for px, py in points)
    marker = MARKERS[color]
    dash = ""
    if color == GREEN:
        dash = ' stroke-dasharray="1 7" stroke-linecap="round"'
    elif dashed:
        dash = ' stroke-dasharray="8 6"'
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


def note(x: float, y: float, s: str, anchor: str = "middle") -> None:
    text(x, y, s, size=13.5, fill=MUTED, anchor=anchor, italic=True)


# ------------------------------------------------------------------ document
add(
    f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W} {H}" width="{W}" height="{H}"'
    f' font-family="{FONT}" role="img" aria-labelledby="t d">'
)
add("<title id='t'>QueryCraft system design</title>")
add(
    "<desc id='d'>Route of one question: analyst, API gateway, answer cache, engine; the engine"
    " builds prompt context, asks the model for SQL (LLM call 1), checks it with the SQL guard,"
    " runs it on read-only Postgres through the safe executor, gets the rows back, asks the model"
    " to explain the rows (LLM call 2) and returns the answer. State stores, data loading,"
    " Langfuse traces, Prometheus metrics and Grafana dashboards and alerts.</desc>"
)
add("<defs>")
for color, key in MARKERS.items():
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
panel(60, 260, "A", "ONLINE REQUEST PATH")
Y, BH = 120, 150
AY = Y + 75  # arrow height in row A
box(40, Y, 240, BH, "Analyst", ["Streamlit UI", "HTTP API / CLI", "PM · ops · finance"], ico="user")
box(
    320,
    Y,
    330,
    BH,
    "API gateway",
    [
        "API keys (SHA-256 hashed)",
        "per-key rate limit · daily $ limit",
        "1,000-char cap · CSP headers",
    ],
    ico="shield",
)
pill(580, Y, "metrics")
box(
    690,
    Y,
    330,
    BH,
    "Answer cache",
    [
        "exact match · Redis · 24 h TTL",
        "key: question + prompt + glossary",
        "+ model + data version",
    ],
    ico="db",
)
box(
    1080,
    Y,
    440,
    BH,
    "Engine (orchestrator)",
    [
        "intent: answer · clarify · refuse",
        "LLM call 1 drafts SQL → guard → run it",
        "LLM call 2 turns the rows into the answer",
    ],
    ico="route",
)
pill(1470, Y, "trace")
box(
    1580,
    Y,
    380,
    BH,
    "Answer to analyst",
    [
        "the SQL it ran · auto chart · rows",
        "plain-English answer (from call 2)",
        "or a clarifying question / refusal",
    ],
    ico="chat",
)

arrow([(280, AY), (318, AY)])
step(300, AY - 30, "1")
arrow([(650, AY), (688, AY)])
step(670, AY - 30, "2")
arrow([(1020, AY), (1078, AY)])
step(1050, AY - 30, "3")
label(1050, AY + 27, "MISS", size=13.5)
arrow([(1520, AY), (1578, AY)])
step(1550, AY - 30, "10")
# HIT path over the top
arrow([(855, Y), (855, 100), (1770, 100), (1770, Y - 2)])
label(
    1310, 93, "HIT · single-flight: 100 identical questions → 1 model call · still audited", size=14
)
note(855, 296, "stored only if answered and its SQL passed the guard · 👎 evicts it")

# ===================================================== B. controlled execution
panel(335, 400, "B", "CONTROLLED EXECUTION")
L1, L2, L3 = 400, 425, 450  # connector levels under the engine
BY, BBH = 480, 130
SY, SH = 640, 62  # stores under the boxes
box(
    40,
    BY,
    340,
    BBH,
    "Prompt context",
    ["schema catalog: 9 tables, join traps", "glossary: 9 terms · 8 pitfalls", "7 worked examples"],
    ico="doc",
)
store(40, SY, 340, SH, "Semantic layer", "semantic/ YAML · eval-validated")
box(
    420,
    BY,
    380,
    BBH,
    "Model gateway",
    [
        "call 1: question + context → SQL",
        "call 2: question + rows → answer",
        "budget fails closed · timeouts · failover",
    ],
    ico="brain",
)
pill(730, BY, "trace")
store(420, SY, 380, SH, "OpenRouter", "gpt-5.6-luna → fallback mistral-small")
box(
    840,
    BY,
    340,
    BBH,
    "SQL guard",
    [
        "model output never trusted",
        "one SELECT · 9-table allowlist",
        "no writes · no risky functions",
    ],
    ico="shield",
)
note(1010, 665, "rejected → back to the model with the reason")
note(1010, 687, "(repair loop, at most 2 times)")
box(
    1220,
    BY,
    340,
    BBH,
    "Safe executor",
    [
        "read-only role · READ ONLY transaction",
        "EXPLAIN cost gate · statement timeout",
        "returns at most 1,000 rows",
    ],
    ico="shield",
)
pill(1490, BY, "trace")
store(1220, SY, 340, SH, "Olist Postgres (read replica)", "role text2sql_reader · 9 tables")
box(
    1600,
    BY,
    300,
    BBH,
    "Human in loop",
    ["ambiguous → asks back", "out of scope → refuses", "👎 → evict + new eval case"],
    ico="person",
    stroke="#a16207",
    ico_color=AMBER,
)

# engine -> prompt context (step 4)
arrow([(1110, Y + BH + 2), (1110, L1), (210, L1), (210, BY - 2)])
step(210, 445, "4")
label(230, 450, "schema · glossary · examples", size=13.5, anchor="start", weight=500)
# engine <-> model gateway: call 1 (step 5) and call 2 (step 9)
arrow([(1150, Y + BH + 2), (1150, L2), (610, L2), (610, BY - 2)], both=True)
step(632, 457, "5")
label(651, 462, "draft SQL", size=13.5, anchor="start", weight=500)
step(744, 457, "9")
label(763, 462, "explain rows", size=13.5, anchor="start", weight=500)
# engine -> guard (step 6), guard -> executor (step 7)
arrow([(1190, Y + BH + 2), (1190, L3), (1010, L3), (1010, BY - 2)])
step(1010, 466, "6")
label(1030, 471, "validate", size=13.5, anchor="start", weight=500)
arrow([(1180, 545), (1218, 545)])
step(1199, 518, "7")
# executor -> engine: rows back (step 8)
arrow([(1390, BY - 2), (1390, Y + BH + 2)])
step(1390, 432, "8")
label(1410, 437, "rows back (error → repair)", size=13.5, anchor="start", weight=500)
# stores
for cx in (210, 610, 1390):
    arrow([(cx, BY + BBH + 2), (cx, SY - 2)], both=True, width=2.5)
# human loop (amber)
arrow([(1480, Y + BH + 2), (1480, L1), (1750, L1), (1750, BY - 2)], color=AMBER)
label(1740, L1 - 9, "CLARIFY / REFUSE", color=AMBER, size=14, weight=700, anchor="end")

# ================================================ C. state + data freshness
panel(750, 185, "C", "STATE + DATA FRESHNESS")
CY, CH = 810, 105
box(
    40,
    CY,
    340,
    CH,
    "Redis",
    ["cache · single-flight locks", "rate counters · LRU 128 MB"],
    ico="db",
)
box(
    420,
    CY,
    380,
    CH,
    "Keys + spend ledger",
    ["hashed API keys", "spend ledger · shared $ budget"],
    ico="db",
)
box(
    840,
    CY,
    340,
    CH,
    "Secrets + roles",
    ["SecretStr · secret store", "4 least-privilege DB roles"],
    ico="lock",
)
box(
    1220,
    CY,
    340,
    CH,
    "Data loader",
    ["Kaggle CSVs → validated load", "DATA_VERSION bump → new cache keys"],
    ico="load",
)
box(
    1600,
    CY,
    360,
    CH,
    "Audit DB (system of record)",
    ["every question, SQL, LLM call, 👎", "append-only · PII redacted · 90 days"],
    ico="db",
)
arrow([(1390, CY - 2), (1390, SY + SH + 2)], color=PURPLE, dashed=True)
label(1402, 790, "load", color=PURPLE, size=13, anchor="start")
# every request is audited: from the answer down to the audit DB
arrow([(1935, Y + BH), (1935, CY - 2)], color=PURPLE, dashed=True, width=2.5)
label(1922, 790, "audit every request · fails open", color=PURPLE, size=13, anchor="end")

# ================================================== D. production operations
panel(950, 215, "D", "PRODUCTION OPERATIONS")
DY, DH = 1010, 135
box(
    40,
    DY,
    340,
    DH,
    "Evaluation",
    ["165 golden questions · 97.2%", "CI gate on every change", "33 red-team attack cases"],
    ico="check",
)
box(
    420,
    DY,
    380,
    DH,
    "Release + recovery",
    [
        "Trivy scan · SBOM · SHA-tagged images",
        "rollback · 90-day retention job",
        "actions pinned to commit SHAs",
    ],
    ico="cycle",
)
box(
    840,
    DY,
    340,
    DH,
    "Langfuse: traces",
    [
        "one trace per question (OTLP)",
        "prompt · SQL · tokens · $ · latency",
        "spans from every \u201ctrace\u201d tag",
    ],
    ico="route",
    stroke=OBS_STROKE,
    ico_color=GREEN,
)
box(
    1220,
    DY,
    340,
    DH,
    "Prometheus: metrics",
    ["scrapes API :9100 every 15 s", "requests · latency · cache hits", "DB pool saturation"],
    ico="gauge",
    stroke=OBS_STROKE,
    ico_color=GREEN,
)
box(
    1600,
    DY,
    360,
    DH,
    "Grafana: dashboards",
    [
        "reads audit DB + Prometheus",
        "questions · errors · $ spend",
        "14 alert rules → on-call webhook",
    ],
    ico="chart",
    stroke=OBS_STROKE,
    ico_color=GREEN,
)
arrow([(1780, CY + CH + 2), (1780, DY - 2)], color=GREEN)
label(1792, 985, "SQL queries", color=GREEN, size=13, anchor="start")
arrow([(1560, DY + 68), (1598, DY + 68)], color=GREEN)
# spans into Langfuse, down the gaps between columns
arrow([(802, 590), (820, 590), (820, 980), (900, 980), (900, DY - 2)], color=GREEN)
label(830, 790, "LLM call spans", color=GREEN, size=13, anchor="start")
arrow([(1218, 590), (1200, 590), (1200, 1040), (1182, 1040)], color=GREEN)
label(1210, 790, "SQL spans", color=GREEN, size=13, anchor="start")

# ------------------------------------------------------------------- legend
LY = 1196
arrow([(40, LY), (100, LY)])
text(112, LY + 5, "request / response", size=15)
arrow([(290, LY), (350, LY)], color=AMBER)
text(362, LY + 5, "human / safety path", size=15)
arrow([(550, LY), (610, LY)], color=PURPLE, dashed=True)
text(622, LY + 5, "state / data", size=15)
arrow([(745, LY), (805, LY)], color=GREEN)
text(817, LY + 5, "telemetry", size=15)
pill(950, LY, "trace")
text(985, LY + 5, "sends spans to Langfuse", size=15)
pill(1215, LY, "metrics")
text(1258, LY + 5, "scraped by Prometheus", size=15)
text(
    1960,
    LY + 5,
    "~5 questions/s at peak · one instance ≈ 25/s",
    size=15,
    fill=MUTED,
    anchor="end",
)
text(
    40,
    LY + 39,
    "Route of one uncached question: 1 ask → 2 cache lookup → 3 miss → 4 build context → 5 LLM call 1 drafts SQL"
    " → 6 guard checks it → 7 run read-only → 8 rows back → 9 LLM call 2 explains the rows → 10 answer",
    size=15,
    fill=TITLE,
    weight=500,
)

add("</svg>")
sys.stdout.write("\n".join(out) + "\n")
