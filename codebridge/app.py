"""CodeBridge UI.   Run:  streamlit run app.py      (several users on a server: server_app.py, docs/deploy.md)"""
import json
import threading
import time
from pathlib import Path

import pandas as pd
import streamlit as st

from codebridge.analysis.run import analyze
from codebridge.evaluation.score import score
from codebridge.generator.domains import DOMAINS
from codebridge.generator.generate import DEFAULT_DIFFICULTY, DEFAULT_SIZE, DIFFICULTIES, SIZES, generate
from codebridge.pipeline.graph import (Command, build_graph, job_config, job_result, list_jobs,
                                       pending_interrupt)
from codebridge.sandbox.check import summary as golden_summary
from codebridge.server import server_mode

WS = Path("workspace")
st.set_page_config(page_title="CodeBridge", layout="wide")
ss = st.session_state
SERVER = server_mode()      # several users: sign-in, a folder per user, jobs run by the worker
if SERVER:
    from codebridge.server import ui
    me = ui.require_user()
    WS = me.space.root


@st.cache_resource
def local_graph():
    """One graph for all sessions, checkpointed to workspace/checkpoints.sqlite (jobs survive a restart)."""
    return build_graph()


def get_graph():
    return me.graph() if SERVER else local_graph()


def open_project(path) -> None:
    """Show a project. An uploaded one has no ground truth (ss.gt is None)."""
    path = me.space.project(path) if SERVER else Path(path)
    gt_file = path / "ground_truth.json"
    ss.project, ss.gt = str(path), json.loads(gt_file.read_text()) if gt_file.exists() else None
    for k in ("analysis", "score", "job", "result"):
        ss.pop(k, None)


@st.cache_resource
def running_jobs() -> dict:
    """The jobs the agents are working on now, shared by every tab and device: {job id: staging folder}."""
    return {"lock": threading.Lock(), "jobs": {}}


def is_running(job: dict) -> bool:
    return job["configurable"]["thread_id"] in running_jobs()["jobs"]


def run_job(step, job: dict, staging: str, events: int) -> str | None:
    """Run the agents and keep the result in ss.result. Returns None, or why nothing was started.

    A script goes on after its page is refreshed or closed, so a job opened again could run twice, and two runs
    delete each other's files. So one run per job and per staging folder, and only from the state this page
    shows (`events` = its number of log lines): a gate decided elsewhere is not decided again."""
    tid, now = job["configurable"]["thread_id"], running_jobs()
    with now["lock"]:
        busy = next((t for t, folder in now["jobs"].items() if t == tid or folder == staging), None)
        if busy is None:
            now["jobs"][tid] = staging
    if busy == tid:
        return "the agents are already working on this job, started in another tab or on another device."
    if busy:
        return f"the agents are working on **{busy[:8]}**, which uses the same project. Wait until it has finished."
    try:
        saved = job_result(local_graph(), job)
        if len(saved.get("events", [])) != events:
            ss.result = saved
            return "this job has moved on in another tab or on another device. This page now shows its current state."
        ss.result = local_graph().invoke(step, job)
        return None
    finally:
        with now["lock"]:
            del now["jobs"][tid]


@st.fragment(run_every="4s")
def progress(job: dict) -> None:
    """The agent log while the agents work on a job, maybe for another tab; the review appears when they stop."""
    running = is_running(job)                        # before the state is read, so a job that just ended is current
    res = job_result(local_graph(), job)
    if not running:
        ss.result = res
        st.rerun()
    st.info(f"The agents are working on **{job['configurable']['thread_id'][:8]}**. This can take several minutes. "
            "This page updates by itself, and opening the job again does not start it twice.")
    st.dataframe(pd.DataFrame(res.get("events", [])), width="stretch", hide_index=True)


def open_job(job: dict):
    """Open any saved job (FR-O8): its project, its state, and a job stopped mid-run continues."""
    if SERVER:
        open_project(job["project_dir"])
        ss.job = job_config(job["thread_id"])
        st.rerun()
    gt_file = Path(job["project_dir"], "ground_truth.json")
    if not gt_file.exists():
        st.sidebar.warning(f"{job['project']} has no ground truth (a real project): continue it with "
                           f"`python cli.py resume {job['thread_id']}`.")
        return
    graph = get_graph()
    for k in ("analysis", "score"):
        ss.pop(k, None)
    ss.project, ss.gt = job["project_dir"], json.loads(gt_file.read_text())
    ss.job = job_config(job["thread_id"])
    ss.result = job_result(graph, ss.job)
    if pending_interrupt(ss.result) is None and job["next"]:
        with st.spinner("This job had stopped. The agents continue from the last saved step; this can take several "
                        "minutes."):
            if why := run_job(None, ss.job, ss.result["staging_dir"], len(ss.result.get("events", []))):
                ss.notice = f"Not started again: {why}"
    st.rerun()


def open_existing():
    """Open the project picked in the sidebar. Runs on a change of the pick only: a pick left in the box must
    not replace a job opened later."""
    if ss.existing_project:
        open_project(ss.existing_project)


def job_order(j: dict) -> tuple:
    """Gate-study jobs first, the ones still to review on top; other jobs keep their order (newest first)."""
    study = j["thread_id"].startswith("study-")
    return (not study, study and j["status"] == "published", j["thread_id"] if study else "")


st.title("CodeBridge")
st.caption("Zero-LLM legacy Java EE generator with ground truth, plus a 9-agent LangGraph pipeline "
           "that migrates it to Spring Boot 3 behind two human review gates.")
if "notice" in ss:
    st.warning(ss.pop("notice"))

# ---------------------------------------------------------------------------- sidebar
with st.sidebar:
    if SERVER:
        me.account()
        st.divider()
    st.header("1. Choose a legacy project" if SERVER else "1. Generate a legacy project")
    seed = st.number_input("Seed", min_value=0, value=42, step=1)
    domain = st.selectbox("Domain", ["random"] + sorted(DOMAINS))
    size = st.selectbox("Size", list(SIZES), index=list(SIZES).index(DEFAULT_SIZE),
                        help="small ~1,300-2,000 lines, medium ~3,300-4,500, large ~5,500-6,500")
    difficulty = st.selectbox("Difficulty", list(DIFFICULTIES), index=list(DIFFICULTIES).index(DEFAULT_DIFFICULTY),
                              help="moderate and hard add reflective calls, interfaces with several "
                                   "implementations, rules split into predicate methods and nested ifs")
    if st.button("Generate", type="primary", width="stretch") and (not SERVER or me.allow("generate")):
        p, gt = generate(int(seed), WS / "generated", None if domain == "random" else domain, size, difficulty)
        ss.project, ss.gt = str(p), gt
        for k in ("analysis", "score", "job", "result"):
            ss.pop(k, None)
    if SERVER and (uploaded := me.upload()):
        open_project(uploaded)
    existing = ([str(p) for p in me.space.projects()] if SERVER else
                sorted(str(p) for p in (WS / "generated").glob("*-legacy-*") if p.is_dir()))
    if existing:
        st.selectbox("Or open an existing project", [""] + existing, key="existing_project", on_change=open_existing,
                     format_func=(lambda p: Path(p).name) if SERVER else str)
    st.divider()
    st.header("2. Migration jobs")
    jobs = sorted(me.jobs() if SERVER else list_jobs(get_graph()), key=job_order)
    if jobs:
        busy = {} if SERVER else running_jobs()["jobs"]
        st.dataframe(pd.DataFrame([{"job": j["thread_id"][:8],
                                    "status": "running now" if j["thread_id"] in busy else j["status"],
                                    "project": j["project"],
                                    "updated": j["updated"][:16]} for j in jobs]), hide_index=True, height=180)
        label = {f"{j['thread_id'][:8]} | {j['status']} | {j['project']}": j for j in jobs}
        pick_job = st.selectbox("Job", list(label), key="pick_job")
        if st.button("Open job", width="stretch", key="open_job"):
            open_job(label[pick_job])
    else:
        st.caption("No saved jobs yet. Start one in the Migration pipeline tab.")
    st.divider()
    st.markdown("**No LLM API is used anywhere.** The transformation slot accepts the team's own fine-tuned "
                "model; without one, the rule-based transformer runs.")

# ---------------------------------------------------------------------------- experiments (FR-U4)
REPORT = (ui.data_dir() if SERVER else WS) / "results" / "report"
SHOW_EXPERIMENTS = not SERVER or REPORT.exists()
EXPERIMENTS = [  # (table, figures, title, how to produce it)
    ("analysis_scores.csv", ["fig_dead_code_f1.png", "fig_rule_recall_by_form.png"],
     "Analysis vs ground truth, baselines and the M1 analyzer (FR-E1, FR-E2)",
     "python scripts/batch_eval.py --seeds 0-19 --difficulty hard --json workspace/results/batch-hard.json"),
    ("ablation_summary.csv", ["fig_ablation_golden_master.png"],
     "Baselines (rules only, model only) and ablations (FR-E2, FR-E3)", "python scripts/ablation.py"),
    ("realism.csv", ["fig_realism_ecdf.png"], "Realism: generated vs DayTrader 7 (FR-E4)",
     "python scripts/realism.py --seeds 0-59"),
    ("diversity.csv", ["fig_diversity.png"], "Dataset diversity (FR-E5)", "python scripts/make_dataset.py"),
    ("real-daytrader7.csv", ["fig_real-daytrader7_dead_code.png"], "Real code: DayTrader 7 (FR-E6)",
     "python scripts/real_eval.py workspace/real/daytrader7 --labels ... --resolve"),
    ("gate_study_summary.csv", [], "Gate study (FR-E7)", "python scripts/gate_study.py report"),
    ("model_eval.csv", [], "Fine-tuned model on the held-out domain (FR-M3)", "python training/evaluate_model.py"),
]


def experiments_view():
    st.caption(f"Dataset-level results from `{REPORT}` (written by `python scripts/report_figures.py`).")
    if not REPORT.exists():
        st.info("No results yet: run the experiment scripts, then `python scripts/report_figures.py`.")
    for table, figs, title, how in EXPERIMENTS:
        st.subheader(title)
        if (REPORT / table).exists():
            st.dataframe(pd.read_csv(REPORT / table), width="stretch", hide_index=True)
            for f in figs:
                if (REPORT / f).exists():
                    st.image(str(REPORT / f), width=760)
        else:
            st.caption(f"Not run yet: `{how}`")


if "project" not in ss:
    tabs = st.tabs(["Start"] + ["Experiments"] * SHOW_EXPERIMENTS)
    tabs[0].info("Pick a seed and press **Generate** in the sidebar to start, "
                 + ("upload a project, " if SERVER else "") + "or open a saved job.")
    if SHOW_EXPERIMENTS:
        with tabs[1]:
            experiments_view()
    st.stop()

proj, gt = Path(ss.project), ss.gt
m = gt["meta"] if gt else {}
names = (["Generated project", "Analysis vs ground truth"] if gt else ["Project files"]) + ["Migration pipeline"]
names += ["Experiments"] * SHOW_EXPERIMENTS
tab = dict(zip(names, st.tabs(names, default="Migration pipeline" if SERVER and "job" in ss else None)))


def show_files():
    left, right = st.columns([1, 2])
    files = sorted(p.relative_to(proj).as_posix() for p in proj.rglob("*") if p.is_file()
                   and "target" not in p.parts and p.suffix in (".java", ".xml", ".sql", ".json"))
    pick = left.radio if len(files) <= 200 else left.selectbox      # an uploaded project can have thousands
    f = pick("Files", files, label_visibility="collapsed")
    right.code(Path(proj, f).read_text(encoding="utf-8", errors="replace"), language=f.rsplit(".", 1)[1], line_numbers=True)


# ---------------------------------------------------------------------------- generated project
def generated_view():
    c = st.columns(6)
    c[0].metric("Domain", m["domain"])
    c[1].metric("Lines of code", m["loc_main"])
    c[2].metric("Methods", len(gt["methods"]))
    c[3].metric("Dead-code items", len(gt["dead_code"]))
    c[4].metric("Business rules", len(gt["business_rules"]))
    c[5].metric("CVEs", sum(len(d["cves"]) for d in gt["dependencies"]))
    st.write("Entities and web styles: " + ", ".join(
        f"`{e['name']}` ({e['web_style']}" + (", JDBC in web class" if e.get("data_access") == "web_jdbc" else "") + ")"
        for e in m["entities"]) + f". Size: `{m.get('size', 'small')}`, difficulty: `{m.get('difficulty', 'easy')}`, naming style: `{m['naming_style']}`, "
                                  f"constants: `{m['constants_style']}`.")
    show_files()
    with st.expander("Business rules in the ground truth"):
        st.dataframe(pd.DataFrame(gt["business_rules"])[["id", "entity", "statement", "formal", "outcome", "file",
                                                          "start_line", "end_line"]], width="stretch")
    with st.expander("Dead code and smells in the ground truth"):
        st.dataframe(pd.DataFrame(gt["dead_code"]), width="stretch")
        st.dataframe(pd.DataFrame(gt["smells"]), width="stretch")
    with st.expander("Dependencies and CVEs in the ground truth"):
        st.dataframe(pd.DataFrame([{**{k: d[k] for k in ("groupId", "artifactId", "version")},
                                    "cves": ", ".join(c["id"] for c in d["cves"]) or "none"}
                                   for d in gt["dependencies"]]), width="stretch")

# ---------------------------------------------------------------------------- analysis
def analysis_view():
    if st.button("Run analysis and score it against the ground truth", type="primary") and (
            not SERVER or me.allow("analysis")):
        with st.spinner("Parsing with tree-sitter and analysing..."):
            ss.analysis = analyze(proj)
            ss.score = score(ss.analysis, gt)
    if "score" in ss:
        sc, an = ss.score, ss.analysis
        rows = [{"Task": "Cyclomatic complexity (exact match)", "Ours": sc["complexity"]["exact_match_rate"],
                 "Baseline": sc["complexity"].get("lizard_exact_match_rate"), "Baseline tool": "lizard"}]
        for key, label, base, bname in [
            ("dead_methods", "Dead methods (F1)", "dead_methods_naive_baseline", "no-callers check"),
            ("dead_branches", "Dead branches (F1)", None, ""),
            ("smells_overall", "Code smells (F1)", None, ""),
            ("business_rules", "Business rules (F1)", None, ""),
            ("cves", "Dependency CVEs (F1)", None, "")]:
            rows.append({"Task": label, "Ours": sc[key]["f1"],
                         "Baseline": sc[base]["f1"] if base else None, "Baseline tool": bname})
        st.subheader("Scores against the ground truth")
        st.dataframe(pd.DataFrame(rows), width="stretch", hide_index=True)
        st.caption("The no-callers baseline misses dead code that is only called by other dead code "
                   "(for example a dead helper that calls a private query builder). Our reachability "
                   "analysis follows the call graph from the real entry points in web.xml, struts-config.xml "
                   "and @Path classes.")
        a, b = st.columns(2)
        a.subheader("Risk ranking")
        a.dataframe(pd.DataFrame(an["risk"])[["class", "level", "risk", "max_cc", "fan_in", "fan_out", "smells"]],
                    width="stretch", hide_index=True)
        b.subheader("Dead code found")
        b.dataframe(pd.DataFrame(an["dead_code"]["dead_methods"])[["class", "method", "reason"]],
                    width="stretch", hide_index=True)
        st.subheader("Business rules recovered from code")
        st.dataframe(pd.DataFrame(an["business_rules"])[["class", "method", "start_line", "statement"]],
                     width="stretch", hide_index=True)
        st.subheader("Class-level call graph")
        edges = {(u.split(".")[0], v.split(".")[0]) for u, v in an["call_graph"] if u.split(".")[0] != v.split(".")[0]}
        dot = "digraph { rankdir=LR; node [shape=box, fontsize=10];\n" + "\n".join(
            f'"{u}" -> "{v}";' for u, v in sorted(edges)) + "\n}"
        st.graphviz_chart(dot)
        with st.expander("Complexity per method (ours vs lizard)"):
            st.dataframe(pd.DataFrame([{**{k: x[k] for k in ("class", "method", "start_line", "cc")},
                                        "lizard": an["lizard_cc"].get(f"{x['file']}:{x['start_line']}")}
                                       for x in an["methods"]]), width="stretch", hide_index=True)

if gt:
    with tab["Generated project"]:
        generated_view()
    with tab["Analysis vs ground truth"]:
        analysis_view()
else:
    with tab["Project files"]:
        st.caption("An uploaded project has no ground truth to score against. Its analysis is part of the plan at gate 1.")
        show_files()

# ---------------------------------------------------------------------------- migration
with tab["Migration pipeline"]:
    graph = get_graph()
    running = "job" in ss and (me.running(ss.job) if SERVER else is_running(ss.job))
    if SERVER and "job" in ss:                       # the worker changes the job, so read it on every run
        ss.result = me.result(ss.job)
        if running:
            me.progress(ss.job)
        elif (last := me.task(ss.job)) and last["status"] == "failed":
            st.error(last["message"])
            if st.button("Try again from the last saved step", key="continue_job") and me.resume(ss.job):
                st.rerun()
    elif running:
        if ss.get("approve") or ss.get("reject"):    # clicked on a page that still showed the gate
            st.warning("Your decision was not saved: this gate was already decided in another tab or on another device.")
        progress(ss.job)
    elif "result" in ss and pending_interrupt(ss.result) is None and not ss.result.get("published"):
        ss.result = job_result(graph, ss.job)        # another tab's run may have ended since this page was drawn
    at_gate = pending_interrupt(ss.result) if "result" in ss and not running else None
    # with a review waiting, a new job is out of the way: it would be another job, not the one to review
    with st.expander("Start another migration job (not part of this review)") if at_gate else st.container():
        if SERVER:
            run_mvn = st.checkbox("Build and test the migrated project in an isolated container (takes a few minutes; for "
                                  "generated projects the old and new app are compared too)", value=True, key="run_maven")
        else:
            run_mvn = st.checkbox("Compile and run the characterization tests in the sandbox (needs JDK 17+ and Maven; "
                                  "about 1 minute the first time)", value=False, key="run_maven")
            sandbox = st.selectbox("Golden-master sandbox: record the legacy app, replay on the migrated app",
                                   ["off", "auto", "docker", "local"], key="run_sandbox",
                                   help="docker: JDK 8 + Jetty and JDK 17 containers (2 GB each); local: this machine's "
                                        "JDK and Maven; auto: Docker if it is running. A few minutes per run.")
        clicked = st.button("Start migration job", type="secondary" if at_gate else "primary", key="start_job",
                            disabled=running)
        if clicked and SERVER:
            if job := me.start(proj, run_mvn):
                ss.job = job
                st.rerun()
        elif clicked:
            job, name = job_config(), proj.name.replace("legacy", "modern")
            staging = str((WS / "staging" / name).resolve())
            with st.spinner("Agents running..."):
                why = run_job({"project_dir": str(proj.resolve()), "staging_dir": staging,
                               "output_dir": str((WS / "migrated" / name).resolve()),
                               "meta": m, "run_maven": run_mvn, "run_sandbox": sandbox, "events": []}, job, staging, 0)
            if why:
                ss.notice = f"Not started: {why}"
            else:
                ss.job = job
            st.rerun()
        st.caption("Saved jobs, including those waiting at a gate, are listed in the sidebar (Migration jobs).")
    if "result" in ss and not running:
        res = ss.result
        payload = pending_interrupt(res)
        job_id = ss.job["configurable"]["thread_id"][:8]
        if payload:
            st.info(f"**{job_id}** is waiting for your review at **gate {payload['gate']}** of 2. Check the evidence "
                    "below, type your name at the end of the page, then approve or reject.")
        elif res.get("published"):
            st.success(f"**{job_id}** is finished: both gates are decided and the project is published. "
                       "Pick the next job in the sidebar.")
        elif not SERVER:
            st.warning(f"**{job_id}** stopped before it finished. Open it again in the sidebar to continue from the "
                       "last saved step.")
        with st.expander("Agent log", expanded=not payload):
            st.dataframe(pd.DataFrame(res.get("events", [])), width="stretch", hide_index=True)

        # FR-O5: the reviewer's time runs from the first time this gate is shown in this session
        gate_key = (ss.job["configurable"]["thread_id"], payload["gate"] if payload else 0, len(res.get("events", [])))
        gk = "-".join(map(str, gate_key))            # name and comment belong to one gate, never to the next one
        shown_at = ss.setdefault("gate_shown", {}).setdefault(gate_key, time.time()) if payload else None

        def resume(approved, who, comment):
            seconds = round(time.time() - shown_at, 1)
            if not who.strip():
                st.error("Not saved: type your name or initials first, so the decision is recorded as yours.")
                return
            decision = {"approved": approved, "reviewer": who.strip(), "comment": comment, "seconds": seconds}
            if SERVER:
                if me.decide(ss.job, res, payload, decision):
                    st.rerun()
                return
            with st.spinner("Decision saved. The agents are running; this can take several minutes. "
                            "Keep this tab open."):
                why = run_job(Command(resume=decision), ss.job, res["staging_dir"], len(res.get("events", [])))
            if why:
                ss.notice = f"Your decision was not saved: {why}"
            st.rerun()

        if payload and payload["gate"] == 1:
            st.subheader("Human Gate 1: review the migration plan")
            p = payload["plan"]
            st.write(f"Plan revision {p['revision']}. Target: {p['target']}.")
            for f in p.get("feedback", []):
                st.info(f"**The planner's answer to the comment at gate {f['gate']}** (\u201c{f['comment']}\u201d)\n\n"
                        + "\n".join(f"- {a}." for a in f["answers"]))
            st.dataframe(pd.DataFrame(p["steps"]), width="stretch", hide_index=True)
            st.write(f"Dead code to remove: {len(p['remove_dead_classes'])} classes, "
                     f"{len(p['remove_dead_methods'])} methods, {len(p['remove_dead_branches'])} branches.")
            if p["remove_dead_methods"]:
                st.dataframe(pd.DataFrame(p["remove_dead_methods"])[["class", "method", "reason"]],
                             width="stretch", hide_index=True)
            who = st.text_input("Reviewer name", me.user.name if SERVER else "", key=f"who-{gk}")
            comment = st.text_input("Comment (when you reject: `keep LegacyHelper.padLeft` keeps it; a class name gets its risk "
                                    "explained)", key=f"comment-{gk}")
            c1, c2 = st.columns(2)
            if c1.button("Approve plan", type="primary", key="approve"):
                resume(True, who, comment)
            if c2.button("Reject and re-plan", key="reject"):
                resume(False, who, comment)
        elif payload and payload["gate"] == 2:
            st.subheader("Human Gate 2: review the code diff, security scan and tests")
            sec, t = payload["security"], payload["tests"]
            c = st.columns(4)
            c[0].metric("Files changed", len(payload["diffs"]))
            c[1].metric("Dependency CVEs", len(sec["cves_after"]), delta=len(sec["cves_after"]) - len(sec["cves_before"]),
                        delta_color="inverse")
            c[2].metric("Business rules preserved", f"{t['rules_after']}/{t['rules_before']}")
            c[3].metric("Sandbox tests", t["maven"] if "tests_run" not in t
                        else f"{t['tests_run'] - t['tests_failed']}/{t['tests_run']} pass")
            if payload.get("engine"):
                st.caption(f"Engine: {payload['engine']}")
            st.caption(f"Scanners: {sec.get('scanner', 'offline')}" + (
                f". Not checked (version managed by the parent POM): {', '.join(sec['unchecked_after'])}"
                if sec.get("unchecked_after") else ""))
            if "golden_master" in t:
                gm = t["golden_master"]
                (st.success if gm.get("rate") == 1.0 else st.warning)(golden_summary(gm))
                if gm.get("preservation", {}).get("mismatches"):
                    with st.expander("Golden-master differences"):
                        st.dataframe(pd.DataFrame([{"case": x["id"], "endpoint": x["endpoint"],
                                                    "expected": x["expected"]["body"][:120],
                                                    "got": x["actual"]["body"][:120]}
                                                   for x in gm["preservation"]["mismatches"]]),
                                     width="stretch", hide_index=True)
            if sec["code_findings_after"]:
                st.warning("Open security findings for the reviewer:\n\n" + "\n".join(
                    f"- {f['rule']} in `{f['class']}` line {f['start_line']}" for f in sec["code_findings_after"]))
            d = st.selectbox("Diff", [x["legacy"] + "  ->  " + x["modern"] for x in payload["diffs"]])
            st.code(next(x["diff"] for x in payload["diffs"] if x["legacy"] + "  ->  " + x["modern"] == d),
                    language="diff")
            who = st.text_input("Reviewer name", me.user.name if SERVER else "", key=f"who-{gk}")
            comment = st.text_input("Comment", key=f"comment-{gk}")
            c1, c2 = st.columns(2)
            if c1.button("Approve and publish", type="primary", key="approve"):
                resume(True, who, comment)
            if c2.button("Reject (back to planner)", key="reject"):
                resume(False, who, comment)
        elif res.get("published"):
            if not SERVER:
                st.success(f"Published to {res['published']['dir']}")
            st.download_button("Download migrated Spring Boot project (.zip)",
                               Path(res["published"]["zip"]).read_bytes(),
                               file_name=Path(res["published"]["zip"]).name)
            if res.get("reviews"):
                st.caption("Gate decisions (FR-O5)")
                st.dataframe(pd.DataFrame(res["reviews"]), width="stretch", hide_index=True)
            st.markdown(res["docs"]["markdown"])

if SHOW_EXPERIMENTS:
    with tab["Experiments"]:
        experiments_view()
