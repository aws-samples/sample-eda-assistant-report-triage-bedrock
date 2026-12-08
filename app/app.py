"""
ChipAssist — demo app

Pages
  🏠 Overview        problem, outcomes, architecture, what's built, live system health
  🎬 Guided demo     9 demo scenarios (+ SKY130 bonus), one click each
  💬 Ask ChipAssist  multi-turn RAG chat with mode routing (EDA / code / LSF) and citations
  🔍 Triage reports  parse + classify Calibre / PrimeTime reports, severity table, save to DynamoDB
  ⚡ Live pipeline   upload to raw-reports/ and watch Lambda parse -> classify -> DynamoDB
  📈 Trends          classification history from DynamoDB
  📚 Knowledge lake  what's in the lake (OpenROAD, Yosys, SKY130 ...), sync the KB

Demo safety net
  Every successful answer / classification is cached in .demo_cache/.
  - "Replay from cache if AWS fails" shows the cached result when a live call errors.
  - "Offline replay" never calls AWS (backup for the live demo).
  Tip: run "Warm the cache" on the Guided demo page before presenting.

Run:  streamlit run app.py
Needs: rag_pipeline.py, prompts.py, classifier.py, report_parser.py, results_store.py, samples/
"""

import hashlib
import json
import os
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

import boto3
import pandas as pd
import streamlit as st

import prompts
from rag_pipeline import ChipAssistRAG, RAGConfig
from report_parser import parse_report

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

st.set_page_config(page_title="ChipAssist · EDA onboarding assistant", page_icon="🔧",
                   layout="wide", initial_sidebar_state="expanded")

HERE = Path(__file__).parent
# samples/ sits next to app.py in the flat deploy layout, and at the repo root in Git
SAMPLES = HERE / "samples" if (HERE / "samples").is_dir() else HERE.parent / "samples"
CACHE_DIR = HERE / ".demo_cache"
REGION = os.getenv("AWS_REGION", "us-east-1")
# No default: S3 bucket names are global, so a hard-coded name could point at a bucket
# someone else owns. Set CHIPASSIST_BUCKET to your own knowledge-lake bucket.
BUCKET = os.getenv("CHIPASSIST_BUCKET", "")
TABLE = os.getenv("CHIPASSIST_TABLE", "chipassist-classifications")
LAMBDA_FN = os.getenv("CHIPASSIST_LAMBDA", "chipassist-report-parser")

SEV_ORDER = {"critical": 0, "major": 1, "minor": 2}
SEV_BADGE = {"critical": "🔴 critical", "major": "🟠 major", "minor": "🟢 minor"}
MODE_PILL = {
    "eda": '<span class="pill pill-eda">📘 EDA Q&amp;A</span>',
    "code": '<span class="pill pill-code">🧩 Code generation</span>',
    "lsf": '<span class="pill pill-lsf">🖥️ LSF compute farm</span>',
    "cls": '<span class="pill pill-cls">🔍 Classification</span>',
}
TIER_PILL = {
    "fast": '<span class="pill pill-cache">⚡ fast model (Haiku)</span>',
    "standard": '<span class="pill pill-cache">🧠 Sonnet</span>',
    "cache": '<span class="pill pill-cache">⚡ instant (answer cache)</span>',
}

PAGES = ["🏠 Overview", "🎬 Guided demo", "💬 Ask ChipAssist", "🔍 Triage reports",
         "⚡ Live pipeline", "📈 Trends", "📚 Knowledge lake"]

# ---------------------------------------------------------------------------
# Styling
# ---------------------------------------------------------------------------
st.markdown("""
<style>
.hero{padding:1.3rem 1.6rem;border-radius:14px;margin-bottom:1rem;color:#fff;
      background:linear-gradient(135deg,#0f2b46 0%,#1f6f8b 60%,#38a3a5 100%)}
.hero h1{margin:0;font-size:1.9rem;color:#fff}
.hero p{margin:.35rem 0 0;opacity:.92;font-size:1rem}
.card{border:1px solid rgba(128,128,128,.25);border-radius:12px;padding:.9rem 1rem;
      background:rgba(128,128,128,.04);margin-bottom:.6rem}
.card h4{margin:0 0 .25rem;font-size:1rem}
.card .muted{opacity:.75;font-size:.85rem}
.pill{display:inline-block;padding:.12rem .6rem;border-radius:999px;font-size:.75rem;
      font-weight:600;margin:0 .3rem .3rem 0}
.pill-eda{background:#dbeafe;color:#1e3a8a}.pill-code{background:#dcfce7;color:#14532d}
.pill-lsf{background:#fef3c7;color:#78350f}.pill-cls{background:#fce7f3;color:#831843}
.pill-cache{background:#e5e7eb;color:#374151}
.flow{display:flex;flex-wrap:wrap;gap:.35rem;align-items:center;font-size:.85rem;margin:.3rem 0 .8rem}
.flow .box{padding:.35rem .65rem;border-radius:8px;background:rgba(56,163,165,.13);
           border:1px solid rgba(56,163,165,.45)}
.flow .arrow{opacity:.55}
.ba{width:100%;border-collapse:collapse;font-size:.88rem}
.ba td{padding:.35rem .5rem;border-bottom:1px solid rgba(128,128,128,.2);vertical-align:top}
.ba td:first-child{font-weight:600;width:34%;opacity:.8}
</style>
""", unsafe_allow_html=True)


def hero(title: str, subtitle: str) -> None:
    st.markdown(f'<div class="hero"><h1>{title}</h1><p>{subtitle}</p></div>', unsafe_allow_html=True)


def flow(*steps: str) -> None:
    html = '<span class="arrow">→</span>'.join(f'<span class="box">{s}</span>' for s in steps)
    st.markdown(f'<div class="flow">{html}</div>', unsafe_allow_html=True)


# ---------------------------------------------------------------------------
# Session defaults
# ---------------------------------------------------------------------------
for k, v in {"page": PAGES[0], "fallback": True, "offline": False, "messages": [],
             "chat_session": None, "scn_sel": 0, "scn_out": {}, "scn_stats": {}}.items():
    st.session_state.setdefault(k, v)


def go(page: str, question: str | None = None) -> None:
    """Button callback: switch page (and optionally queue a chat question)."""
    st.session_state.page = page
    if question:
        st.session_state.pending = question


# ---------------------------------------------------------------------------
# Cached clients
# ---------------------------------------------------------------------------
@st.cache_resource
def get_rag() -> ChipAssistRAG:
    return ChipAssistRAG(RAGConfig())


@st.cache_resource
def get_classifier():
    from classifier import ViolationClassifier
    return ViolationClassifier()


@st.cache_resource
def get_store():
    from results_store import ResultsStore
    return ResultsStore()


# ---------------------------------------------------------------------------
# Demo cache (replay safety net)
# ---------------------------------------------------------------------------
def _ckey(*parts: str) -> str:
    # Cache-file key only, not a security use (keeps existing .demo_cache names valid).
    return hashlib.sha1("|".join(parts).encode("utf-8"), usedforsecurity=False).hexdigest()[:16]


def cache_put(kind: str, key: str, data: dict) -> None:
    CACHE_DIR.mkdir(exist_ok=True)
    (CACHE_DIR / f"{kind}_{key}.json").write_text(json.dumps(data, default=str), encoding="utf-8")


def cache_get(kind: str, key: str):
    p = CACHE_DIR / f"{kind}_{key}.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None


def _replay(kind: str, key: str, err: str | None = None):
    c = cache_get(kind, key)
    if c:
        c["cached"], c["error"] = True, err
    return c


# ---------------------------------------------------------------------------
# Core actions: ask + classify (with replay)
# ---------------------------------------------------------------------------
def mode_of(question: str) -> str:
    return prompts.mode_for(question)


def ask(question: str, session_id: str | None = None) -> dict:
    key = _ckey("rag", question)
    if st.session_state.offline:
        c = _replay("rag", key)
        if c:
            return c
        raise RuntimeError("Offline replay is on and this question hasn't been answered before.")
    try:
        r = get_rag().ask(question, session_id=session_id)
    except Exception as exc:  # noqa: BLE001
        if st.session_state.fallback:
            c = _replay("rag", key, f"{type(exc).__name__}: {exc}")
            if c:
                return c
        raise
    data = _rag_data(r)
    cache_put("rag", key, {**data, "session_id": None})
    return data


def _rag_data(r) -> dict:
    return {"answer": r.answer, "latency": r.latency_s, "session_id": r.session_id, "cached": False,
            "ttft": r.ttft_s, "tier": r.tier, "model_id": r.model_id,
            "answer_cache": r.from_answer_cache, "usage": r.usage,
            "sources": [{"uri": s.uri, "snippet": s.snippet, "score": s.score} for s in r.sources]}


def ask_streaming(question: str, session_id: str | None, mode: str) -> dict:
    """Chat answer that streams into the page as the model writes it.

    Offline replay and the demo-cache fallback behave exactly like ask().
    """
    key = _ckey("rag", question)
    if st.session_state.offline:
        data = ask(question, session_id)
        render_answer(data, 10.0, mode)
        return data
    status = st.empty()
    status.caption("🔎 Searching the knowledge lake…")
    try:
        stream = get_rag().ask_stream(question, session_id=session_id)

        def chunks():
            first = True
            for text in stream:
                if first:
                    status.empty()
                    first = False
                yield text

        render_pills(mode)
        st.write_stream(chunks())
        status.empty()
        data = _rag_data(stream.result)
    except Exception as exc:  # noqa: BLE001
        status.empty()
        c = _replay("rag", key, f"{type(exc).__name__}: {exc}") if st.session_state.fallback else None
        if not c:
            raise
        render_answer(c, 10.0, mode)
        return c
    cache_put("rag", key, {**data, "session_id": None})
    render_answer(data, 10.0, mode, show_body=False)
    return data


def classify(kind: str, records: list[str], label: str) -> dict:
    key = _ckey("cls", kind, *records)
    if st.session_state.offline:
        c = _replay("cls", key)
        if c:
            return c
        raise RuntimeError("Offline replay is on and this report hasn't been classified before.")
    t0 = time.perf_counter()
    try:
        rows = get_classifier().classify(kind, records)
    except Exception as exc:  # noqa: BLE001
        if st.session_state.fallback:
            c = _replay("cls", key, f"{type(exc).__name__}: {exc}")
            if c:
                return c
        raise
    for i, r in enumerate(rows):
        try:
            idx = int(r.get("id", i + 1)) - 1
        except (TypeError, ValueError):
            idx = i
        r["record"] = records[idx] if 0 <= idx < len(records) else None
        r["source"] = label
    res = {"kind": kind, "rows": rows, "elapsed": round(time.perf_counter() - t0, 1), "cached": False}
    cache_put("cls", key, res)
    return res


def parse_any(text: str):
    """Raw report or pre-parsed rule=/type= records -> (format, kind, records)."""
    fmt, vios = parse_report(text)
    if vios:
        return fmt, vios[0].kind, [v.record for v in vios]
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    drc = [ln for ln in lines if ln.startswith("rule=")]
    tim = [ln for ln in lines if ln.startswith("type=")]
    if drc or tim:
        return ("parsed records", "drc", drc) if len(drc) >= len(tim) else ("parsed records", "timing", tim)
    return fmt, None, []


def load_sample(name: str) -> str:
    return (SAMPLES / name).read_text(encoding="utf-8", errors="replace")


def sample_files(exts=(".rdb", ".rpt", ".txt")) -> list[str]:
    return sorted(f.name for f in SAMPLES.glob("*") if f.suffix in exts) if SAMPLES.exists() else []


# ---------------------------------------------------------------------------
# Renderers
# ---------------------------------------------------------------------------
def render_pills(mode: str | None, data: dict | None = None) -> None:
    data = data or {}
    pills = MODE_PILL.get(mode, "") if mode else ""
    if data.get("answer_cache"):
        pills += TIER_PILL["cache"]
    elif data.get("tier") in TIER_PILL:
        pills += TIER_PILL[data["tier"]]
    if data.get("cached"):
        pills += '<span class="pill pill-cache">♻️ replayed from cache</span>'
    if pills:
        st.markdown(pills, unsafe_allow_html=True)


def render_answer(data: dict, target_s: float = 10.0, mode: str | None = None,
                  show_body: bool = True) -> None:
    """Pills + answer + metrics. show_body=False after a streamed answer, where
    the text is already on the page; then only the model pill and metrics follow."""
    if show_body:
        render_pills(mode, data)
        if data.get("error"):
            st.caption(f"Live call failed ({data['error'][:120]}), showing the last good answer.")
        st.markdown(data["answer"])
    else:
        render_pills(None, {k: data.get(k) for k in ("tier", "answer_cache")})
    lat, srcs = data.get("latency"), data.get("sources") or []
    c = st.columns(3)
    if lat is not None:
        c[0].metric("Response time", f"{lat:.1f} s", f"target < {target_s:.0f} s",
                    delta_color="normal" if lat < target_s else "inverse")
    c[1].metric("Sources cited", len(srcs))
    if data.get("ttft") is not None and not data.get("answer_cache"):
        c[2].metric("First words after", f"{data['ttft']:.1f} s")
    usage = data.get("usage") or {}
    if usage.get("cache_read_tokens"):
        st.caption(f"Prompt cache: {usage['cache_read_tokens']:,} input tokens reused")
    if srcs:
        with st.expander(f"📚 Sources ({len(srcs)})"):
            for i, s in enumerate(srcs, 1):
                score = f" · score {s['score']:.3f}" if s.get("score") is not None else ""
                name = (s.get("uri") or "unknown").rsplit("/", 1)[-1]
                st.markdown(f"**[{i}] {name}**{score}  \n`{s.get('uri')}`")
                snip = s.get("snippet") or ""
                st.caption(snip[:300] + ("…" if len(snip) > 300 else ""))


def triage_df(rows: list[dict]) -> pd.DataFrame:
    out = []
    for r in sorted(rows, key=lambda r: (SEV_ORDER.get(r.get("severity"), 3), -float(r.get("confidence") or 0))):
        fix = r.get("fix") or "; ".join(r.get("fix_strategies") or [])
        out.append({
            "#": r.get("id") or r.get("violation_id"),
            "type": r.get("category") or r.get("violation_type") or "other",
            "severity": SEV_BADGE.get(r.get("severity"), r.get("severity")),
            "confidence": float(r.get("confidence") or 0),
            "review": "⚠️" if r.get("needs_review") else "",
            "root cause": r.get("root_cause"),
            "recommended fix": fix,
            "violation": r.get("record"),
        })
    return pd.DataFrame(out)


def render_triage(res: dict, key: str, target_s: float = 30.0) -> None:
    rows, kind = res["rows"], res["kind"]
    sev = Counter(r.get("severity") for r in rows)
    if res.get("cached"):
        st.markdown('<span class="pill pill-cache">♻️ replayed from cache</span>', unsafe_allow_html=True)
    m = st.columns(5)
    m[0].metric("Violations", len(rows))
    m[1].metric("🔴 Critical", sev.get("critical", 0))
    m[2].metric("🟠 Major", sev.get("major", 0))
    m[3].metric("⚠️ Needs review", sum(1 for r in rows if r.get("needs_review")))
    if res.get("elapsed") is not None:
        m[4].metric("Triage time", f"{res['elapsed']:.1f} s", f"vs 2–4 h manual",
                    delta_color="normal" if res["elapsed"] < target_s else "inverse")

    df = triage_df(rows)
    st.dataframe(df, hide_index=True, column_config={
        "confidence": st.column_config.ProgressColumn("confidence", min_value=0.0, max_value=1.0, format="%.2f"),
        "root cause": st.column_config.TextColumn(width="large"),
        "recommended fix": st.column_config.TextColumn(width="large"),
    })

    crit = [r for r in rows if r.get("severity") == "critical"]
    c1, c2 = st.columns([3, 2])
    with c1:
        st.markdown("**By category**")
        st.bar_chart(df["type"].value_counts())
    with c2:
        st.markdown("**Fix these first**")
        if not crit:
            st.success("No critical violations 🎉")
        for r in crit:
            fix = r.get("fix") or "; ".join(r.get("fix_strategies") or [])
            st.markdown(
                f'<div class="card"><h4>🔴 {r.get("category") or r.get("violation_type")}</h4>'
                f'<div class="muted">{r.get("root_cause") or ""}</div>'
                f'<div style="margin-top:.35rem"><b>Fix:</b> {fix}</div></div>',
                unsafe_allow_html=True)

    d1, d2, _ = st.columns([1, 1, 4])
    d1.download_button("⬇️ CSV", df.to_csv(index=False), f"chipassist_{kind}.csv", "text/csv", key=f"{key}_csv")
    d2.download_button("⬇️ JSON", json.dumps(rows, indent=2, default=str), f"chipassist_{kind}.json",
                       "application/json", key=f"{key}_json")


# ---------------------------------------------------------------------------
# Health checks
# ---------------------------------------------------------------------------
@st.cache_data(ttl=60, show_spinner="Checking AWS services…")
def health_checks(region: str, bucket: str, table: str, fn: str, kb_id: str, model: str) -> dict:
    checks: dict = {}

    def run(name, f):
        try:
            checks[name] = (True, str(f()))
        except Exception as exc:  # noqa: BLE001
            checks[name] = (False, f"{type(exc).__name__}: {exc}"[:160])

    run("AWS credentials",
        lambda: "account " + boto3.client("sts", region_name=region).get_caller_identity()["Account"])

    def kb():
        if not kb_id:
            raise ValueError("CHIPASSIST_KB_ID not set")
        k = boto3.client("bedrock-agent", region_name=region).get_knowledge_base(knowledgeBaseId=kb_id)
        k = k["knowledgeBase"]
        return f"{k.get('name', kb_id)} · {k.get('status')}"
    run("Knowledge Base", kb)

    def mdl():
        b = boto3.client("bedrock", region_name=region)
        if model.split(".")[0] in ("us", "eu", "apac", "au", "jp", "global"):
            p = b.get_inference_profile(inferenceProfileIdentifier=model)
            return f"{model} · {p.get('status')}"
        d = b.get_foundation_model(modelIdentifier=model)["modelDetails"]
        return f"{model} · {d.get('modelLifecycle', {}).get('status')}"
    run("Claude model", mdl)

    def s3b():
        boto3.client("s3", region_name=region).head_bucket(Bucket=bucket)
        return f"s3://{bucket}"
    run("S3 knowledge lake", s3b)

    def tbl():
        t = boto3.client("dynamodb", region_name=region).describe_table(TableName=table)["Table"]
        return f"{table} · {t['TableStatus']} · ~{t.get('ItemCount', 0)} items"
    run("DynamoDB results", tbl)

    def lam():
        c = boto3.client("lambda", region_name=region).get_function_configuration(FunctionName=fn)
        auto = c.get("Environment", {}).get("Variables", {}).get("AUTO_CLASSIFY", "?")
        return f"{fn} · {c.get('State', '?')} · AUTO_CLASSIFY={auto}"
    run("Pipeline Lambda", lam)
    return checks


# ---------------------------------------------------------------------------
# Demo scenarios + SKY130 bonus
# ---------------------------------------------------------------------------
SCENARIOS = [
    dict(id="s1", n=1, title="Tool syntax Q&A", kind="rag",
         prompt="What is the SDC command for a 500MHz clock with 50% duty cycle?",
         pain="Day-1 productivity — no manual searching",
         before="30–60 min digging through a 500-page manual", after="10–30 s, cited answer",
         expect="Exact SDC syntax + documentation citation"),
    dict(id="s2", n=2, title="Verilog code generation", kind="rag",
         prompt="Write a 16-to-1 MUX module in Verilog",
         pain="Stop rewriting scripts from scratch",
         before="1–2 weeks for a first module", after="Minutes (AI-generated + review)",
         expect="Complete, synthesizable Verilog"),
    dict(id="s3", n=3, title="Debug assistance", kind="rag",
         prompt="This DRC error says metal1 spacing violation at (234, 567). What should I do?",
         pain="A senior engineer on demand",
         before="Blocked waiting for senior review", after="Root cause + fix steps in seconds",
         expect="Root cause + fix steps + citations"),
    dict(id="s4", n=4, title="Methodology guidance", kind="rag",
         prompt="What is the standard flow for timing closure in Synopsys ICC2?",
         pain="Self-service flow knowledge",
         before="Months of mentoring", after="Step-by-step guide on demand",
         expect="Step-by-step methodology guide"),
    dict(id="s5", n=5, title="Script generation", kind="rag",
         prompt="Generate a Tcl script to run timing analysis and report violations",
         pain="Automation from Day 1",
         before="2–8 hours writing the script", after="10–20 min (AI + review)",
         expect="Production-quality Tcl script"),
    dict(id="s6", n=6, title="DRC classification", kind="cls", files=["calibre_drc.rdb"],
         pain="Expert-level triage without years of experience",
         before="2–4 hours per tape-out, by hand", after="15–30 min with AI classification",
         expect="Category + severity + root cause + fix per violation"),
    dict(id="s7", n=7, title="Timing (STA) analysis", kind="cls", files=["pt_timing.rpt", "pt_constraint.rpt"],
         pain="Timing closure without tribal knowledge",
         before="3–5 trial-and-error iterations", after="1–2 AI-guided iterations",
         expect="Classified violations, ranked, with fix strategies"),
    dict(id="s8", n=8, title="LSF job submission", kind="rag",
         prompt="How do I submit a Calibre DRC run to the verif queue with 16 cores on one host and reserve 32 GB?",
         pain="Day-1 productivity on the compute farm",
         before="Wait for a senior engineer to explain bsub", after="Exact command + every flag explained",
         expect='bsub -q verif -n 16 -R "span[hosts=1] rusage[mem=32000]" …'),
    dict(id="s9", n=9, title="LSF debug & monitoring", kind="rag",
         prompt="My job 80421 is stuck in PEND - why, and how do I check queue/host status and "
                "submit a 1000-seed regression array?",
         pain="Self-service cluster troubleshooting",
         before="Tribal knowledge of scheduler behaviour", after="Cited bjobs/bqueues/bhosts guidance",
         expect='bjobs -l 80421, bqueues/bhosts, bsub -J "regr[1-1000]" …'),
    dict(id="s10", n="★", title="Open-source PDK (bonus)", kind="rag",
         prompt="What is the minimum met1 spacing in SKY130, and which rule checks it?",
         pain="Open-source PDK knowledge on tap",
         before="Searching the SKY130 rule tables", after="Cited rule + value",
         expect="Rule m1.2 · 0.140 µm (from the SKY130 docs in the lake)"),
]


def run_scenario(s: dict):
    if s["kind"] == "rag":
        return "rag", ask(s["prompt"])
    records, kind = [], None
    for f in s["files"]:
        _, k, recs = parse_any(load_sample(f))
        kind = kind or k
        records += recs
    if not records:
        raise RuntimeError(f"No violations parsed from {', '.join(s['files'])} — are they in samples/?")
    return "cls", {"records": records, **classify(kind, records, " + ".join(s["files"]))}


def _scn_step(d: int) -> None:
    st.session_state.scn_sel = max(0, min(len(SCENARIOS) - 1, st.session_state.scn_sel + d))


# ===========================================================================
# Pages
# ===========================================================================
def page_overview():
    hero("🔧 ChipAssist", "A GenAI mentor that takes new EDA engineers from months of ramp-up to days — "
                         "built on Amazon Bedrock, Knowledge Bases, Lambda and DynamoDB.")
    m = st.columns(4)
    m[0].metric("New-engineer onboarding", "Days–weeks", "from 3–6 months", delta_color="off")
    m[1].metric("DRC triage", "15–30 min", "from 2–4 h per tape-out", delta_color="off")
    m[2].metric("Timing closure", "1–2 iterations", "from 3–5", delta_color="off")
    m[3].metric("Tool syntax lookup", "10–30 s", "from 30–60 min", delta_color="off")

    st.subheader("How it works")
    st.markdown("**Ask** — knowledge Q&A, code generation, LSF help")
    flow("👩‍💻 Engineer question", "🧭 Mode router<br><small>EDA · code · LSF</small>",
         "🔎 Bedrock KB Retrieve<br><small>managed search, top-5</small>",
         "🧠 Claude Sonnet 4.6<br><small>Converse, grounded</small>", "📚 Answer + citations")
    st.markdown("**Triage** — DRC / timing classification pipeline")
    flow("📄 Calibre / PrimeTime report", "🪣 S3 raw-reports/", "λ Parser Lambda",
         "📝 Parsed records<br><small>drc-rules/ · timing-reports/</small>",
         "🧠 Claude few-shot classify", "🗄️ DynamoDB trends")

    st.subheader("What's built")
    built = pd.DataFrame([
        ("3.1", "Python environment", "requirements.txt · setup.sh"),
        ("3.2", "RAG pipeline (Retrieve + Converse, managed KB)", "rag_pipeline.py"),
        ("3.3 / 3.7 / 3.9", "EDA, code-gen and LSF prompts with routing", "prompts.py"),
        ("3.4 / 3.5", "Few-shot DRC (real SKY130 rules) + timing classification", "prompts.py · classifier.py"),
        ("3.6", "Calibre + PrimeTime report parser, S3-triggered Lambda", "report_parser.py · lambda_function.py"),
        ("DB", "Classification results + trends", "results_store.py → DynamoDB"),
        ("KB", "Open-source docs: OpenROAD, ORFS, Yosys, SKY130", "ingest_local_opensrc.sh"),
        ("3.8", "This demo app", "app.py"),
    ], columns=["Plan step", "Capability", "Files"])
    st.dataframe(built, hide_index=True)

    st.subheader("System health")
    cfg = RAGConfig()
    h = health_checks(REGION, BUCKET, TABLE, LAMBDA_FN, cfg.kb_id, cfg.model_arn)
    cols = st.columns(3)
    for i, (name, (ok, detail)) in enumerate(h.items()):
        cols[i % 3].markdown(
            f'<div class="card"><h4>{"✅" if ok else "❌"} {name}</h4><div class="muted">{detail}</div></div>',
            unsafe_allow_html=True)
    if st.button("↻ Re-check"):
        health_checks.clear()
        st.rerun()
    c1, c2 = st.columns(2)
    c1.button("▶ Start the guided demo", type="primary", on_click=go, args=(PAGES[1],))
    c2.button("💬 Ask a question", on_click=go, args=(PAGES[2],))


def page_guided():
    hero("🎬 Guided demo", "Each scenario is a pain point a new EDA engineer hits in their first week — "
                          "and what ChipAssist does about it.")
    titles = [f"{s['n']}. {s['title']}" + (" ✅" if s["id"] in st.session_state.scn_out else "")
              for s in SCENARIOS]
    c1, c2, c3 = st.columns([1, 8, 1])
    c1.button("◀", on_click=_scn_step, args=(-1,), disabled=st.session_state.scn_sel == 0, key="scn_prev")
    c2.selectbox("Scenario", list(range(len(SCENARIOS))), format_func=lambda i: titles[i],
                 key="scn_sel", label_visibility="collapsed")
    c3.button("▶", on_click=_scn_step, args=(1,), disabled=st.session_state.scn_sel == len(SCENARIOS) - 1,
              key="scn_next")
    s = SCENARIOS[st.session_state.scn_sel]

    left, right = st.columns([3, 2])
    with left:
        mode = "cls" if s["kind"] == "cls" else mode_of(s["prompt"])
        st.markdown(f"### {s['n']}. {s['title']}  ", unsafe_allow_html=True)
        st.markdown(MODE_PILL[mode], unsafe_allow_html=True)
        if s["kind"] == "rag":
            st.markdown("**The new engineer asks:**")
            st.info(s["prompt"])
        else:
            st.markdown("**The new engineer has a report to triage:**")
            st.info(" + ".join(f"`samples/{f}`" for f in s["files"]))
    with right:
        st.markdown(
            f'<div class="card"><table class="ba">'
            f'<tr><td>Onboarding pain</td><td>{s["pain"]}</td></tr>'
            f'<tr><td>Without ChipAssist</td><td>{s["before"]}</td></tr>'
            f'<tr><td>With ChipAssist</td><td>{s["after"]}</td></tr>'
            f'<tr><td>Expected result</td><td>{s["expect"]}</td></tr></table></div>',
            unsafe_allow_html=True)

    if st.button("▶ Run live", type="primary", key=f"run_{s['id']}"):
        with st.spinner("ChipAssist is working…"):
            try:
                st.session_state.scn_out[s["id"]] = run_scenario(s)
            except Exception as exc:  # noqa: BLE001
                st.error(f"{type(exc).__name__}: {exc}")

    out = st.session_state.scn_out.get(s["id"])
    if out:
        kind, data = out
        with st.container(border=True):
            if kind == "rag":
                render_answer(data, 10.0, mode)
            else:
                with st.expander(f"📝 Step 1 — parsed {len(data['records'])} violations from the raw report"):
                    st.code("\n".join(data["records"]), language="text")
                st.markdown("**Step 2 — classified by Claude with few-shot SKY130 examples**")
                render_triage(data, key=f"g_{s['id']}")

    with st.expander("🧰 Demo prep — warm the cache & scoreboard"):
        st.caption("Runs every scenario once and caches the results, so 'Replay from cache' "
                   "can rescue the live demo if AWS has a bad moment.")
        if st.button("🔥 Warm the cache (run all scenarios)"):
            bar = st.progress(0.0)
            for i, sc in enumerate(SCENARIOS):
                t0 = time.perf_counter()
                try:
                    st.session_state.scn_out[sc["id"]] = run_scenario(sc)
                    ok = True
                except Exception:  # noqa: BLE001
                    ok = False
                st.session_state.scn_stats[sc["id"]] = (ok, round(time.perf_counter() - t0, 1))
                bar.progress((i + 1) / len(SCENARIOS), text=f"{sc['n']}. {sc['title']}")
        if st.session_state.scn_stats:
            st.dataframe(pd.DataFrame([
                {"scenario": f"{sc['n']}. {sc['title']}",
                 "result": "✅" if st.session_state.scn_stats[sc["id"]][0] else "❌",
                 "time (s)": st.session_state.scn_stats[sc["id"]][1],
                 "target (s)": 30 if sc["kind"] == "cls" else 10}
                for sc in SCENARIOS if sc["id"] in st.session_state.scn_stats]), hide_index=True)


def page_chat():
    hero("💬 Ask ChipAssist", "Grounded answers from the knowledge lake. Questions are routed automatically "
                             "to EDA Q&A, code generation or LSF mode.")
    sugg = ["What is the SDC command for a 500MHz clock with 50% duty cycle?",
            "Write a 4-bit synchronous counter in SystemVerilog",
            "How do I run global placement in OpenROAD?",
            "My LSF job is stuck in PEND — how do I find out why?"]
    cols = st.columns(len(sugg) + 1)
    for i, q in enumerate(sugg):
        cols[i].button(q[:42] + ("…" if len(q) > 42 else ""), key=f"sugg{i}", help=q,
                       on_click=go, args=(PAGES[2], q))
    if cols[-1].button("🗑️ New chat"):
        st.session_state.messages, st.session_state.chat_session = [], None
        st.rerun()

    for m in st.session_state.messages:
        with st.chat_message(m["role"]):
            if m["role"] == "user":
                st.markdown(m["content"])
            else:
                render_answer(m["data"], 10.0, m.get("mode"))

    q = st.chat_input("Ask an EDA, scripting or LSF question…") or st.session_state.pop("pending", None)
    if q:
        st.session_state.messages.append({"role": "user", "content": q})
        with st.chat_message("user"):
            st.markdown(q)
        with st.chat_message("assistant"):
            mode = mode_of(q)
            try:
                data = ask_streaming(q, st.session_state.chat_session, mode)
                if data.get("session_id"):
                    st.session_state.chat_session = data["session_id"]
                st.session_state.messages.append({"role": "assistant", "data": data, "mode": mode})
            except Exception as exc:  # noqa: BLE001
                st.error(f"{type(exc).__name__}: {exc}")


def page_triage():
    hero("🔍 Triage reports", "Drop in a Calibre DRC or PrimeTime STA report: ChipAssist parses it, classifies "
                             "every violation and tells a new engineer what to fix first.")
    flow("1 · Parse", "2 · Classify with Claude", "3 · Rank by severity", "4 · Save trend to DynamoDB")
    src = st.radio("Report source", ["Sample reports", "Upload a file", "Knowledge lake (S3)"], horizontal=True)
    text, label = None, None
    if src == "Sample reports":
        files = sample_files()
        if not files:
            st.warning("No files in samples/ next to app.py.")
        else:
            label = st.selectbox("Sample", files, index=files.index("calibre_drc.rdb") if "calibre_drc.rdb" in files else 0)
            text = load_sample(label)
    elif src == "Upload a file":
        up = st.file_uploader("Report", type=["rdb", "db", "rpt", "txt", "log", "drc", "sta"])
        if up:
            text, label = up.getvalue().decode("utf-8", errors="replace"), up.name
    else:
        uri = st.text_input("S3 file", f"s3://{BUCKET}/drc-rules/parsed/calibre_drc.txt")
        if st.button("Load from S3"):
            try:
                b, _, k = uri[len("s3://"):].partition("/")
                body = boto3.client("s3", region_name=REGION).get_object(Bucket=b, Key=k)["Body"].read()
                st.session_state.lake_file = (uri, body.decode("utf-8", errors="replace"))
            except Exception as exc:  # noqa: BLE001
                st.error(f"Could not read {uri}: {exc}")
        if st.session_state.get("lake_file", (None,))[0] == uri:
            label, text = st.session_state.lake_file

    if not text:
        return
    fmt, kind, records = parse_any(text)
    if not records:
        st.warning(f"No violations found (detected format: `{fmt}`).")
        return
    st.success(f"**{label}** · format `{fmt}` · **{len(records)} {kind.upper()} violations** parsed")
    c1, c2 = st.columns(2)
    with c1:
        st.markdown("**Raw report**")
        st.code("\n".join(text.splitlines()[:40]) + ("\n…" if len(text.splitlines()) > 40 else ""), language="text")
    with c2:
        st.markdown("**Parsed records (what Claude sees)**")
        st.code("\n".join(records), language="text")

    b1, b2 = st.columns([1, 3])
    save = b2.checkbox("Save results to DynamoDB", value=False, disabled=st.session_state.offline)
    if b1.button("🚀 Classify", type="primary"):
        with st.spinner(f"Classifying {len(records)} violations…"):
            try:
                res = classify(kind, records, label)
                st.session_state.triage = (label, res)
                if save and not res.get("cached"):
                    run_id = get_store().save_run(kind, res["rows"])
                    st.toast(f"Saved to DynamoDB as run {run_id}", icon="🗄️")
            except Exception as exc:  # noqa: BLE001
                st.error(f"{type(exc).__name__}: {exc}")
    t = st.session_state.get("triage")
    if t and t[0] == label:
        render_triage(t[1], key="triage")


def page_pipeline():
    hero("⚡ Live pipeline", "Upload a report to S3 and watch the serverless pipeline parse, classify and store it — "
                            "no human in the loop.")
    flow(f"🪣 s3://{BUCKET}/raw-reports/", f"λ {LAMBDA_FN}", "📝 parsed records → lake",
         "🧠 Claude classify", f"🗄️ {TABLE}")
    if st.session_state.offline:
        st.info("Offline replay is on — the live pipeline needs AWS. Turn it off in the sidebar.")
        return
    files = sample_files((".rdb", ".rpt"))
    if not files:
        st.warning("Put calibre_drc.rdb / pt_timing.rpt in samples/ first.")
        return
    pick = st.selectbox("Report to send", files)
    if st.button("🚀 Upload and watch", type="primary"):
        text = load_sample(pick)
        _, kind, records = parse_any(text)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
        base = pick.rsplit(".", 1)[0]
        raw_key = f"raw-reports/demo_{stamp}_{pick}"
        txt_key = f"{'drc-rules' if kind == 'drc' else 'timing-reports'}/parsed/demo_{stamp}_{base}.txt"
        txt_uri = f"s3://{BUCKET}/{txt_key}"
        since = (datetime.now(timezone.utc) - timedelta(seconds=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
        s3 = boto3.client("s3", region_name=REGION)
        t0 = time.time()
        with st.status("Running the pipeline…", expanded=True) as status:
            try:
                s3.put_object(Bucket=BUCKET, Key=raw_key, Body=text.encode("utf-8"))
            except Exception as exc:  # noqa: BLE001
                status.update(label="Upload failed", state="error")
                st.error(f"{type(exc).__name__}: {exc}")
                return
            st.write(f"✅ **1 · Uploaded** `s3://{BUCKET}/{raw_key}`")
            st.write("⏳ 2 · Waiting for the parser Lambda…")
            parsed = False
            for _ in range(30):
                try:
                    s3.head_object(Bucket=BUCKET, Key=txt_key)
                    parsed = True
                    break
                except Exception:  # noqa: BLE001
                    time.sleep(2)
            if not parsed:
                status.update(label="No parser output after 60 s", state="error")
                st.warning("Check the S3 trigger on raw-reports/ and the logs:  "
                           f"`MSYS_NO_PATHCONV=1 aws logs tail /aws/lambda/{LAMBDA_FN} --since 10m`")
                return
            st.write(f"✅ **2 · Parsed** {len(records)} violations → `{txt_uri}` ({time.time() - t0:.0f} s)")
            st.write("⏳ 3 · Waiting for Claude classification + DynamoDB…")
            items: list = []
            for _ in range(45):
                try:
                    items = [i for i in get_store().query_kind(kind, since) if i.get("source") == txt_uri]
                except Exception as exc:  # noqa: BLE001
                    st.error(f"DynamoDB query failed: {exc}")
                    break
                if items:
                    break
                time.sleep(3)
            if not items:
                status.update(label="Parsed, but no classification stored yet", state="error")
                st.warning("Is AUTO_CLASSIFY=true on the Lambda, and does its role allow Bedrock + DynamoDB? "
                           "The Lambda log line shows a classification_error if Claude failed.")
                return
            total = time.time() - t0
            st.write(f"✅ **3 · Classified & stored** as run `{items[0].get('run_id')}` ({total:.0f} s end to end)")
            status.update(label=f"Pipeline complete in {total:.0f} s", state="complete", expanded=False)
        st.session_state.pipe = {"kind": kind, "rows": items, "elapsed": round(total, 1), "cached": False}
    if st.session_state.get("pipe"):
        render_triage(st.session_state.pipe, key="pipe", target_s=120)


def page_trends():
    hero("📈 Trends", "Every classification is stored in DynamoDB, so teams can see which rules and paths keep "
                     "coming back — and new engineers learn from them.")
    c1, c2, c3 = st.columns([1, 1, 1])
    kind = c1.selectbox("Kind", ["drc", "timing"])
    since = c2.date_input("Since", value=datetime.now().date() - timedelta(days=30))
    c3.write("")
    if c3.button("Load trends", type="primary", disabled=st.session_state.offline):
        try:
            st.session_state.trend = (kind, get_store().query_kind(kind, since.strftime("%Y-%m-%d")))
        except Exception as exc:  # noqa: BLE001
            st.error(f"Could not query DynamoDB: {exc}")
    tr = st.session_state.get("trend")
    if not tr or tr[0] != kind:
        st.caption("Pick a kind and click **Load trends**.")
        return
    items = tr[1]
    if not items:
        st.info("No results yet — classify a report with 'Save to DynamoDB', or use the Live pipeline page.")
        return
    df = pd.DataFrame(items)
    m = st.columns(4)
    m[0].metric("Violations", len(df))
    m[1].metric("Runs", df["run_id"].nunique())
    m[2].metric("🔴 Critical", int((df["severity"] == "critical").sum()))
    m[3].metric("⚠️ Review queue", int(df["needs_review"].astype(bool).sum()))
    g1, g2 = st.columns(2)
    with g1:
        st.markdown("**By day and severity**")
        daily = df.pivot_table(index="run_date", columns="severity", values="sk", aggfunc="count", fill_value=0)
        st.bar_chart(daily[[c for c in ["critical", "major", "minor"] if c in daily]])
    with g2:
        st.markdown("**By category**")
        st.bar_chart(df["category"].value_counts())
    st.markdown("**Human review queue** (critical or low confidence)")
    q = df[df["needs_review"].astype(bool)]
    cols = [c for c in ["run_ts", "category", "severity", "confidence", "root_cause", "record", "source"] if c in q]
    st.dataframe(q[cols].sort_values("run_ts", ascending=False), hide_index=True)
    st.markdown("**Files with the most violations**")
    st.dataframe(df["source"].value_counts().head(10).rename("violations"))


@st.cache_data(ttl=300, show_spinner="Scanning the knowledge lake…")
def lake_inventory(bucket: str, region: str) -> pd.DataFrame:
    s3 = boto3.client("s3", region_name=region)
    rows = []
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket):
        for o in page.get("Contents", []):
            k = o["Key"]
            if k.endswith("/"):
                continue
            parts = k.split("/")
            rows.append({"folder": parts[0] + "/" if len(parts) > 1 else "(root)",
                         "subfolder": "/".join(parts[:2]) + "/" if len(parts) > 2 else (parts[0] + "/" if len(parts) > 1 else "(root)"),
                         "bytes": o["Size"], "ext": os.path.splitext(k)[1].lower() or "(none)"})
    return pd.DataFrame(rows, columns=["folder", "subfolder", "bytes", "ext"])


def page_lake():
    hero("📚 Knowledge lake", f"Everything ChipAssist knows lives in s3://{BUCKET} — tool manuals, methodology, "
                             "code, rule decks and open-source EDA docs.")
    if st.session_state.offline:
        st.info("Offline replay is on — the lake view needs AWS.")
        return
    try:
        df = lake_inventory(BUCKET, REGION)
    except Exception as exc:  # noqa: BLE001
        st.error(f"Could not list s3://{BUCKET}: {exc}")
        return
    if df.empty:
        st.info("The bucket is empty.")
        return
    m = st.columns(4)
    m[0].metric("Files", f"{len(df):,}")
    m[1].metric("Size", f"{df['bytes'].sum() / 1e6:.1f} MB")
    m[2].metric("Folders", df["folder"].nunique())
    oss = df["subfolder"].str.contains("openroad|yosys|sky130", case=False)
    m[3].metric("Open-source docs", f"{int(oss.sum()):,}")

    g = df.groupby("subfolder").agg(files=("bytes", "size"), MB=("bytes", lambda b: round(b.sum() / 1e6, 2)))
    g = g.sort_values("files", ascending=False).reset_index()
    g["indexed by KB"] = g["subfolder"].apply(lambda s: "no (pipeline input)" if s.startswith("raw-reports") else "yes")
    c1, c2 = st.columns([3, 2])
    with c1:
        st.dataframe(g, hide_index=True)
    with c2:
        st.bar_chart(g.set_index("subfolder")["files"].head(15))

    st.markdown("**Try a question grounded in the open-source docs**")
    qs = ["How do I run global placement in OpenROAD?",
          "What does the Yosys synth command do?",
          "What is the minimum met1 spacing in SKY130?",
          "What is the SKY130 antenna ratio limit for met2?"]
    cols = st.columns(len(qs))
    for i, q in enumerate(qs):
        cols[i].button(q, key=f"lakeq{i}", on_click=go, args=(PAGES[2], q))

    st.divider()
    kb_id = RAGConfig().kb_id
    c1, c2 = st.columns([1, 3])
    if c1.button("🔄 Sync Knowledge Base", disabled=not kb_id):
        try:
            ba = boto3.client("bedrock-agent", region_name=REGION)
            ds = ba.list_data_sources(knowledgeBaseId=kb_id)["dataSourceSummaries"][0]["dataSourceId"]
            job = ba.start_ingestion_job(knowledgeBaseId=kb_id, dataSourceId=ds)["ingestionJob"]
            st.success(f"Sync started: {job['ingestionJobId']} ({job['status']})")
        except Exception as exc:  # noqa: BLE001
            st.error(f"Could not start the sync ({exc}). Use Sync in the Bedrock console instead.")
    c2.caption("Re-index after uploading new docs. raw-reports/ should be excluded from the KB data source.")
    if st.button("↻ Refresh inventory"):
        lake_inventory.clear()
        st.rerun()


# ===========================================================================
# Sidebar + routing
# ===========================================================================
with st.sidebar:
    st.markdown("## 🔧 ChipAssist")
    st.caption("AWSome Builder 3 · EDA onboarding assistant")
    st.radio("Navigate", PAGES, key="page", label_visibility="collapsed")
    st.divider()
    st.markdown("**Demo safety net**")
    st.toggle("Replay from cache if AWS fails", key="fallback")
    st.toggle("Offline replay (no AWS calls)", key="offline")
    n_cached = len(list(CACHE_DIR.glob("*.json"))) if CACHE_DIR.exists() else 0
    st.caption(f"♻️ {n_cached} cached results in .demo_cache/")
    st.divider()
    cfg = RAGConfig()
    st.caption(f"Region `{REGION}` · KB `{cfg.kb_id or 'NOT SET'}`  \nModel `{cfg.model_arn}`  \n"
               f"Fast model `{cfg.fast_model_arn if cfg.model_routing else 'routing off'}`  \n"
               f"Prompt cache `{'on' if cfg.prompt_cache else 'off'}` · "
               f"Answer cache `{'on' if cfg.answer_cache else 'off'}`  \n"
               f"Bucket `{BUCKET}`  \nTable `{TABLE}`")

{
    PAGES[0]: page_overview,
    PAGES[1]: page_guided,
    PAGES[2]: page_chat,
    PAGES[3]: page_triage,
    PAGES[4]: page_pipeline,
    PAGES[5]: page_trends,
    PAGES[6]: page_lake,
}[st.session_state.page]()
