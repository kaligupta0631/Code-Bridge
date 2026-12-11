# CodeBridge handoff

For: Kali Gupta, or anyone continuing the project. Written 10 Dec 2026, right after the demo was built;
updated 11 Dec 2026 when milestones M1 (Generator v1), M2 (Analysis + harder variants) and M3 (Sandbox)
were built.
Final submission: 10 Mar 2027.

## 0. M3 (Sandbox): what changed on 11 Dec 2026

| M3 deliverable | Where | Status |
| --- | --- | --- |
| Golden-master cases (FR-G11) | `codebridge/generator/golden.py` writes `golden_master/seed.sql` and `golden_master/cases.json` into every project | Done |
| Dockerfiles: legacy JDK 8 + Jetty 9.4, modern JDK 17 (FR-V4) | `codebridge/sandbox/docker/` (`legacy.Dockerfile`, `modern.Dockerfile`, `run.sh`), driven by `sandbox/runner.py` | Done |
| Golden-master record and replay (FR-V5) | `sandbox/replay.py`, `routes.py`, `check.py`; `cli.py sandbox`, `migrate --sandbox`, UI selector | Done |
| Behaviour-preservation rate | Test Gen + Sandbox agent, Gate 2 (CLI and UI), MIGRATION.md | Done |
| SQLite checkpointer (FR-O2) | `pipeline/graph.py` (`workspace/checkpoints.sqlite`), `cli.py jobs` / `resume`, saved jobs in the UI | Done |

**Golden master.** Each project gets a few seeded rows per entity (in the states the characterization
cases need, plus a PENDING row and one row per write) and an ordered list of HTTP cases: reads (list,
count, status filter, get, unknown id, missing id), the operation with every characterization input,
bad input and an unknown record, then writes (create, update, block, delete) each followed by reads
that show the effect. Expected responses come from the reference model plus a small model of the
tables (insertion order, Java `Double.toString`, `parseAmount`/`parseLevel`, NULL read back as
`null`/`0`/`0.0`). About 219 cases for a medium project, 84 for small, 395 for large; every endpoint
of every web class is covered (`ground_truth.json` → `golden_master`). The generator uses a separate
RNG, so generator 0.4.0 leaves every other file byte-identical to 0.3.0 (checked: 1,120 files in 20
projects, ground truth equal apart from the new key).

**Sandbox.** `docker` mode builds each project inside its container (legacy with Maven on a real JDK 8,
migrated on JDK 17), loads the app's own `schema.sql` and then `seed.sql` into a fresh H2 2.2.224 file
database, and starts the app: Jetty 9.4 runner for the legacy WAR (Jersey 1.19 + JAX-RS 1.1 API added
to `WEB-INF/lib`, as a Java EE server would provide them; H2 on the system class path) or the Spring
Boot jar. One container at a time, `--memory 2g --cpus 2`, port bound to 127.0.0.1, project and seed
mounted read-only, the host's `~/.m2/repository` mounted so dependencies download once. `local` mode
does the same on the host JDK and Maven. The legacy recording is cached by project content hash
(`workspace/sandbox/recordings`), so pipeline retries rebuild only the migrated app.

**URL mapping.** The migration changes URLs (`/x.do` → `/x`, `/api/x/...` → `/x/...`; servlet paths
stay). `routes.py` reads web.xml, struts-config.xml and `@Path` on the legacy side and class-level
`@RequestMapping` on the migrated side; the replay translates each request, and MIGRATION.md lists the
changed URLs.

Results (Docker, generator 0.4.0):

`cli.py migrate --maven --sandbox docker --auto-approve`, one project per size and level:

| Project | Size, level | Cases | Legacy = prediction | Migrated = legacy | Maven tests | Rules kept | Time |
| --- | --- | --- | --- | --- | --- | --- | --- |
| banking seed 42 | small, easy | 84 | 84/84 | 84/84 | 36/36 | 18/18 | 3.1 min |
| telecom seed 5 | medium, moderate | 254 | 254/254 | 254/254 | 83/83 | 41/41 | 3.4 min |
| banking seed 2 | medium, hard | 219 | 219/219 | 219/219 | 67/67 | 33/33 | 1.4 min (legacy recording cached) |
| logistics seed 9 | large, hard | 395 | 395/395 | 395/395 | 110/110 | 55/55 | 4.1 min |

Other checks: `cli.py sandbox` alone on banking seed 2 hard in Docker, 219/219 in 3.0 min (legacy build and
recording about 2 min, migrated about 1 min). Local mode on JDK 24: 84/84 (70 s) and 219/219 (1.9 min);
Jersey 1.x needs the JAXB API jars there, which local mode adds (JDK 8 in Docker has JAXB built in). UI:
the sandbox selector, the rate at Gate 2, and reopening a job the CLI had saved. `pytest`: 80 passed
(12 new: golden master, routes, record/replay with a stand-in HTTP app, caching, Docker command, restart
of a paused job). `batch_eval.py --seeds 0-4 --difficulty hard`: unchanged, all 1.000.

The legacy app gave exactly the predicted response to every case, so the generator's golden masters are
exact; the migrated app reproduced every recorded response. As with the analysis scores, a perfect rate
on generated projects is expected (the transformer was written for these templates); the sandbox earns
its keep on real code in M5 and in M6 (rules only vs model).

## 0a. M2 (Analysis + harder variants): what changed on 11 Dec 2026

| M2 deliverable | Where | Status |
| --- | --- | --- |
| Difficulty levels (FR-G16) | `DIFFICULTIES` in `generate.py`, `--difficulty easy\|moderate\|hard` on the CLI, scripts and UI | Done |
| Analyses for the harder code | `analyzers.py`: interface dispatch (rapid type analysis), reflective calls, nested ifs as one rule, predicate methods inlined into rules | Done |
| PMD baseline (FR-E2) | `evaluation/pmd_baseline.py` + `pmd_ruleset.xml` (stock rules, default thresholds) and CPD; `batch_eval.py --pmd` | Done |
| OSV-Scanner + Semgrep (FR-S1, FR-S2) | `security/scanners.py`, `security/semgrep_rules.yml`; used by the Security Scan agent, offline fallback kept (FR-S4) | Done |
| Scores on 50 projects per difficulty | `batch_eval.py --seeds 0-49 --difficulty ...` (tables below) | Done |

What the levels add. `easy` (the default) is byte-identical to generator 0.2.0; only `ground_truth.json` gains
`difficulty`, `features` and a `form` per rule. `moderate` and `hard` add, at every project at least once:

- **nested ifs**: the combo rule written as `if (amount > L) { if (level < K) { return ...; } }`;
- **rules split across methods**: the condition moved into a private predicate (`isBlocked(rec, amount)`); the ground truth records the predicate's span;
- **interfaces with several implementations**: web classes log through `AuditSink audit = new ConsoleAuditSink()` (or `FileAuditSink`); `MailAuditSink` is never created, and an unused sink is dead too;
- **reflection**: `LegacyHelper.invoke(service, "auditTrail", rec)` reaches `auditTrail` by name only; in `hard` the name is built at run time (`"audit" + hook`). Services that are never invoked this way carry a dead `auditTrail`.

`hard` uses higher rates (for example 80% of combo rules nested, 60% of rules split). The features come from a separate RNG, so the base
project (entities, rules, dependencies, tests) is the same at every level. Also new: transformer rule **T13**
(an interface-typed field holding a non-bean implementation stays a plain field instead of being injected),
`GENERATOR_VERSION = 0.3.0`, an `ablation()` switch for the new analyses, and 32 new tests.

Scores, 50 medium projects per level (seeds 0-49), mean per project:

| Level | Our analysis: dead code / smells / rules F1 | M1 analyzer (`--ablate all`): dead code / smells / rules F1 | No-callers dead-code baseline | PMD + CPD smells: P / R / F1 |
| --- | --- | --- | --- | --- |
| easy | 1.000 / 1.000 / 1.000 | 1.000 / 1.000 / 1.000 | 0.789 | 0.655 / 0.350 / 0.455 |
| moderate | 1.000 / 1.000 / 1.000 | 0.935 / 0.985 / 0.838 | 0.826 | 0.726 / 0.394 / 0.505 |
| hard | 1.000 / 1.000 / 1.000 | 0.896 / 0.973 / 0.683 | 0.815 | 0.795 / 0.419 / 0.537 |

Complexity matches exactly (and equals lizard) at every level. The M1 analyzer finds 0 of the 809 split rules
on hard (rule recall 0.599) and counts each nested if twice (rule precision 0.801); it reports live overrides
and reflectively called methods as dead (dead-code precision 0.812).

Ablation on hard (one analysis switched off at a time):

| Switched off | Dead-code F1 | Smells F1 | Rules F1 |
| --- | --- | --- | --- |
| nothing | 1.000 | 1.000 | 1.000 |
| `dispatch` | 0.968 | 1.000 | 1.000 |
| `reflection` | 0.923 | 1.000 | 1.000 |
| `nested_ifs` | 1.000 | 0.973 | 0.931 |
| `predicates` | 1.000 | 1.000 | 0.747 |

PMD per smell type on hard (F1): static_mutable 1.000, swallowed_exception 0.911, copy_paste (CPD, same-file
duplicates) 0.681, magic_number 0.364, long_method 0.194, god_class 0.000, sql_concat not covered by any stock
rule. CPD across files finds 0.895 of the clones but with 518 false alarms (precision 0.446), mostly JDBC
boilerplate shared by DAOs; limited to same-file duplicates it is exact (precision 1.000) but its 100-token
minimum misses short clones (recall 0.541).

Scanners on the 50 hard projects: OSV-Scanner reports every CVE of the offline table (recall 1.000) plus about
65 more real advisories per project (73 in all on average); Semgrep's CWE-89 rule matches the `sql_concat`
ground truth exactly (P = R = 1.000). Scanner results do not depend on the level, because dependencies and SQL
come from the shared base project.

## 0b. M1 (Generator v1): what changed on 11 Dec 2026

| M1 deliverable | Where | Status |
| --- | --- | --- |
| 5 domains | `domains.py`: healthcare and telecom added; every domain now has 12 entities; 24 filler columns | Done |
| Size knob, 3,000+ lines | `SIZES` in `generate.py`: `small` 1,300 to 2,000, `medium` (default) 3,300 to 4,500, `large` 5,500 to 6,700 lines | Done |
| Copy-paste smell | Injected in DAOs (audit block) and in JDBC-in-servlet classes (row mapping); detected by `copy_paste_spans()` | Done |
| JDBC-in-servlet style | `data_access = web_jdbc` for about a third of servlet/Struts entities; migrated by new rule T12 | Done |
| Similarity check | `similarity.py` + `scripts/make_dataset.py` (5-gram Jaccard > 0.6 is re-seeded) | Done |
| `scripts/release_check.py` on 50 projects | `mvn package --release 8` + tests + CC = lizard | Done: 50/50 released |

Also new: CRUD operations per entity (insert, update, updateStatus, deleteById, countAll, findByStatus) wired
through all three web styles, `@PUT`/`@DELETE` JAX-RS endpoints, every project mixes all three web styles,
`long_method`/`god_class` recorded by threshold, `GENERATOR_VERSION = 0.2.0`, and 33 new tests.
Two Windows bugs were fixed along the way: paths in the analysis used backslashes (the transformer crashed),
and the pipeline could not find `mvn.cmd`.

## 1. Where things stand

The demo works end to end on a laptop with no GPU and no LLM API:

- The **generator** makes a seeded legacy Java EE project (banking, insurance or logistics) plus an exact `ground_truth.json`.
- The **analysers** (tree-sitter) find complexity, dead code, smells, business rules and CVEs, and score themselves against the ground truth.
- The **pipeline** (LangGraph) runs all 9 agents, pauses at both human gates, and publishes a Spring Boot 3 project as a zip.
- The **Streamlit UI** and a **CLI** drive all of it.

Verified on 10 Dec 2026:

| Check | Result |
| --- | --- |
| Generated legacy projects (seeds 1, 2, 3, 7, 42): `mvn test` on Java 8 target | All pass, 34 to 55 tests each |
| Our CC vs lizard | Equal on every method |
| Analysis vs ground truth, 20 projects | F1 = 1.0 for dead code, branches, smells, rules, CVEs |
| No-callers dead-code baseline, same 20 projects | F1 = 0.78 |
| Migrated projects on Spring Boot 3.3.5 | Compile; all carried-over tests and a context test pass |
| `pytest tests` | 3 passed |

Verified on 11 Dec 2026 (M1, generator 0.2.0, Windows 11, JDK 24 with `--release 8`, Maven 3.9.9):

| Check | Result |
| --- | --- |
| `batch_eval.py --seeds 0-19` for small, medium and large | CC, dead code, branches, smells (incl. copy-paste), rules, CVEs all F1 = 1.0; no-callers baseline 0.79 |
| `make_dataset.py --count 50 --size medium` | 50 projects, LOC 3,253 to 4,491 (mean 3,787), all 5 domains, 9 slots re-seeded, pairwise 5-gram Jaccard mean 0.26, max 0.594 |
| `release_check.py` on those 50 | 50/50 released: `mvn package` passes, 4,018/4,018 characterization tests pass, CC = lizard = ground truth on all 21,424 methods (about 25 s per build) |
| `cli.py migrate --maven` (large seed 1, medium seed 2, small seed 4, dataset healthcare-1 and telecom-5) | Migrated projects compile on Spring Boot 3.3.5; 96, 67, 45, 89 and 83 tests pass; all rules preserved; T12 and PUT/DELETE paths exercised |
| `pytest tests` | 36 passed |

Verified on 11 Dec 2026 (M2, generator 0.3.0; tools: PMD 7.30.0, OSV-Scanner 2.7.1, Semgrep 1.189.0):

| Check | Result |
| --- | --- |
| `batch_eval.py --seeds 0-49 --pmd` for easy, moderate and hard (medium size) | Tables in section 0; our analysis F1 = 1.0 at every level |
| `batch_eval.py --seeds 0-19 --difficulty hard` for small and large | All F1 = 1.0 (LOC means 1,782 and 6,319; hard adds about 3% lines, large tops out at 6,925) |
| `easy` output vs the M1 dataset (12 projects, 629 files) | Byte-identical |
| `make_dataset.py --count 50 --difficulty hard` | LOC 3,404 to 4,677 (mean 3,952), 9 slots re-seeded, pairwise Jaccard mean 0.263, max 0.600 |
| `release_check.py` on those 50 | 50/50 released: 4,018/4,018 tests pass, CC = lizard = ground truth on all 22,928 methods, 0 span errors (about 28 s per build) |
| `release_check.py --seeds 0-9 --difficulty moderate` | 10/10 released |
| `cli.py migrate --maven` on hard: healthcare-1, banking-2, small healthcare-4 | Compile on Spring Boot 3.3.5; 89, 67 and 45 tests pass; rules preserved 45/45, 33/33, 22/22; T13 exercised |
| Pipeline with the real scanners (banking-2 hard) | Security Scan used OSV-Scanner (76 advisories -> 0) and Semgrep (9 findings before and after); MIGRATION.md names the scanners and the 4 unchecked parent-managed dependencies |
| UI | Difficulty selector generates a hard project; the analysis tab scores it |
| `pytest tests` | 68 passed |

Our perfect scores on hard come from analyses written for exactly these patterns, so they show that the analyses work, not how well they generalise. The comparisons that mean something are the M1-analyzer and PMD columns, and later the real repositories (M5).

## 2. How to run

```bash
cd codebridge
python -m venv .venv
# Windows: .venv\Scripts\activate      macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
streamlit run app.py                                   # UI at http://localhost:8501
python cli.py generate --seed 42 --domain banking [--size small|medium|large] [--difficulty easy|moderate|hard]
python cli.py analyze workspace/generated/banking-legacy-42
python cli.py migrate workspace/generated/banking-legacy-42 --maven --sandbox docker   # gates ask in the terminal
python cli.py jobs                                     # saved jobs; `python cli.py resume <id>` continues one
python cli.py sandbox <legacy project> <migrated project> --mode docker   # golden master only
python scripts/batch_eval.py --seeds 0-49 --size medium --difficulty hard --pmd   # dataset-level scores + PMD/CPD
python scripts/batch_eval.py --seeds 0-49 --difficulty hard --scanners    # OSV-Scanner + Semgrep vs ground truth
python scripts/batch_eval.py --seeds 0-49 --difficulty hard --ablate all  # M1 analyzer; or --ablate dispatch,...
python scripts/make_dataset.py --count 50 --size medium [--difficulty hard]  # dataset + manifest.json (similarity filter)
python scripts/release_check.py workspace/dataset        # FR-G14 release gate (Maven)
python -m pytest -q tests
```

`--maven` and the UI checkbox need JDK 17+ and Maven 3.9 on PATH. PMD, OSV-Scanner and Semgrep are optional (see README, "Optional tools"); without them the pipeline uses the offline CVE table and built-in checks. They are looked up in `~/tools` (`%USERPROFILE%\tools` on Windows) unless `CODEBRIDGE_TOOLS` points elsewhere. Everything else needs only Python.

Evaluation runtime: analysis alone takes about 1.5 s per project; `--pmd` adds about 5 s and `--scanners` about 10 s (each starts PMD, OSV-Scanner or Semgrep once per project). Scanner results do not depend on the level, so run `--scanners` once.

Demo script for the viva (about 5 minutes):

1. Generate seed 42, banking. Show a servlet, the pom.xml with old libraries, and the ground truth.
2. Run the analysis. Point out the no-callers baseline missing dead code that only dead code calls.
3. Start migration. At Gate 1, reject with `keep LegacyHelper.padLeft` and show plan v2. Approve.
4. At Gate 2, show a servlet → controller diff, CVEs dropping to 0, the remaining SQL-injection finding, and rules preserved. Approve and download the zip.

## 3. Code map

| Path | What it does |
| --- | --- |
| `codebridge/generator/domains.py` | Domain packs (entities, fields, operations), CVE table, filler fields |
| `codebridge/generator/generate.py` | Spec from seed and size, templates with `//@@B … //@@E` markers, threshold smells, ground truth, Python reference model for tests |
| `codebridge/generator/similarity.py` | 5-gram Jaccard over Java tokens (FR-G13, FR-E5) |
| `scripts/make_dataset.py` | N projects + `manifest.json` (seeds, sizes, LOC, SHA-256, similarity), re-seeds near-copies |
| `scripts/release_check.py` | FR-G14 gate: `mvn package --release 8`, all characterization tests, CC = lizard, span sanity |
| `codebridge/analysis/javaparse.py` | tree-sitter ingestion: classes, methods, calls, CC, pom/web.xml/struts-config |
| `codebridge/analysis/analyzers.py` | Call graph (with interface dispatch and reflection), entry points, dead code, smells, business rules (nested ifs, predicate methods), CVEs, code security, risk; `ablation()` |
| `codebridge/analysis/run.py` | Runs every analysis; adds lizard and no-callers baselines |
| `codebridge/evaluation/score.py` | P, R, F1 and MAE against ground truth; rule recall by form |
| `codebridge/evaluation/pmd_baseline.py` | PMD (stock rules, `pmd_ruleset.xml`) + CPD smell baseline, FR-E2 |
| `codebridge/security/scanners.py` | OSV-Scanner and Semgrep (`semgrep_rules.yml`) with the offline fallback, FR-S1/S2/S4 |
| `codebridge/tools.py` | Finds PMD, OSV-Scanner and Semgrep (env var, PATH, `~/tools`) |
| `codebridge/transform/rule_based.py` | Rules T1 to T13, legacy → Spring Boot (T12: DataSource into controllers that run JDBC; T13: interface-typed fields kept) |
| `codebridge/transform/model_transformer.py` | Loads the fine-tuned model from `models/` if present |
| `codebridge/generator/golden.py` | Golden-master seed and ordered HTTP cases with predicted responses (FR-G11) |
| `codebridge/sandbox/runner.py`, `docker/` | Builds and runs legacy (JDK 8 + Jetty 9.4) or migrated (JDK 17) app on seeded H2, in Docker or on the local JDK |
| `codebridge/sandbox/replay.py`, `routes.py`, `check.py` | Record legacy, map URLs, replay migrated, preservation rate |
| `codebridge/pipeline/graph.py` | LangGraph: JobState, 9 agents, 2 gates, retry loop, publish, SQLite checkpoints, job list |
| `app.py`, `cli.py` | UI and command line |
| `training/` | Pair export, Kaggle training, evaluation |
| `docs/` | SRS.md, this file (CLAUDE.md is at the repo root) |

## 4. Known gaps and shortcuts

1. ~~Generated projects are 1,100 to 1,700 lines~~ Done in M1 (size knob).
2. ~~Only 3 domains~~ Done in M1 (5 domains).
2a. FR-G14 asks for JDK 8. The release check compiles with `--release 8` (Java 8 API) on JDK 17+, and tests run on the newer JVM. Since M3 the Docker sandbox builds and runs legacy projects on a real JDK 8 (all sandbox runs so far built and served correctly); `release_check.py` itself still uses the host JDK, which is faster for 50 projects.
2b. Same-domain projects are fairly similar (5-gram Jaccard about 0.5 on average; the 0.6 filter re-seeded 9 of 50 slots). The difficulty levels did not change this (hard dataset: mean 0.263, max 0.600, 9 re-seeded), because they add the same constructs to every project. More structural variety (different layering, other frameworks) is still open.
2c. The SRS split for the model (FR-M1) does not place telecom. `training/export_pairs.py` puts it in train for now; decide before M4.
2d. Copy-paste detection is per class (5+ identical statements). Cross-class JDBC boilerplate is not labelled. Measured in M2: CPD across files has precision 0.446 (518 false alarms on 50 hard projects, mostly DAO boilerplate); same-file CPD is exact but misses short clones (recall 0.541). Explain both in the report.
2e. The PMD baseline uses stock rules with PMD's default thresholds. Its definitions differ from FR-A7 (GodClass uses WMC/ATFD/TCC metrics and never fires here; NcssCount counts statements, not lines), and no stock PMD rule covers string-built SQL. Report it as "an off-the-shelf tool on our ground truth", not as a tuned competitor.
2f. Rapid type analysis only sees `new X()`. Real code that creates objects through a DI container, `Class.forName` or factories will show live overrides as dead. The same goes for reflection with a target whose type is unknown (for example `Object`). Expect this in M5 and add entry-point configuration there.
2g. `training/export_pairs.py` has `--difficulty`; decide in M4 whether the pairs mix levels (moderate/hard add predicate methods, nested ifs and T13 fields).
3. ~~No golden-master HTTP tests~~ Done in M3. Left: cases are replayed in order on one seeded database, so a wrong write in the migrated app can also change later reads (the mismatch list then shows the first case that differs, which is the one to look at). Only status and body are compared, not headers. Error responses (5xx) compare by status only. Real projects (M5) have no generated cases: cases will need to come from the endpoint analysis plus recorded responses.
4. ~~OSV-Scanner and Semgrep are not wired in~~ Done in M2. Left: OSV-Scanner cannot resolve versions inherited from `spring-boot-starter-parent`, so the migrated project's 4 starters are listed as "not checked" rather than scanned (a resolved SBOM from Maven in the M3 sandbox would fix this). Semgrep runs 4 local rules (CWE-89, 209, 470, 396) offline; `CODEBRIDGE_SEMGREP_CONFIG=p/java` uses the registry pack but needs the network.
5. ~~The checkpointer is in memory~~ SQLite since M3. Left: the UI lists saved jobs per project only; the full job list (FR-O8) and gate timing (FR-O5) are M5. `langgraph-checkpoint-sqlite` is pinned to 3.1.3 because 3.2.0 pulls in `meteorjson`, a package first published on 9 Dec 2026; revisit once it has a track record.
6. The sandbox needs about 2 GB per container plus Docker Desktop's VM; on an 8 GB laptop, close other apps. Disk: Docker Desktop's disk image is about 4 GB and each release check leaves a Maven `target/` per project (about 9 MB each); drive C: filled up during M3, and removing the 125 `target/` folders in `workspace/` freed space. Delete old `workspace/` folders when space runs low; everything there can be regenerated. Jetty 9.4 and Jersey 1.x are end-of-life (fine for a legacy sandbox, never for the migrated code). The images fetch Jetty runner, H2 and Jersey from Maven Central when first built.
6. The model has not been trained. The pipeline uses the rule-based transformer.
7. The transformer only knows the generator's code shapes. Real projects will need more rules (or the model).
8. String-built SQL is reported, not fixed.
9. After migration, `DbUtil.getConnection` becomes unused. Re-run dead-code analysis on the output.
10. Gate timing is not recorded.

## 5. Milestones

| # | Dates | Deliverable | Done when |
| --- | --- | --- | --- |
| M0 | 10–12 Dec | Demo | Done |
| M1 | 13–26 Dec (built 11 Dec) | Generator v1 | 5 domains; size knob reaches 3,000+ lines; copy-paste smell; JDBC-in-servlet style; similarity check; `scripts/release_check.py` (mvn package + tests + lizard) passes on 50 projects |
| M2 | 27 Dec–9 Jan (built 11 Dec) | Analysis + harder variants | Difficulty levels (reflection, interfaces, rules split across methods, nested ifs); PMD baseline; OSV-Scanner + Semgrep wired in; scores on 50 projects per difficulty |
| M3 | 10–23 Jan (built 11 Dec) | Sandbox | Dockerfiles for legacy (JDK 8 + Jetty) and modern (JDK 17); golden-master record and replay; behaviour-preservation rate; SQLite checkpointer |
| M4 | 24 Jan–6 Feb | Own model | Export 13k to 22k verified pairs; train CodeT5+ 220M on Kaggle; held-out-domain results; model wired in with parse + compile check; fallback rate reported |
| M5 | 7–20 Feb | Full pipeline on real code | DayTrader 7 and 2 SCARF apps through the pipeline; transformer rules for their patterns; gate timing; job list in UI |
| M6 | 21–27 Feb | Experiments | Baselines (OpenRewrite, rules only, model only), ablations, realism (KS), diversity (Jaccard), gate study with 10+ reviewed migrations |
| M7 | 28 Feb–10 Mar | Report and viva | Report chapters, charts from CSVs, slides, rehearsed demo |

Buffer: if M4 slips, skip the Qwen stretch model. If M5 slips, use one real app instead of three.

## 6. Decisions already made (do not reopen without a reason)

| Decision | Why |
| --- | --- |
| tree-sitter, not JavaParser/javalang | pip-installable, handles Java 1.4 to 21, works on broken code |
| CodeT5+ 220M as the main model | Encoder-decoder for code-to-code; trains on one free T4; runs on CPU in about 1 GB |
| Pairs from the verified rule-based transformer | Exact, unlimited and checked by compile + tests; noise added so the model generalises |
| Split by domain | Measures generalisation, not memorisation |
| Real reviewers at both gates | Required by the problem statement; auto-approve is debug only |
| Gate 2 reject → Planner | The reviewer's comment changes the plan, which then needs Gate 1 again |
| H2 in-memory DB in tests and the sandbox | Same data on both sides; no install |
| Size presets (`small`/`medium`/`large`), default `medium` | Default output meets FR-G12; `small` keeps tests and quick demos fast |
| `long_method` / `god_class` labelled by threshold, not by marker | They are size-defined (FR-A7); bigger templates cross the thresholds naturally, and the generator's own method spans give the exact label |
| Copy-paste = 5+ identical consecutive statements within one class | Exact and checkable; across classes, DAO boilerplate would make every DAO a "clone" |
| Similarity filter on the dataset builder, not inside `generate()` | `generate(seed)` stays a pure function of seed; the re-seed decision depends on the rest of the dataset and is recorded in the manifest |
| Difficulty levels named `easy` / `moderate` / `hard`, default `easy` | `medium` would clash with the size of the same name in project names; `easy` keeps every M1 output and score unchanged |
| Difficulty features drawn from their own RNG | The same seed gives the same base project at every level, so levels can be compared project by project |
| Rapid type analysis for interface calls, not class hierarchy analysis | CHA would mark never-instantiated implementations (`MailAuditSink`) live and hide real dead code |
| Reflective names: a literal names one method, a computed name keeps the methods matching its literal prefix | Exact for literals, conservative (no false dead reports) for computed names |
| New analyses behind `ablation()` | Lets the report show what each analysis contributes; with all off the analyzer is the M1 one |
| PMD with stock rules and default thresholds; CPD at 100 tokens (maven-pmd-plugin default) | A baseline tuned to our generator would not be a baseline |
| OSV-Scanner with `--no-resolve` on direct dependencies | Matches the CVE table's scope and the SRS command; transitive resolution did not work for parent-managed versions |
| Semgrep with local rules, offline, metrics off | Works without network or a semgrep.dev account; the registry pack stays one variable away |
| Tests never run PMD, the scanners or Java | `tests/conftest.py` forces the offline fallback; adapters are tested on recorded tool output |
| Golden-master responses predicted by the generator, then checked on the real legacy app | Two independent oracles: a mismatch on the legacy side is a generator bug, on the migrated side a migration bug; without Docker the migrated app can still be checked against the predictions |
| Replay in order on one seeded database (not a fresh database per case) | One app start per side instead of hundreds; writes are placed last, each on its own row |
| Migrated URLs keep the transformer's clean paths, mapped for the replay | Changing the transformer to keep `.do` and `/api` would hide a real client-visible change; MIGRATION.md lists it instead |
| Sandbox builds inside the container, sequentially, 2 GB each | Real JDK 8 build for the legacy side (FR-G14 gap 2a) and fits an 8 GB laptop |
| Docker containers bind to 127.0.0.1, mounts read-only | The legacy apps are deliberately insecure (SQL concatenation) |

## 7. Accounts and access

- Code lives in the project owner's repository: github.com/kaligupta0631/Code-Bridge (public). `workspace/`, `.venv/` and the report PDF are not committed. Never push to or link Apurva's personal GitHub.
- Kaggle account for training (phone verification is needed to enable GPUs).
- No API keys are needed. Do not add any LLM API key to the project.

## 8. First week checklist

- [x] Create the GitHub repo in the provided account; commit this code as-is (github.com/kaligupta0631/Code-Bridge; M3 on branch `m3-sandbox`).
- [x] Run `pytest`, the UI, and one `--maven` migration on your laptop.
- [ ] Read `generate.py` top to bottom; it explains the marker trick.
- [x] M1: size knob, healthcare and telecom packs, copy-paste smell, JDBC-in-servlet, similarity check, release check.
- [x] M2: difficulty levels, analyses for them, PMD + CPD baseline, OSV-Scanner + Semgrep, scores on 50 projects per level.
- [x] M3: golden-master cases, Docker sandbox (JDK 8 + Jetty, JDK 17), record and replay, preservation rate, SQLite checkpoints.
- [ ] Decide where telecom goes in the model split (gap 2c) and whether pair export mixes levels (gap 2g).
