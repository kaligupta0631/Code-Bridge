# CodeBridge

CodeBridge has two parts:

1. **Generator**: a zero-LLM, seeded, template-driven generator of legacy Java EE projects (Servlets, Struts 1, JAX-RS, raw JDBC, Maven, web.xml) with an exact `ground_truth.json`: per-method cyclomatic complexity, dead code, smells, business rules, vulnerable dependencies with CVEs, and characterization tests. Five domains (banking, insurance, logistics, healthcare, telecom), three sizes (`small` about 1,500 lines, `medium` about 3,800, `large` about 6,000) and three difficulty levels (`easy`, `moderate`, `hard`: reflective calls, interfaces with several implementations, rules split into predicate methods, nested ifs).
2. **Modernization pipeline**: nine agents in a LangGraph state machine that migrate a project to Spring Boot 3, with two human approval gates.

No LLM API is used anywhere. The transformation step uses the team's own fine-tuned model (CodeT5+ 220M, `training/`) when it is present, checked by a parse and a compile step, and the rule-based transformer otherwise. Real Java EE applications (EJB, CDI, JMS, JSF, JAX-RS, multi-module Maven) go through their own rules (T14 to T24); classes that still do not compile are moved to `manual/` with the reason.

## Run it (Windows, macOS or Linux, 8 GB RAM, no GPU)

Needs Python 3.10 to 3.13.

```bash
cd codebridge
python -m venv .venv
# Windows: .venv\Scripts\activate      macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
streamlit run app.py
```

The browser opens at http://localhost:8501. Then:

1. **Sidebar → Generate**: pick a seed (same seed = same project), a domain, a size and a difficulty.
2. **Analysis vs ground truth → Run analysis**: shows how well the analysers match the ground truth, next to baselines (lizard for complexity, a "no callers" check for dead code).
3. **Migration pipeline → Start migration job**: the agents run until **Human Gate 1**. Approve the plan, or reject with a comment such as `keep LegacyHelper.padLeft` to see the planner revise it. At **Human Gate 2**, review diffs, the CVE change and the test results, then approve to publish and download the Spring Boot project as a zip.

Optional: tick "Compile and run the characterization tests" if JDK 17+ and Maven are installed. The first run downloads Spring Boot from Maven Central (about 1 minute).

### For several users, on a server

[docs/deploy.md](docs/deploy.md) puts CodeBridge on a Linux server with HTTPS, accounts, project upload, limits per user, and an isolated container for every build and test. For a free online demo without a server, use [GitHub Codespaces](docs/codespaces.md).

### Command line

```bash
python cli.py generate --seed 42 --domain banking [--size small|medium|large] [--difficulty easy|moderate|hard]
python cli.py analyze workspace/generated/banking-legacy-42
python cli.py migrate workspace/generated/banking-legacy-42 [--maven] [--sandbox auto|docker|local]
python cli.py jobs                                  # saved migration jobs (they survive a restart)
python cli.py resume <job id>                       # continue a job waiting at a gate
python cli.py sandbox workspace/generated/banking-legacy-42 workspace/staging/banking-modern-42   # golden master only
python scripts/batch_eval.py --seeds 0-49 [--size medium] [--difficulty hard]   # dataset-level scores for the report
python scripts/batch_eval.py --seeds 0-49 --difficulty hard --pmd --scanners    # + PMD/CPD, OSV-Scanner, Semgrep
python scripts/batch_eval.py --seeds 0-49 --difficulty hard --ablate all        # the M1 analyzer, for comparison
python scripts/make_dataset.py --count 50 --size medium [--difficulty hard]     # dataset + manifest.json (FR-G13, FR-G15)
python scripts/release_check.py workspace/dataset --jobs 4         # FR-G14 release gate (needs Maven)
python cli.py migrate workspace/real/daytrader7 --maven --sandbox docker        # a real Java EE application
python scripts/real_eval.py workspace/real/daytrader7 --labels codebridge/evaluation/labels/daytrader7_dead_code.csv --resolve
python scripts/realism.py --seeds 0-59              # KS distances, generated vs DayTrader
python scripts/callgraph_recall.py workspace/staging/daytrader7-modern --source workspace/real/daytrader7   # call-graph recall (needs a JDK)
python scripts/ablation.py --seeds 0,11,12,40,41 --sandbox local   # baselines and ablations (several hours)
python scripts/gate_study.py prepare|status|report  # gate study (sheet for reviewers: docs/gate_study.md)
python scripts/report_figures.py                    # every result as CSV and charts -> workspace/results/report
python -m pytest -q tests
```

The app's **Experiments** tab shows the same results (dataset scores, baselines, ablations, real code, realism) once the scripts above have run.

### Optional tools: PMD, OSV-Scanner, Semgrep

None is needed to run CodeBridge. When one is installed, the Security Scan agent uses OSV-Scanner for dependencies and Semgrep for code (otherwise the offline CVE table and built-in checks), and `batch_eval.py --pmd` adds the PMD/CPD smell baseline. Each is found through an environment variable (`PMD_HOME`, `OSV_SCANNER`, `SEMGREP`), then the PATH, then the folder in `CODEBRIDGE_TOOLS` (default `~/tools`) laid out like this:

```
~/tools/pmd/pmd-bin-7.30.0/bin/pmd(.bat)     PMD 7.x, from github.com/pmd/pmd/releases (needs Java)
~/tools/osv-scanner/osv-scanner(.exe)        OSV-Scanner 2.x, from github.com/google/osv-scanner/releases
~/tools/semgrep-venv/                        python -m venv ~/tools/semgrep-venv; pip install semgrep
```

OSV-Scanner sends the dependency coordinates (group, artifact, version) to api.osv.dev. Semgrep runs offline with the local rules in `codebridge/security/semgrep_rules.yml` and metrics off; set `CODEBRIDGE_SEMGREP_CONFIG=p/java` to use the registry pack instead. `CODEBRIDGE_SCANNERS=off` forces the offline fallback.

### Optional: Docker sandbox (golden master)

`--sandbox docker` (or the sandbox selector in the UI) runs the legacy project on JDK 8 with Jetty 9.4 and the migrated project on JDK 17 with Spring Boot, each in its own container capped at 2 GB, one after the other, on an H2 database loaded with the same seed. The legacy app answers the golden-master cases in `golden_master/cases.json`; the migrated app gets the same requests (legacy URLs mapped to the new ones) and the behaviour-preservation rate is the share of identical responses. It needs Docker Desktop running; the two images (`codebridge/sandbox/docker/`) are built on first use from `maven:3.9-eclipse-temurin-8` and `maven:3.9-eclipse-temurin-17` and fetch Jetty runner, H2 and Jersey from Maven Central. Your `~/.m2/repository` is mounted so dependencies are downloaded once. `--sandbox local` does the same on this machine's JDK and Maven, and `auto` picks Docker when it is running. A run takes about 3 minutes per project; the legacy recording is cached.

Migration jobs are checkpointed to `workspace/checkpoints.sqlite` after every step, so a job waiting at a gate survives a restart of the UI or CLI.

### Optional: our own model (CodeT5+ 220M)

The pipeline tries the team's fine-tuned model first when `models/codebridge-codet5p-220m` exists and the packages in `training/requirements.txt` are installed; otherwise it uses the rules. The model never sees a whole class: it migrates the class header and each method that uses a legacy API (servlet, Struts, JAX-RS, JDBC connection), and the pieces are put back together. A class drafted by the model is kept only if it parses and, when Maven with JDK 17+ is available, compiles; otherwise the rules' version is used, and MIGRATION.md reports the fallback rate. It runs on the CPU. With the 8-bit copy made by `training/compact_model.py` the Python process peaks at about 0.83 GB; without it the 32-bit weights are used and it peaks at about 1.65 GB. Either way the memory is freed before Maven runs. About 13 s per class. The model is not in the repository (446 MB): train it with the commands below (Kaggle needs a verified phone number for GPUs and internet) or copy `models/` from a team member.

```bash
pip install torch==2.9.1 --index-url https://download.pytorch.org/whl/cpu
pip install transformers==4.57.6 kaggle==2.2.5 six && pip install --no-deps codebleu==0.8.0
python training/export_pairs.py --seeds 0-149 --verify   # pairs from verified migrations -> training/data
python training/kaggle_run.py all                        # upload, train, wait, download; keep the terminal open (~1.5 h)
python training/kaggle_run.py upload                     # needs your Kaggle API token in ~/.kaggle (private dataset)
python training/kaggle_run.py train                      # private GPU kernel on Kaggle (one T4)
python training/kaggle_run.py status
python training/kaggle_run.py log                        # the kernel's log, if it failed
python training/kaggle_run.py download                   # -> models/codebridge-codet5p-220m
python training/compact_model.py                         # 8-bit copy of the model: half the memory, faster
python training/evaluate_model.py --units 300 --projects 3 --resume   # held-out domain (logistics) results
```

`make_dataset.py` re-seeds any project whose 5-gram Jaccard similarity to an earlier one is above 0.6 and writes `manifest.json` (seeds, sizes, LOC, SHA-256 per project, pairwise similarity). `release_check.py` releases a project only if `mvn package` passes with `--release 8`, every characterization test runs and passes, and our complexity equals lizard's on every method.

## What was verified

Dec 30, 2026 (last open requirements):

- Shared static state (FR-T5): rule T26 moves `public static Map CACHE = new HashMap()` of a service into an injected, thread-safe `<Class>State` component. `ablation.py --seeds 0,11,12,40,41 --configs rules_only`: 347/347 tests, 1,029/1,029 golden-master responses, 174/174 business rules, as before.
- Call graph on real code (FR-A11): `callgraph_recall.py` compares it with the calls in the compiled DayTrader classes: all 1,290 calls between project methods are found (recall 1.00, precision 0.37 because unresolved receivers link to every method of that name). Calls in static blocks, in field initializers and to inherited methods were missing or could be missed, and are now followed. The DayTrader findings and all generated-project scores are unchanged.
- Reviewer comments (FR-T2): the gate study showed that the planner ignored questions such as "why is DbUtil high risk". Every rejection now gets an answer at the next Gate 1: what was kept, the numbers behind a class's risk, or what the planner understands.
- Model memory (PR5): with the 8-bit copy the Python process peaks at 0.83 GB instead of 1.65 GB. 299 of 300 held-out units come out exactly like the rules' output (300 of 300 with 32-bit weights); the odd one does not parse, so the pipeline would use the rules for that class.
- Whole pipeline with the 8-bit model on logistics seed 40 (medium, moderate): 27 of 27 classes drafted by the model, 80/80 tests, 264/264 golden-master responses, 40/40 rules. The model took 359 s with four threads, above the 5 minutes of PR3.
- Timed again on 1 Jan 2027 with one thread, the new default for the 8-bit model: 253 s, or 298 s with loading it, and all 41 files identical to the rules' output. PR3 is met for a typical medium project, narrowly. Estimated from the length of the units (18 medium and 6 large projects), the biggest medium ones need about 300 s plus loading, and large ones about 400 s.

Dec 30, 2026 (gate study, FR-E7):

- 10 migrations reviewed at both gates by 9 people (8 independent, 1 from the project team) and published: 90% approved first time, 80% by the independent reviewers; median 23 seconds per review. Most reviews were too short for a careful check.
- The 10 projects pass 436/436 Maven tests and 977/977 golden-master responses, and keep 212/212 business rules. One needed a second recording of the legacy app: two requests had timed out on a busy laptop. Such a recording is now refused instead of stored.

Dec 28, 2026 (gate-study review screen):

- An opened job is no longer replaced by a project left in the picker; study jobs are listed first; the screen names the job and gate under review; a decision needs a reviewer name. `gate_study.py status` lists decisions made outside the study jobs, which are not counted.
- Reviewer path rehearsed from gate 1 to publish on a separate job (logistics seed 408, small, hard): 56/56 tests, 121/121 golden-master responses, 28/28 business rules. `pytest tests`: 112 passed.

Dec 25, 2026 (FR-T4: string-built SQL):

- Rule T25 turns string-built queries (`"... = '" + x + "'"` on a `Statement`) into a `PreparedStatement` with bound parameters, on the rules' classes and the model's drafts alike (the model's units do not change).
- `ablation.py --seeds 0,11,12,40,41 --configs full,rules_only`: 347/347 tests, 1,029/1,029 golden-master responses, 174/174 business rules. Code findings at Gate 2 went from 61 to 26 (CWE-89: 35 to 0). `pytest tests`: 109 passed.

Dec 21, 2026 (milestones M5 and M6: real code and experiments):

- DayTrader 7 (113 classes, 15,374 lines, EJB + web modules) through the whole pipeline in 302 s: 93 of 108 classes compile on Spring Boot 3.3.5, 35 of 45 tests pass on JDK 17 in Docker, 11 of 11 business rules kept. Dead code: 26 findings, all confirmed by hand labels (814 findings with the Java EE analysis switched off).
- Realism against DayTrader (KS distance): 0.066 complexity per method, 0.165 fan-out, 0.195 lines per class, 0.268 methods per class.
- Semgrep now scans projects under the git-ignored `workspace/` (`--no-git-ignore`); before this fix it scanned no files there.
- Rules only, model only and ablations (no Risk agent, no retries, no Security agent) on 5 held-out logistics projects: every configuration passed 347/347 tests and 1,029/1,029 golden-master cases and kept 174/174 rules. Without the Risk agent 114 dead methods and 9 dead classes were migrated (+5.6% lines); without the Security agent 61 code findings went unreported; no run needed a retry.
- `batch_eval.py --seeds 0-19` on easy and hard: every analysis still scores F1 = 1.0 with the Java EE analysis added. `pytest tests`: 107 passed.

Dec 21, 2026 (milestone M4 finished: model trained and evaluated):

- Trained on Kaggle (one T4, 78 minutes) on 11,433 pairs from banking, insurance and telecom.
- Held-out logistics, which the model never saw: 300 of 300 units come out exactly like the rules' output (93.7% with plain greedy decoding; the decoder now enforces one `?` per INSERT column, the model's only systematic error). In 3 whole projects the model drafted 63 of 66 classes, all compiled, and `mvn test` passed; 13.2 s per class on the laptop CPU.
- Full pipeline on logistics seed 40 (medium): model drafted 27/27 classes, 80/80 tests, golden master 264/264.
- `pytest tests`: 93 passed.

Dec 11, 2026 (milestone M4 code; training on Kaggle not yet run):

- Pair export: 150 projects (5 domains, every size and level), every migration passed `mvn test`; 20,066 member-level pairs (11,433 train, 4,467 validation on healthcare, 4,166 test on logistics).
- With a stand-in model that answers like the rules, the model path rebuilds every class exactly as the rules do; with an echo model, real Maven compilation sends the uncompilable classes back to the rules.
- The CPU decoder gives the same tokens as greedy decoding; estimated 10 to 18 s per DAO or web class and about 4.3 minutes per medium project once trained.
- Without a model the transformer's output is byte-identical to M3 (262 files). `pytest tests`: 91 passed.

Dec 11, 2026 (generator 0.4.0, milestone M3: golden master, Docker sandbox, SQLite checkpoints):

- Full pipeline with `--maven --sandbox docker` on four projects (small easy, moderate, hard, large hard): every Maven test passes, every business rule is kept, and the migrated app returns the same response as the legacy app on every golden-master case (84, 254, 219 and 395 cases). The legacy app, built and run on JDK 8 with Jetty 9.4, matched the generator's predicted responses on all of them.
- A run takes 1.5 to 4 minutes per project; local mode (no Docker) gives the same results.
- Generator 0.4.0 changes no existing file (1,120 files in 20 projects compared with 0.3.0); it only adds `golden_master/`. `pytest tests`: 80 passed.

Dec 11, 2026 (generator 0.3.0, milestone M2: difficulty levels, PMD baseline, OSV-Scanner and Semgrep):

- `batch_eval.py --seeds 0-49` at each difficulty: our analysis scores F1 = 1.0 on complexity, dead code, smells, business rules and CVEs at every level. With the M2 analyses switched off (`--ablate all`, the M1 analyzer), hard projects drop to dead-code F1 0.896, smell F1 0.973 and business-rule F1 0.683 (0 of 809 rules split into predicate methods found).
- PMD (stock rules) plus CPD as the smell baseline: F1 0.455 (easy), 0.505 (moderate), 0.537 (hard).
- OSV-Scanner finds every CVE of the offline table (plus about 65 more advisories per project); Semgrep's CWE-89 rule matches the string-built SQL in the ground truth exactly.
- `release_check.py` on a 50-project hard dataset: 50/50 released, 4,018/4,018 tests pass, CC = lizard on all 22,928 methods. Three hard projects migrate with `--maven` and pass every test, with all rules preserved.
- `easy` output is byte-identical to generator 0.2.0. `pytest tests`: 68 passed.

Perfect scores on hard come from analyses written for these patterns; the M1-analyzer and PMD numbers are the comparisons that matter until real repositories are added.

Dec 11, 2026 (generator 0.2.0, milestone M1):

- `make_dataset.py --count 50 --size medium`: 50 projects, 3,253 to 4,491 lines (mean 3,787), all 5 domains, pairwise 5-gram Jaccard mean 0.26, max 0.594 (9 slots re-seeded).
- `release_check.py` on those 50: all released. `mvn package` passes with `--release 8`, 4,018/4,018 characterization tests pass, and our complexity equals lizard's and the ground truth's on all 21,424 methods.
- `batch_eval.py --seeds 0-19` for small, medium and large: complexity, dead code, dead branches, smells (including copy-paste), business rules and CVEs all at F1 = 1.0; the no-callers dead-code baseline stays at 0.79.
- Migrated projects (5 projects, all sizes, 3 domains) compile on Spring Boot 3.3.5 and pass every carried-over test plus the context test.
- `pytest tests`: 36 passed.

Dec 10, 2026 (demo):

- 5 generated projects (seeds 1, 2, 3, 7, 42): `mvn test` passes on the legacy code (Java 8 target), 34 to 55 characterization tests each.
- Our complexity counter equals lizard on every method of every project checked.
- On 20 generated projects: dead-code, smell, business-rule and CVE detection all score F1 = 1.0 against the ground truth; the "no callers" baseline reaches 0.78 dead-code F1, because it misses dead code that is only called by other dead code.
- The migrated projects compile on Spring Boot 3.3.5 and pass all carried-over characterization tests plus a Spring context test.

Perfect scores on generated data are expected at this stage, because the analysers and templates were built together. The 3-month plan adds harder generator variants and real open-source legacy code so the numbers become meaningful.

## Not in the demo yet

- The SCARF applications and an OpenRewrite baseline (not downloaded, owner's decision).

## Layout

```
codebridge/generator/   domains.py (domain packs, CVE table), generate.py (spec, sizes, templates, ground truth),
                        golden.py (golden-master seed and HTTP cases), similarity.py (5-gram Jaccard)
codebridge/analysis/    javaparse.py (tree-sitter ingestion), analyzers.py (call graph with interface dispatch
                        and reflection, dead code, smells, business rules, CVEs, risk), run.py
codebridge/transform/   rule_based.py (rules T1 to T13, T25), shared_state.py (T26), members.py (class -> header + methods for the model),
                        model_transformer.py (our CodeT5+ model: unit drafts, parse and compile checks),
                        compact_model.py (the model as 8-bit integers on disk),
                        real_code.py (real Java EE projects: rules T14 to T24, manual/, compile quarantine)
codebridge/pipeline/    graph.py (LangGraph: 9 agents, 2 interrupt() gates, retry loop, SQLite checkpoints),
                        feedback.py (what the planner does with reviewer comments)
codebridge/security/    scanners.py (OSV-Scanner, Semgrep, offline fallback), semgrep_rules.yml
codebridge/sandbox/     runner.py (Docker or local JDK), docker/ (images), replay.py, routes.py, check.py
                        (golden master: record legacy, replay migrated, preservation rate)
codebridge/evaluation/  score.py (precision, recall, F1, MAE against ground truth), pmd_baseline.py (PMD + CPD),
                        callgraph.py (call-graph recall against javap),
                        labels/ (hand labels for real projects)
codebridge/tools.py     finds the optional external tools
training/               export_pairs.py, train_codet5_kaggle.py, kaggle_run.py, evaluate_model.py
scripts/                batch_eval.py, make_dataset.py, release_check.py, real_eval.py, realism.py, ablation.py,
                        gate_study.py, report_figures.py
docs/                   gate_study.md (one-page sheet for gate-study reviewers)
app.py, cli.py          Streamlit UI and command line
```
