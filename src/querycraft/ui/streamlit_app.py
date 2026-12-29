"""QueryCraft Streamlit UI.

    make ui      (= streamlit run src/querycraft/ui/streamlit_app.py)

A client of the HTTP API: API keys, rate limits, budgets, the answer cache and
the audit trail all apply to questions asked here. Configure with
QUERYCRAFT_API_URL (default http://127.0.0.1:8000) and, for a shared demo,
QUERYCRAFT_API_KEY (a server-side key: visitors don't need their own).

Untrusted text (answers, assumptions, column names, values) is never rendered
as HTML or Markdown: it goes through md_escape, st.dataframe or st.code.
Only this file's own static markup uses unsafe_allow_html.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from typing import Any

import altair as alt
import pandas as pd
import streamlit as st

from querycraft.ui.charts import ChartSpec, choose_chart
from querycraft.ui.client import ApiError, QueryCraftClient
from querycraft.ui.format import fmt_cost, fmt_number, md_escape

API_URL = os.environ.get("QUERYCRAFT_API_URL", "http://127.0.0.1:8000")
SERVER_KEY = os.environ.get("QUERYCRAFT_API_KEY", "")
REPO_URL = "https://github.com/Baidyam/QueryCraft-Text-to-SQL-Ecommerce"

# Single-series charts use one hue; categorical slots decorate topic cards only.
SERIES = "#257de0"
SLOTS = ["#257de0", "#f47230", "#00b894", "#ee7fac", "#6a4ce2", "#f2a600"]

# Headline numbers for the dataset (computed once from the database, 2026-12-25).
KPIS = [
    ("Orders", "99,441", "🧾"),
    ("Customers", "96,096", "👥"),
    ("Sellers", "3,095", "🏪"),
    ("Revenue", "R$ 13.5M", "💰"),
    ("Avg review", "4.09 ★", "⭐"),
    ("Period", "Sep 2016 \u2013 Oct 2018", "📅"),
]

TOPICS = [
    (
        "Sales",
        "📈",
        [
            "What was the revenue in each month of 2017?",
            "Top 10 product categories by revenue, in English",
            "What is the average order value?",
        ],
    ),
    (
        "Delivery",
        "🚚",
        [
            "What percentage of delivered orders arrived late?",
            "What is the average delivery time in days for each state, slowest first?",
            "How many orders were placed each month in 2018?",
        ],
    ),
    (
        "Customers",
        "👥",
        [
            "Which 5 states have the most customers?",
            "What share of customers are repeat customers?",
            "Who are our most valuable customers?",
        ],
    ),
    (
        "Reviews",
        "⭐",
        [
            "How many reviews are there for each score from 1 to 5?",
            "How does the review score compare between late and on-time deliveries?",
            "Which 5 categories have the lowest average review score?",
        ],
    ),
]

STEP_LABELS = {  # the engine's progress events, as the user reads them
    "drafting_sql": "Writing the SQL…",
    "repairing_sql": "Fixing the SQL…",
    "running_sql": "Running it on the database…",
    "explaining": "Writing the answer…",
    "waiting": "Someone just asked the same question; sharing their answer…",
}
FEEDBACK_TOAST = {
    "recorded": "Thanks, feedback recorded.",
    "evicted": "Thanks. That answer was removed from the cache; the next ask is generated fresh.",
    "failed": "Could not record feedback.",
}

STATUS = {  # status colors are reserved for state, always with icon + label
    "answered": ("✓", "Answered", "#1f7a4d", "#e5f5ec"),
    "clarify": ("?", "Needs clarification", "#8a5a00", "#fff3d6"),
    "refused": ("⛔", "Refused", "#b3261e", "#fde8e7"),
    "failed": ("!", "Could not answer", "#b3261e", "#fde8e7"),
    "error": ("!", "Error", "#b3261e", "#fde8e7"),
}

CSS = """
<style>
  .block-container { padding-top: 1.6rem; max-width: 1180px; }
  [data-testid="stSidebar"] {
    background: linear-gradient(180deg, #1e1b4b 0%, #312e81 60%, #4c1d95 100%);
  }
  [data-testid="stSidebar"] * { color: #eceafd; }
  [data-testid="stSidebar"] input { color: #1c1d2b !important; }
  [data-testid="stSidebar"] .stButton button {
    background: rgba(255,255,255,0.08); border: 1px solid rgba(255,255,255,0.25);
  }
  .qc-hero {
    background: linear-gradient(115deg, #1b64be 0%, #6a4ce2 52%, #e24d8b 100%);
    color: #fff; border-radius: 20px; padding: 28px 32px; margin-bottom: 18px;
    box-shadow: 0 10px 30px rgba(106, 76, 226, 0.25);
  }
  .qc-hero h1 { color: #fff; font-size: 2.1rem; margin: 0 0 6px; line-height: 1.15; }
  .qc-hero p { color: rgba(255,255,255,0.9); font-size: 1.05rem; margin: 0; }
  .qc-hero .qc-tags { margin-top: 14px; display: flex; gap: 8px; flex-wrap: wrap; }
  .qc-hero .qc-tag {
    background: rgba(255,255,255,0.16); border: 1px solid rgba(255,255,255,0.3);
    border-radius: 999px; padding: 3px 12px; font-size: 0.85rem;
  }
  .qc-kpis { display: grid; grid-template-columns: repeat(6, 1fr); gap: 12px; margin-bottom: 22px; }
  @media (max-width: 900px) { .qc-kpis { grid-template-columns: repeat(2, 1fr); } }
  .qc-kpi {
    background: #fff; border: 1px solid #e4e6ef; border-radius: 14px; padding: 12px 14px;
    border-top: 4px solid var(--accent);
  }
  .qc-kpi .lbl { color: #6b6e80; font-size: 0.8rem; }
  .qc-kpi .val { font-size: 1.25rem; font-weight: 700; color: #1c1d2b; white-space: nowrap; }
  .qc-topic { font-weight: 700; margin: 4px 0 6px; display: flex; align-items: center; gap: 8px; }
  .qc-dot { width: 10px; height: 10px; border-radius: 50%; display: inline-block; }
  .qc-pill {
    display: inline-flex; align-items: center; gap: 6px; font-weight: 600; font-size: 0.82rem;
    padding: 3px 12px; border-radius: 999px; border: 1px solid currentColor;
  }
  .qc-meta { color: #6b6e80; font-size: 0.85rem; margin-left: 10px; }
  [data-testid="stChatMessage"] {
    background: #fff; border: 1px solid #e4e6ef; border-radius: 16px; padding: 16px 22px 16px 16px;
  }
  [data-testid="stChatMessage"] > div { min-width: 0; overflow: hidden; }
  [data-testid="stChatMessage"] p { font-size: 1.04rem; }
  .qc-brand { font-size: 1.35rem; font-weight: 800; letter-spacing: 0.2px; }
  .qc-brand span {
    background: linear-gradient(90deg, #93c5fd, #c4b5fd, #f9a8d4);
    -webkit-background-clip: text; background-clip: text; color: transparent;
  }
  .qc-side-note { font-size: 0.82rem; opacity: 0.85; }
  [data-testid="stSidebar"] a { color: #c4b5fd !important; font-weight: 600; }
  [data-testid="stMainBlockContainer"] .stButton button {
    justify-content: flex-start !important; text-align: left; background: #f8f8fd !important;
    border: 1px solid #e7e5f7 !important; min-height: 0; padding: 8px 12px;
  }
  [data-testid="stMainBlockContainer"] .stButton button:hover {
    border-color: #6a4ce2 !important; color: #6a4ce2;
  }
  [data-testid="stMainBlockContainer"] .stButton button p { font-size: 0.88rem; text-align: left; }
  .qc-ico { margin-right: 6px; }
  .qc-status { font-size: 0.9rem; }
</style>
"""


# ------------------------------------------------------------------ state


def _state() -> Any:
    ss = st.session_state
    ss.setdefault("messages", [])  # {"role": "user"|"assistant", ...}
    ss.setdefault("session_id", uuid.uuid4().hex)
    ss.setdefault("api_key", "")
    ss.setdefault("feedback_sent", {})
    return ss


def _client(ss: Any) -> QueryCraftClient:
    return QueryCraftClient(API_URL, SERVER_KEY or ss.api_key)


@st.cache_data(ttl=15, show_spinner=False)
def _health(url: str) -> dict[str, Any]:
    return QueryCraftClient(url, "").health()


# ------------------------------------------------------------------ sidebar


def sidebar(ss: Any) -> None:
    with st.sidebar:
        st.markdown(
            '<div class="qc-brand">✨ <span>QueryCraft</span></div>', unsafe_allow_html=True
        )
        st.markdown(
            '<div class="qc-side-note">Natural-language analytics for e-commerce</div>',
            unsafe_allow_html=True,
        )
        st.divider()

        health = _health(API_URL)
        if health.get("status") == "ready":
            st.markdown("🟢 **API connected**")
        elif health.get("status") == "unreachable":
            st.markdown("🔴 **API unreachable**")
            st.caption(f"Expected at {API_URL}. Start it with `make serve`.")
        else:
            failing = [k for k, v in health.get("checks", {}).items() if v != "ok"]
            st.markdown("🟠 **API degraded**")
            st.caption("Not ready: " + ", ".join(failing))

        st.markdown("**Access**")
        if SERVER_KEY:
            st.caption("Demo access: a shared, rate-limited key is configured on the server.")
        else:
            key = st.text_input(
                "API key",
                value=ss.api_key,
                type="password",
                placeholder="qc_…",
                help="Create one with `querycraft keys create`. Kept only in this session.",
            )
            ss.api_key = key.strip()
            st.caption("✅ Key set" if ss.api_key else "Add a key to ask questions.")

        st.divider()
        answers = [m for m in ss.messages if m["role"] == "assistant" and "data" in m]
        cost = sum(m["data"].get("cost_usd", 0.0) for m in answers)
        hits = sum(1 for m in answers if m["data"].get("cached"))
        st.markdown("**This session**")
        c1, c2 = st.columns(2)
        c1.metric("Questions", len(answers))
        c2.metric("Cache hits", hits)
        st.metric("LLM spend", fmt_cost(cost))
        if st.button("🧹 New conversation", width="stretch"):
            ss.messages = []
            ss.feedback_sent = {}
            st.rerun()

        st.divider()
        st.markdown(
            '<div class="qc-side-note">🔒 Read-only SQL · every question audited · '
            "PII redacted</div>",
            unsafe_allow_html=True,
        )
        st.markdown(f"[API docs]({API_URL}/docs) · [GitHub]({REPO_URL})")


# ------------------------------------------------------------------- header


def header() -> None:
    st.markdown(
        """
<div class="qc-hero">
  <h1>Ask your e-commerce data anything</h1>
  <p>Plain-English questions become safe, audited SQL over 100k real Brazilian marketplace
  orders. Get the answer, the chart, the table and the exact query behind it.</p>
  <div class="qc-tags">
    <span class="qc-tag">🧠 GPT-5.6 + failover</span>
    <span class="qc-tag">🛡️ SQL guard + read-only role</span>
    <span class="qc-tag">📊 97.2% on a 165-question eval</span>
    <span class="qc-tag">🔎 Traced end to end</span>
  </div>
</div>
""",
        unsafe_allow_html=True,
    )
    cards = "".join(
        f'<div class="qc-kpi" style="--accent:{SLOTS[i % len(SLOTS)]}">'
        f'<div class="lbl"><span class="qc-ico">{icon}</span>{label}</div>'
        f'<div class="val">{value}</div></div>'
        for i, (label, value, icon) in enumerate(KPIS)
    )
    st.markdown(f'<div class="qc-kpis">{cards}</div>', unsafe_allow_html=True)


def examples(ss: Any) -> None:
    st.markdown("##### Try a question")
    cols = st.columns(len(TOPICS))
    for i, (col, (topic, icon, questions)) in enumerate(zip(cols, TOPICS, strict=True)):
        with col.container(border=True):
            st.markdown(
                f'<div class="qc-topic"><span class="qc-dot" style="background:{SLOTS[i]}">'
                f'</span><span class="qc-ico">{icon}</span>{topic}</div>',
                unsafe_allow_html=True,
            )
            for j, q in enumerate(questions):
                if st.button(q, key=f"ex-{i}-{j}", width="stretch"):
                    ss.pending = q


# ------------------------------------------------------------------- charts


def _frame(columns: list[str], rows: list[list[Any]]) -> pd.DataFrame:
    # Safe field names for Vega-Lite (column names can contain dots, spaces...).
    return pd.DataFrame(rows, columns=[f"c{i}" for i in range(len(columns))])


def _axis() -> dict[str, Any]:
    return {"labelColor": "#4b4e63", "titleColor": "#4b4e63", "gridColor": "#eceef4"}


def render_chart(spec: ChartSpec, columns: list[str], rows: list[list[Any]], key: str) -> None:
    if spec.kind == "number":
        i = spec.measures[0]
        st.metric(columns[i].replace("_", " ").capitalize(), fmt_number(rows[0][i]))
        return
    if not spec.measures or spec.x is None:
        return
    m = spec.measures[0]
    if len(spec.measures) > 1:
        names = {columns[i]: i for i in spec.measures}
        m = names[st.selectbox("Measure", list(names), key=f"measure-{key}")]
    df = _frame(columns, rows)
    x, y = f"c{spec.x}", f"c{m}"
    xt, yt = columns[spec.x], columns[m]
    tooltip = [alt.Tooltip(x, title=xt), alt.Tooltip(y, title=yt, format=",.2f")]

    if spec.kind == "line":
        df[x] = pd.to_datetime(df[x], errors="coerce")
        hover = alt.selection_point(fields=[x], nearest=True, on="pointerover", empty=False)
        base = alt.Chart(df).encode(
            x=alt.X(f"{x}:T", title=xt, axis=alt.Axis(grid=False, **_axis())),
            y=alt.Y(f"{y}:Q", title=yt, axis=alt.Axis(tickCount=5, domain=False, **_axis())),
        )
        line = base.mark_line(strokeWidth=2, color=SERIES)
        points = base.mark_point(filled=True, size=70, color=SERIES).encode(
            opacity=alt.condition(hover, alt.value(1), alt.value(0)), tooltip=tooltip
        )
        rule = (
            alt.Chart(df)
            .mark_rule(color="#9aa0b4", strokeDash=[4, 4])
            .encode(x=f"{x}:T", opacity=alt.condition(hover, alt.value(0.8), alt.value(0)))
            .add_params(hover)
        )
        chart = alt.layer(line, points, rule).properties(height=320)
    elif spec.kind == "bar":
        chart = (
            alt.Chart(df)
            .mark_bar(cornerRadiusEnd=4, color=SERIES, height={"band": 0.7})
            .encode(
                y=alt.Y(
                    f"{x}:N",
                    sort="-x",
                    title=None,
                    axis=alt.Axis(labelLimit=240, labelOverlap=False, **_axis()),
                ),
                x=alt.X(f"{y}:Q", title=yt, axis=alt.Axis(tickCount=5, domain=False, **_axis())),
                tooltip=tooltip,
            )
            .properties(height=max(200, 36 * len(df)))
        )
    else:  # column: ordered codes such as weekday or year
        chart = (
            alt.Chart(df)
            .mark_bar(cornerRadiusEnd=4, color=SERIES, width={"band": 0.7})
            .encode(
                x=alt.X(f"{x}:O", sort=None, title=xt, axis=alt.Axis(labelAngle=0, **_axis())),
                y=alt.Y(f"{y}:Q", title=yt, axis=alt.Axis(tickCount=5, domain=False, **_axis())),
                tooltip=tooltip,
            )
            .properties(height=320)
        )
    chart = chart.properties(width="container").configure(
        autosize=alt.AutoSizeParams(type="fit-x", contains="padding"), background="#ffffff"
    )
    st.altair_chart(chart.configure_view(strokeWidth=0), width="stretch")


# ----------------------------------------------------------------- messages


def _pill(status: str) -> str:
    icon, label, fg, bg = STATUS.get(status, STATUS["error"])
    return f'<span class="qc-pill" style="color:{fg};background:{bg}">{icon} {label}</span>'


def render_answer(msg: dict[str, Any], ss: Any, idx: int) -> None:
    if "error" in msg:
        st.markdown(_pill("error"), unsafe_allow_html=True)
        st.error(msg["error"])
        return
    d = msg["data"]
    meta = []
    if d.get("cached"):
        meta.append("⚡ cached")
    meta.append(f"⏱ {d.get('latency_ms', 0) / 1000:.1f} s")
    meta.append(f"💲 {fmt_cost(d.get('cost_usd', 0.0))}")
    if d.get("rows"):
        meta.append(f"🔢 {d.get('row_count', len(d['rows']))} rows")
    st.markdown(
        _pill(d.get("status", "error")) + f'<span class="qc-meta">{" · ".join(meta)}</span>',
        unsafe_allow_html=True,
    )

    status = d.get("status")
    text = d.get("answer")
    if status == "clarify":
        text = d.get("clarifying_question")
    elif status in ("refused", "failed"):
        text = d.get("error")
    st.markdown(md_escape(text))
    for a in d.get("assumptions") or []:
        st.caption("Assumed: " + md_escape(a))

    columns, rows = d.get("columns") or [], d.get("rows") or []
    qid = d.get("query_id", str(idx))
    if rows:
        spec = choose_chart(columns, rows)
        tabs = (["📊 Chart"] if spec.kind != "none" else []) + ["📋 Table", "🧾 SQL"]
        panes = st.tabs(tabs)
        k = 0
        if spec.kind != "none":
            with panes[0]:
                render_chart(spec, columns, rows, qid)
            k = 1
        with panes[k]:
            df = pd.DataFrame(rows, columns=columns)
            numeric = df.select_dtypes("number").columns
            st.dataframe(
                df,
                hide_index=True,
                width="stretch",
                column_config={
                    c: st.column_config.NumberColumn(format="localized") for c in numeric
                },
            )
            if d.get("truncated"):
                st.caption("The result was capped; showing the first rows.")
            st.download_button(
                "⬇️ Download CSV",
                df.to_csv(index=False).encode(),
                file_name=f"querycraft-{qid[:8]}.csv",
                mime="text/csv",
                key=f"dl-{qid}",
            )
        with panes[k + 1]:
            st.code(d.get("sql") or "", language="sql")
    elif d.get("sql"):
        with st.expander("🧾 SQL"):
            st.code(d["sql"], language="sql")

    if d.get("query_id"):
        left, right = st.columns([3, 2])
        with left:
            rating = st.feedback("thumbs", key=f"fb-{qid}")
            if rating is not None and ss.feedback_sent.get(qid) != rating:
                sent = _client(ss).feedback(qid, 1 if rating == 1 else -1)
                ss.feedback_sent[qid] = rating
                st.toast(FEEDBACK_TOAST[sent])
        right.caption(f"Query id `{qid[:8]}` · audited")


def conversation(ss: Any) -> None:
    for i, msg in enumerate(ss.messages):
        if msg["role"] == "user":
            with st.chat_message("user", avatar="🧑‍💼"):
                st.markdown(md_escape(msg["text"]))
        else:
            with st.chat_message("assistant", avatar="✨"):
                render_answer(msg, ss, i)


def ask(ss: Any, question: str) -> None:
    ss.messages.append({"role": "user", "text": question})
    if not (SERVER_KEY or ss.api_key):
        ss.messages.append({"role": "assistant", "error": "Add an API key in the sidebar first."})
        return
    with st.chat_message("user", avatar="🧑‍💼"):
        st.markdown(md_escape(question))
    with st.chat_message("assistant", avatar="✨"):
        try:
            data = stream_answer(_client(ss).ask_stream(question, session_id=ss.session_id))
            ss.messages.append({"role": "assistant", "data": data})
        except ApiError as e:
            ss.messages.append({"role": "assistant", "error": str(e)})


def stream_answer(events: Iterator[tuple[str, dict[str, Any]]]) -> dict[str, Any]:
    """Show an answer while it is produced; return the final response.

    About 3 s of a 4 s answer is the model writing SQL, so the first thing
    shown is progress; the table appears the moment the SQL has run (~3.1 s),
    and the answer is typed in as the model writes it. The rerun afterwards
    replaces all of this with the normal rendering of the final response."""
    progress = st.status(STEP_LABELS["drafting_sql"], expanded=False)
    answer_box, table_box = st.empty(), st.empty()
    text = ""
    for kind, data in events:
        if kind == "status":
            progress.update(label=STEP_LABELS.get(data.get("step", ""), "Working…"))
        elif kind == "result":
            columns, rows = data.get("columns") or [], data.get("rows") or []
            if rows:
                table_box.dataframe(
                    pd.DataFrame(rows, columns=columns), hide_index=True, width="stretch"
                )
        elif kind == "answer_delta":
            text += data.get("text", "")
            answer_box.markdown(md_escape(text) + " ▌")
        elif kind == "answer_restart":
            text = ""
            answer_box.empty()
        elif kind == "done":
            progress.update(label="Done", state="complete")
            return data
    raise ApiError("The answer stream ended early. Please try again.")


# --------------------------------------------------------------------- main


def main() -> None:
    st.set_page_config(
        page_title="QueryCraft · Ask your e-commerce data",
        page_icon="✨",
        layout="wide",
        initial_sidebar_state="expanded",
    )
    st.markdown(CSS, unsafe_allow_html=True)
    ss = _state()
    sidebar(ss)
    header()
    if not ss.messages:
        examples(ss)
    conversation(ss)

    prompt = st.chat_input(
        "Ask about orders, revenue, delivery, customers, reviews…", max_chars=500
    )
    question = (prompt or ss.pop("pending", None) or "").strip()
    if question:
        ask(ss, question)
        st.rerun()


main()
