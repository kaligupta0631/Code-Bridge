# CodeBridge

CodeBridge has two parts:

1. **Generator**: a zero-LLM, seeded, template-driven generator of legacy Java EE projects (Servlets, Struts 1, JAX-RS, raw JDBC, Maven, web.xml) with an exact `ground_truth.json`: per-method cyclomatic complexity, dead code, smells, business rules, vulnerable dependencies with CVEs, and characterization tests. Five domains (banking, insurance, logistics, healthcare, telecom), three sizes (`small` about 1,500 lines, `medium` about 3,800, `large` about 6,000) and three difficulty levels (`easy`, `moderate`, `hard`: reflective calls, interfaces with several implementations, rules split into predicate methods, nested ifs).
2. **Modernization pipeline**: nine agents in a LangGraph state machine that migrate a project to Spring Boot 3, with two human approval gates.

No LLM API is used anywhere. The transformation step has a slot for the team's own fine-tuned model (`training/`); until it is trained, a rule-based transformer does the work.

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
python -m pytest -q tests
```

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

`make_dataset.py` re-seeds any project whose 5-gram Jaccard similarity to an earlier one is above 0.6 and writes `manifest.json` (seeds, sizes, LOC, SHA-256 per project, pairwise similarity). `release_check.py` releases a project only if `mvn package` passes with `--release 8`, every characterization test runs and passes, and our complexity equals lizard's on every method.

## What was verified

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

- The trained model (`training/` has the export, Kaggle training and evaluation scripts; not yet run).

## Layout

```
codebridge/generator/   domains.py (domain packs, CVE table), generate.py (spec, sizes, templates, ground truth),
                        golden.py (golden-master seed and HTTP cases), similarity.py (5-gram Jaccard)
codebridge/analysis/    javaparse.py (tree-sitter ingestion), analyzers.py (call graph with interface dispatch
                        and reflection, dead code, smells, business rules, CVEs, risk), run.py
codebridge/transform/   rule_based.py (rules T1 to T13), model_transformer.py (slot for the trained model)
codebridge/pipeline/    graph.py (LangGraph: 9 agents, 2 interrupt() gates, retry loop, SQLite checkpoints)
codebridge/security/    scanners.py (OSV-Scanner, Semgrep, offline fallback), semgrep_rules.yml
codebridge/sandbox/     runner.py (Docker or local JDK), docker/ (images), replay.py, routes.py, check.py
                        (golden master: record legacy, replay migrated, preservation rate)
codebridge/evaluation/  score.py (precision, recall, F1, MAE against ground truth), pmd_baseline.py (PMD + CPD)
codebridge/tools.py     finds the optional external tools
training/               export_pairs.py, train_codet5_kaggle.py, evaluate_model.py
app.py, cli.py          Streamlit UI and command line
```
