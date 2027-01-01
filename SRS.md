# Software Requirements Specification: CodeBridge

| Item | Value |
| --- | --- |
| Project | CodeBridge: a synthetic legacy Java dataset generator and a multi-agent modernization pipeline |
| Type | Final-year major project (single student) |
| Owner | Kali Gupta |
| Version | 1.0 (10 Dec 2026, written after the working demo) |
| Target completion | 10 Mar 2027 |

Structure follows IEEE Std 830-1998 / ISO/IEC/IEEE 29148.

---

## 1. Introduction

### 1.1 Purpose

This document specifies the requirements for CodeBridge. It is written for the project guide and evaluation panel, for the developer (Kali Gupta), and for anyone continuing the work. It is the baseline used to judge whether the final system is complete.

### 1.2 Scope

CodeBridge has two products that work together:

1. **CodeBridge Generator.** A deterministic, template-driven Python tool that produces realistic legacy Java EE projects (Servlets, Struts 1, JAX-RS, raw JDBC, Maven, web.xml) of 3,000 to 8,000 lines each. Every project comes with an exact ground-truth file listing its cyclomatic complexity, dead code, smells, business rules, vulnerable dependencies and characterization tests. No large language model (LLM) is used to generate code or labels.
2. **CodeBridge Pipeline.** A LangGraph state machine with nine agents. It analyses a legacy project, plans a migration, rewrites the code to Spring Boot 3, scans it for security issues, checks that behaviour is unchanged, and writes migration documentation. Two human approval gates come before any change is final.

The system also includes a small code model that the student fine-tunes herself (CodeT5+ 220M) and runs on a CPU. The system will not call any external LLM API.

Out of scope: production deployment, migration to microservices or splitting a monolith into services, UI frameworks such as JSP and JSF, EJB 2.x entity beans, and languages other than Java.

### 1.3 Definitions, acronyms and abbreviations

| Term | Meaning |
| --- | --- |
| AST | Abstract syntax tree |
| CC | McCabe cyclomatic complexity: 1 + number of decision points |
| CVE | Common Vulnerabilities and Exposures identifier |
| Dead code | Code with no execution path from any entry point |
| Entry point | A method the container calls: servlet `doGet`/`doPost`, Struts `execute`, JAX-RS `@GET`/`@POST`, Spring `@*Mapping`, `main` |
| Ground truth (GT) | The generator's `ground_truth.json`: exact labels produced by the code that injected each feature |
| Characterization test | A test that records what legacy code currently does, so the migrated code can be checked against it |
| Golden master | Recorded HTTP request and response pairs from the running legacy app |
| Gate | A human approval checkpoint that pauses the pipeline |
| Spec | The seeded random description from which the generator renders one project |
| LoRA | Low-rank adaptation, a cheap fine-tuning method |
| P / R / F1 | Precision, recall and their harmonic mean |

### 1.4 References

1. IEEE Std 830-1998, Recommended Practice for Software Requirements Specifications.
2. CodeBridge refined technical plan (Claude Doc, 10 Dec 2026).
3. CodeT5+ 220M model card, https://huggingface.co/Salesforce/codet5p-220m
4. SCARF benchmark for Java framework migration, https://github.com/scarfbench/benchmark
5. DayTrader 7 sample application, https://github.com/samisalkosuo/sample.daytrader7
6. LangGraph documentation (interrupts and checkpointers).
7. tree-sitter-java grammar, OSV-Scanner, Semgrep, lizard, PMD documentation.

### 1.5 Overview

Section 2 describes the product in context. Section 3 lists the specific requirements: functional (FR), external interface, performance, quality attributes and constraints. Section 4 gives the verification plan. Appendices hold the ground-truth schema, the job-state schema and a traceability matrix.

---

## 2. Overall description

### 2.1 Product perspective

CodeBridge is a standalone Python application. It runs on a student laptop (no GPU, 8 GB RAM). Model training is the only step that runs elsewhere, on free Kaggle or Colab GPUs.

```
 seed ─► Generator ─► legacy project + ground_truth.json ─┐
                                                          ▼
          ┌──────────── LangGraph orchestrator (JobState, SQLite checkpoints) ───────────┐
          │ Ingestion → Comprehension → Dependency Graph → Risk & Dead-Code → Planner    │
          │   → GATE 1 (plan) → Transformation → Security Scan → Test Gen + Sandbox      │
          │   → Documentation → GATE 2 (diff + scan) → Publish                           │
          └──────────────────────────────────────────────────────────────────────────────┘
                                                          ▼
                     Spring Boot 3 project + MIGRATION.md + evaluation scores
```

External tools used: tree-sitter (parsing), lizard and PMD (cross-checks and baselines), OSV-Scanner (dependency CVEs), Semgrep OSS (code security), Docker with JDK 8, JDK 17 and Maven (sandbox), and Hugging Face Transformers (model training and inference).

### 2.2 Product functions

- PF1: Generate seeded, reproducible legacy Java EE projects with exact ground truth.
- PF2: Validate each generated project (compiles, its tests pass, labels are consistent).
- PF3: Parse any Maven Java project into a structured model (classes, methods, calls, configuration).
- PF4: Recover business rules, build call graphs, find dead code and smells, rank risk.
- PF5: Plan a migration and get human approval (Gate 1).
- PF6: Rewrite legacy code to Spring Boot 3 with a trained model and a rule-based fallback.
- PF7: Scan dependencies and code for vulnerabilities, before and after migration.
- PF8: Prove behaviour is preserved with characterization and golden-master tests in a sandbox.
- PF9: Document the migration and get human approval of diffs and scans (Gate 2).
- PF10: Score every analysis against the ground truth and compare with baselines and ablations.
- PF11: Export training pairs, fine-tune the model, and evaluate it.

### 2.3 User classes and characteristics

| User | Needs | Skill |
| --- | --- | --- |
| Researcher / developer (Kali) | Generate datasets, run experiments, read scores | Python, Java |
| Reviewer (gate approver) | Read plans, diffs and scan results; approve or reject with comments | Java, Spring |
| Evaluator (college panel) | See the system work end to end and the evaluation results | General CS |

### 2.4 Operating environment

- OS: Windows 10/11, macOS 13+, or Ubuntu 22.04+.
- Python 3.10 to 3.13.
- Optional for sandbox: Docker Desktop, or local JDK 17+ and Maven 3.9.
- Hardware: 4 CPU cores, 8 GB RAM, 10 GB free disk. No GPU.
- Training: Kaggle notebook (P100 or 2× T4, about 30 GPU-hours a week, 12-hour sessions) or Google Colab T4.

### 2.5 Design and implementation constraints

- C1: No calls to any hosted LLM API (OpenAI, Anthropic, Google or others), in code, tests or experiments.
- C2: The learned component must be a model the student trains or fine-tunes herself.
- C3: Inference must run on CPU within 8 GB RAM (model at most about 1 GB in memory).
- C4: The generator must be deterministic: the same seed and version give byte-identical output.
- C5: All tools must be free and open source.
- C6: The code lives in a separate GitHub account given by the project owner. It must never be pushed to or linked from Apurva's personal GitHub.
- C7: Human gates are always on for reported results. Auto-approve exists only for debugging and is labelled as such.

### 2.6 User documentation

README.md (install and run), handoff.md (state and next steps), CLAUDE.md (coding guidance), MIGRATION.md (one per migrated project), the final project report, and the presentation.

### 2.7 Assumptions and dependencies

- A1: Kaggle or Colab free GPU quotas stay roughly as they are on 10 Dec 2026.
- A2: Maven Central and the OSV database are reachable when building or scanning. An offline CVE table is the fallback.
- A3: Real open-source legacy apps (DayTrader 7 and the SCARF whole applications) build with their documented commands.
- A4: At least one reviewer other than the developer is available for the gate study (two to three classmates or the guide).

---

## 3. Specific requirements

Priority: **M** = must (needed to pass), **S** = should, **C** = could (stretch).
Status: **Done** = in the 10 Dec demo, **Partial**, **Todo**.

### 3.1 Functional requirements

#### 3.1.1 Generator (FR-G)

| ID | Requirement | Priority | Status |
| --- | --- | --- | --- |
| FR-G1 | Generate a project from an integer seed and optional domain. The same seed and generator version give identical files. | M | Done |
| FR-G2 | Support at least 5 domain packs: banking, insurance, logistics, healthcare, telecom. | M | Done (M1) |
| FR-G3 | Mix at least 3 web styles per project: HttpServlet, Struts 1 Action, JAX-RS resource, each with its config file (web.xml, struts-config.xml). | M | Done (every project now has all three) |
| FR-G4 | Support at least 3 data-access styles: DAO with PreparedStatement, DAO with string-built SQL, JDBC inside the servlet. | S | Done (M1) |
| FR-G5 | Vary naming style (camelCase, Hungarian, abbreviated) per project. | S | Done |
| FR-G6 | Inject smells: god class, long method, magic number, SQL concatenation, swallowed exception, static mutable state, copy-paste block. Record type and line span for each. | M | Done (M1: copy-paste added) |
| FR-G7 | Inject dead code: unreferenced private method, unreferenced public method, chain of dead methods, orphan class, branch behind a constant false flag. Record kind, symbol and span for each. | M | Done |
| FR-G8 | Inject business rules of at least 5 shapes (minimum value, blocked status, limit from record, combined threshold, tiered computation), with seeded thresholds. Record the statement, formal condition, outcome and span for each. | M | Done |
| FR-G9 | Add 3 to 6 dependencies with known CVEs and at least 1 safe dependency to pom.xml. Record the CVE ids and severity for each. | M | Done |
| FR-G10 | Generate characterization tests (JUnit 4) that hit every rule and both sides of every boundary, with expected values from a Python reference model. | M | Done |
| FR-G11 | Generate golden-master HTTP cases (request, seeded database state, expected response) for every endpoint. | M | Done (M3: `golden_master/seed.sql` + ordered `cases.json`, every endpoint covered; predictions checked against the running legacy app) |
| FR-G12 | Produce 3,000 to 8,000 non-blank lines of main code per project, controlled by a size parameter. | M | Done (M1: medium 3,300 to 4,500, large 5,500 to 6,500) |
| FR-G13 | Reject a project whose 5-gram Jaccard similarity to any earlier project exceeds 0.6, and re-seed it. | S | Done (M1: `scripts/make_dataset.py`) |
| FR-G14 | Release a project only if `mvn package` passes on JDK 8, all characterization tests pass, and our CC equals lizard's on every method. | M | Done (M1: `scripts/release_check.py`, compiled with `--release 8` on JDK 17+; M3: the Docker sandbox builds and runs every legacy project on a real JDK 8) |
| FR-G15 | Provide batch generation of N projects with a dataset manifest (seeds, versions, sizes, checksums). | M | Done (M1: `scripts/make_dataset.py`, manifest.json) |
| FR-G16 | Provide harder variants (difficulty levels): reflection-based calls, interfaces with several implementations, rules spread across methods, nested ifs. | S | Done (`--difficulty easy\|moderate\|hard`) |

#### 3.1.2 Ingestion and analysis (FR-A)

| ID | Requirement | Priority | Status |
| --- | --- | --- | --- |
| FR-A1 | Parse all `src/main/java` files with tree-sitter into classes, fields, methods, parameters, local types, call sites and object creations. | M | Done |
| FR-A2 | Read pom.xml (dependencies, parent, Java version), web.xml, struts-config.xml and JAX-RS annotations. | M | Done |
| FR-A3 | Compute McCabe CC per method: 1 + if, for, enhanced for, while, do, catch, ternary, case labels, `&&`, `||`. | M | Done |
| FR-A4 | Build a method-level call graph that resolves receivers through locals, parameters, fields and static class names. Unresolved receivers link to every same-named project method. Calls through an interface or superclass reach the overrides of classes that are instantiated (rapid type analysis); `Class.getMethod(name)` calls, direct or through a wrapper method, reach the methods the name can denote (a literal, or every method matching a literal prefix). | M | Done |
| FR-A5 | Find dead methods and classes by reachability from entry points. Treat bean accessors of used model classes as reachable. | M | Done |
| FR-A6 | Find dead branches guarded by literal `false` or a `static final boolean` equal to false. | M | Done |
| FR-A7 | Detect the smells listed in FR-G6 with the documented thresholds (long method > 40 lines, god class ≥ 9 methods or > 200 lines, excluding data classes). | M | Done |
| FR-A8 | Recover business rules from guarded branches (comparisons with literals, constants or getters; outcome is a returned string, a throw, or a numeric assignment). Resolve named constants to values. Nested ifs without else form one rule; a condition held in a same-class boolean predicate method is inlined. | M | Done |
| FR-A9 | Produce a plain-English summary of each class's role. | S | Done |
| FR-A10 | Rank classes by a risk score from CC, fan-in, fan-out and smell count, with LOW, MEDIUM and HIGH bands. | M | Done |
| FR-A11 | Optional symbol resolution with JavaParser SymbolSolver for real repositories, if call-graph recall on real code is below 0.8. | C | Done, solver not needed (30 Dec: `scripts/callgraph_recall.py` compares the call graph with the calls javac wrote into the class files. On DayTrader 7 it has all 1,290 calls between project methods that both versions contain, recall 1.00; precision is 0.37, because an unresolved receiver is linked to every method of that name on purpose. The measurement led to two fixes: calls in static blocks and field initializers, and calls to inherited methods, are now followed) |

#### 3.1.3 Orchestrator and gates (FR-O)

| ID | Requirement | Priority | Status |
| --- | --- | --- | --- |
| FR-O1 | Implement the pipeline as a LangGraph StateGraph with one shared JobState (Appendix B). | M | Done |
| FR-O2 | Checkpoint state after every node to SQLite, so a paused job survives a restart. | M | Done (M3: `workspace/checkpoints.sqlite`; `cli.py jobs` / `resume`) |
| FR-O3 | Gate 1 pauses with `interrupt()` and shows the plan. Approve continues. Reject returns to the Planner with the reviewer's comment. | M | Done |
| FR-O4 | Gate 2 pauses and shows diffs, security results and test results. Approve publishes. Reject returns to the Planner, then Gate 1 again. | M | Done |
| FR-O5 | Record reviewer name, decision, comment and time spent at each gate. | M | Done (M5: each decision kept in `reviews` with the reviewer's seconds; shown in the app, MIGRATION.md and `scripts/gate_study.py report`) |
| FR-O6 | Retry Transformation up to 3 times when sandbox tests fail, then continue to Gate 2 with the failures shown. | M | Done |
| FR-O7 | Write nothing to the output folder until Gate 2 approves. | M | Done |
| FR-O8 | Support a list of jobs and resuming any paused job from the UI. | S | Done (M5: every saved job in the sidebar's job list, opened and resumed at its gate or mid-run; `cli.py jobs` / `resume`) |

#### 3.1.4 Planning and transformation (FR-T)

| ID | Requirement | Priority | Status |
| --- | --- | --- | --- |
| FR-T1 | The Planner orders classes leaves first (model, util, dao, service, web), lowest risk first within a layer, and lists dead code to remove. | M | Done |
| FR-T2 | The Planner honours reviewer comments of the form `keep <Class>` or `keep <Class.method>`. | M | Done (extended 30 Dec after the gate study: `pipeline/feedback.py` also accepts a method name alone and small typos, keeps earlier `keep` comments in force, keeps the dead code a kept item needs to compile, explains the risk of a class the reviewer names, and answers every rejection at the next Gate 1) |
| FR-T3 | Rule-based transformer rules T1 to T13 (see README and `rule_based.py`): dead-code removal, servlet/Struts/JAX-RS to `@RestController`, request parameters to `@RequestParam`, PrintWriter to return value, constructor injection, DataSource injection, `@Service`/`@Repository`, Spring Boot 3 pom, JUnit 5, DataSource injection into controllers that run JDBC themselves (T12), interface-typed fields holding a non-bean implementation kept as plain fields (T13). | M | Done |
| FR-T4 | Rewrite string-built SQL into PreparedStatement or JdbcTemplate with bound parameters. | S | Done (25 Dec: rule T25 in `rule_based.py`, on the rules' classes and the model's drafts alike. On the 5 held-out ablation projects the 35 CWE-89 findings in the migrated code went to 0, with all 347 tests and 1,029 golden-master cases still passing. Values concatenated without quotes are left alone and still reported) |
| FR-T5 | Replace static mutable state with an injected, thread-safe bean. | C | Done (30 Dec: rule T26 in `shared_state.py` moves static collections of a Spring bean into an injected `<Class>State` component with synchronized collections. On the 5 held-out ablation projects all 347 tests, 1,029 golden-master responses and 174 business rules still pass. Static fields other classes use, or that are not collections, are left and named in the log; real projects (rules T14 to T24) are not changed) |
| FR-T6 | Try the fine-tuned model first for each class. Accept the draft only if it parses with no syntax errors and compiles; otherwise use the rules. Log the fallback. | M | Done (M4: web, service and DAO classes, migrated unit by unit (FR-M1); parse check per class, then `mvn compile` puts the rules back for drafts that do not compile; a retry after failed tests uses the rules only) |
| FR-T7 | Produce a unified diff for every changed file. | M | Done |
| FR-T8 | Handle real projects whose layout is not generated (no ground truth, unknown packages), at least for servlets, JDBC DAOs and services. | S | Done (M5: multi-module Java EE 7 projects; rules T14-T24 for servlets, EJBs, CDI, MDBs, JNDI, timers, WebSocket, JAX-RS; JSF and interceptors to `manual/`; classes that do not compile are moved to `manual/`. DayTrader 7: 93 of 108 classes compile) |

#### 3.1.5 Security (FR-S)

| ID | Requirement | Priority | Status |
| --- | --- | --- | --- |
| FR-S1 | Scan pom.xml dependencies before and after migration with OSV-Scanner, reporting CVE ids and severity. | M | Done (direct dependencies; versions managed by a parent POM are listed as not checked) |
| FR-S2 | Scan code before and after migration with Semgrep OSS Java rules, at least SQL injection (CWE-89). | M | Done (local rules: CWE-89, 209, 470, 396; `p/java` optional) |
| FR-S3 | Show the CVE and finding change (before → after) at Gate 2. | M | Done |
| FR-S4 | Keep an offline fallback CVE table so the demo works without internet. | M | Done |

#### 3.1.6 Testing and sandbox (FR-V)

| ID | Requirement | Priority | Status |
| --- | --- | --- | --- |
| FR-V1 | Carry characterization tests into the migrated project (JUnit 4 → 5) and add a Spring context test. | M | Done |
| FR-V2 | Check statically that every recovered business rule survives with the same resolved condition and outcome. | M | Done |
| FR-V3 | Run `mvn test` on the migrated project and parse surefire reports. | M | Done (local Maven) |
| FR-V4 | Run legacy and migrated apps in Docker (JDK 8 + Jetty, JDK 17 + Spring Boot), each with an H2 database seeded the same way and capped at 2 GB RAM. | M | Done (M3: `codebridge/sandbox`, one container at a time; local-JDK fallback) |
| FR-V5 | Record golden-master responses on the legacy app and replay them on the migrated app. Report the behaviour-preservation rate. | M | Done (M3: rate at Gate 2 and in MIGRATION.md; legacy URLs mapped to the new ones) |

#### 3.1.7 Documentation agent (FR-D)

| ID | Requirement | Priority | Status |
| --- | --- | --- | --- |
| FR-D1 | Write MIGRATION.md: plan revision, approvers, counts, rules, transformation log, open security items, endpoint changes. | M | Done |
| FR-D2 | Include test and CVE results and the model fallback rate. | M | Done (M4: classes drafted, fallback rate with reasons, compile check; also at Gate 2) |

#### 3.1.8 Evaluation (FR-E)

| ID | Requirement | Priority | Status |
| --- | --- | --- | --- |
| FR-E1 | Score analysis against ground truth: CC exact match and MAE; dead methods, dead branches, smells, rules and CVEs as P, R and F1. | M | Done |
| FR-E2 | Baselines: lizard (CC), no-callers check (dead code), PMD (smells), OpenRewrite Spring Boot 3 recipes (migration), rules only, model only. | M | Partial (5 of 6: lizard, no-callers, PMD + CPD; M6 added rules only and model only, `scripts/ablation.py`, 5 held-out projects: same code, all tests and golden-master cases pass. OpenRewrite was not downloaded, owner's decision) |
| FR-E3 | Ablations: remove the Risk agent, test-feedback retries, Security agent, or model; measure the effect. | M | Done (M6: `scripts/ablation.py`, 5 held-out logistics projects x 6 configurations: every configuration passed 347/347 tests and 1,029/1,029 golden-master cases. Without the Risk agent 114 dead methods and 9 dead classes are migrated (+5.6% lines); without the Security agent 61 code findings go unreported; no run needed a retry; without the model the code is identical) |
| FR-E4 | Realism: Kolmogorov-Smirnov distance between generated and real projects on LOC per class, methods per class, CC per method, fan-out. | M | Done (M6: `scripts/realism.py`, 60 generated projects vs DayTrader 7: KS D 0.195 LOC/class, 0.268 methods/class, 0.066 CC/method, 0.165 fan-out) |
| FR-E5 | Diversity: mean and max pairwise 5-gram Jaccard over the dataset. | M | Done (manifest.json; table and histogram from `scripts/report_figures.py`) |
| FR-E6 | Real code: run the pipeline on DayTrader 7 and at least 2 SCARF whole applications. Report compile rate, test pass rate, CVE change, and hand-labelled precision of 30 dead-code findings. | M | Partial (M5: DayTrader 7 done, `scripts/real_eval.py`; the SCARF applications were not downloaded (owner's decision), and DayTrader has only 28 findings to label, all labelled) |
| FR-E7 | Gate study: at least 10 migrations reviewed by real reviewers. Report first-time approval rate and minutes per review. | M | Done (30 Dec 2026: 10 migrations, 9 reviewers, 23 decisions; 90% approved first time, 80% by the 8 independent reviewers; mean 0.81, median 0.38 minutes per review. Limits: 4 jobs decided by the project team alone, most reviews under 30 seconds) |
| FR-E8 | Export all results as CSV and charts for the report. | S | Done (M6: `scripts/report_figures.py` -> `workspace/results/report`) |

#### 3.1.9 Model (FR-M)

| ID | Requirement | Priority | Status |
| --- | --- | --- | --- |
| FR-M1 | Export member-level legacy → Spring pairs (the class header, and each method that uses a legacy API) from verified migrations, with behaviour-preserving noise. Split by domain (train: banking, insurance, telecom; validation: healthcare; test: logistics); all three difficulty levels mixed. | M | Done (M4: `training/export_pairs.py`; class-level pairs did not fit: every DAO class and most web classes are over CodeT5+'s 1,024 tokens) |
| FR-M2 | Fine-tune CodeT5+ 220M on Kaggle. Save the checkpoint and training log. | M | Done (M4: 11,433 training pairs, 3 epochs on one T4 in 78 minutes; best checkpoint by healthcare eval loss saved with `train_log.json` and `run.json` in `models/codebridge-codet5p-220m`) |
| FR-M3 | Evaluate on the held-out domain: parse rate, compile rate, exact match, CodeBLEU, CPU seconds per class. | M | Done (M4, logistics: 300 units 100% exact and parsing, CodeBLEU 1.0 (plain greedy 93.7%; the decoder enforces one `?` per INSERT column); 3 projects: 63 of 66 classes drafted, all compile, `mvn test` passes, 13.2 s per class; see handoff section 0) |
| FR-M4 | Stretch: LoRA on Qwen2.5-Coder-0.5B, quantised to 4-bit GGUF, run with llama.cpp; compare with CodeT5+. | C | Done (1 Jan 2027: `training/train_qwen_kaggle.py`, same 11,433 pairs, 59 minutes on one T4; 398 MB Q4_K_M file run by `training/gguf_model.py`. Logistics, 300 units: 97.3% exact with plain greedy decoding (CodeT5+: 93.7%, with its placeholder rule 99.7 to 100%); 63 of 66 classes used, all `mvn test` runs pass; about 0.5 GB instead of 0.83 GB, but 2.7 times slower. For comparison only: the application keeps CodeT5+; see handoff section 0) |

#### 3.1.10 User interfaces (FR-U)

| ID | Requirement | Priority | Status |
| --- | --- | --- | --- |
| FR-U1 | Streamlit app with three views: generated project (files and ground truth), analysis vs ground truth, migration pipeline with both gates. | M | Done |
| FR-U2 | CLI with `generate`, `analyze`, `migrate`, plus a batch evaluation script. | M | Done |
| FR-U3 | Download of the migrated project as a zip. | M | Done |
| FR-U4 | Experiment dashboard showing dataset-level scores, baselines and ablations. | S | Done (M6: Experiments tab in the app) |

### 3.2 External interface requirements

- **User interface:** browser at `http://localhost:8501` (Streamlit). Gates show tables, diffs and a comment box with Approve and Reject buttons.
- **Software interfaces:** tree-sitter-java (Python binding), LangGraph 1.x, networkx, lizard, Maven 3.9 CLI, Docker CLI, OSV-Scanner CLI (`osv-scanner --lockfile pom.xml`), Semgrep CLI (`semgrep --config p/java --json`), Hugging Face Transformers.
- **Files:** input is a Maven project folder. Outputs are `ground_truth.json`, `analysis.json`, `score.json`, the migrated project, `MIGRATION.md`, `job_state.json` and a zip.
- **Communication:** none at runtime except Maven Central and the OSV database when online. No telemetry.

### 3.3 Performance requirements

| ID | Requirement |
| --- | --- |
| PR1 | Generate one 5,000-line project in under 5 seconds on the reference laptop. |
| PR2 | Run all analyses on one 8,000-line project in under 30 seconds. |
| PR3 | Rule-based transformation of one project in under 10 seconds; with the model, under 5 minutes on CPU. |
| PR4 | Peak memory under 4 GB for the whole pipeline excluding Docker; each Docker container capped at 2 GB. |
| PR5 | Model inference under 1 GB RAM and under 20 seconds per class on 4 CPU cores. |

Measured on the reference laptop (i5-1235U, 8 GB): PR1 met (0.24 s for 6,167 lines). PR2 met (4.2 s for DayTrader, 15,374
lines). PR3 met for the rules (0.45 s) and, with the 8-bit model, for small and typical medium projects (253 s, 298 s with loading);
the biggest medium projects (about 300 s plus loading) and large ones (about 400 s, both estimated) go over. PR4 met on a
medium project with the model (Python and Java together peaked at 0.7 GB of resident memory). PR5 met
with the 8-bit model (peak 0.83 GB, 13 s per class).

### 3.4 Software quality attributes

- **Reproducibility:** every experiment records seed, generator version, git commit and tool versions.
- **Correctness:** every released project passes FR-G14. Unit tests cover every analyser.
- **Maintainability:** new domains are data-only (`domains.py`). New transformation rules are separate functions with their own tests.
- **Portability:** pure Python plus optional Java tooling; runs on Windows, macOS and Linux.
- **Transparency:** every changed line can be traced to a rule id (T1 to T26) or a model draft in the transformation log.
- **Safety:** no generated code is written to the output until Gate 2 approves.

### 3.5 Design constraints

See section 2.5 (C1 to C7).

---

## 4. Verification

| Method | Covers |
| --- | --- |
| Unit tests (pytest) | Every analyser, every transformation rule, the generator's determinism |
| Integration test | Generate → analyse → migrate with both gates (auto-approve in test only) |
| Release check script | FR-G14 on every dataset project |
| Sandbox tests | FR-V3 to FR-V5 on every migrated project |
| Experiments | FR-E1 to FR-E7, reported in the project report |
| Demonstration | FR-U1 to FR-U3 in the viva |

Acceptance: all M requirements are Done, and the final report contains the results for FR-E1 to FR-E7 and FR-M3.

---

## Appendix A: ground-truth schema (`ground_truth.json`)

```json
{
  "meta": {"seed": 42, "generator_version": "0.4.0", "domain": "logistics",
           "package": "com.shipfast.logistics", "naming_style": "camel", "constants_style": "named",
           "size": "medium", "difficulty": "easy|moderate|hard",
           "features": {"nested_if": 5, "split_rule": 11, "audit_sink": 5, "reflection": 5, "computed_name": 3},
           "entities": [{"name": "Shipment", "web_style": "servlet", "path": "shipment",
                         "operation": "book", "param": "weightKg", "data_access": "dao|web_jdbc",
                         "crud": ["insert", "update", "updateStatus", "deleteById", "countAll", "findByStatus"],
                         "audit_sink": "console|file|null", "trail_call": "literal|computed|null"}],
           "loc_main": 3857, "files": 49},
  "methods": [{"class": "ShipmentService", "method": "book", "cyclomatic_complexity": 6, "dead": false,
               "file": "src/main/java/...", "start_line": 12, "end_line": 40}],
  "dead_code": [{"kind": "method|class|branch", "symbol": "ShipmentDao.purgeQuery",
                 "file": "...", "start_line": 90, "end_line": 92}],
  "smells": [{"type": "sql_concat", "class": "ShipmentDao", "file": "...", "start_line": 20, "end_line": 21}],
  // smell types: god_class, long_method, magic_number, sql_concat, swallowed_exception, static_mutable, copy_paste
  "business_rules": [{"id": "R03", "entity": "Shipment", "operation": "book", "shape": "combo",
                      "form": "plain|nested|split",  // split rules also carry "predicate": {method, file, lines}
                      "statement": "Shipment.book: weightKg above 25000 needs priority of at least 2",
                      "formal": "weightKg > 25000 and priority < 2 -> REJECT",
                      "outcome": "REJECTED:PRIORITY_TOO_LOW", "params": {"limit": 25000, "min_level": 2},
                      "file": "...", "start_line": 30, "end_line": 32}],
  "dependencies": [{"groupId": "log4j", "artifactId": "log4j", "version": "1.2.17",
                    "cves": [{"id": "CVE-2019-17571", "severity": "CRITICAL"}]}],
  "characterization_tests": [{"entity": "Shipment", "operation": "book", "service": "ShipmentService",
                              "why": "tier boundary", "num": 1000000.0, "level": 5, "status": "ACTIVE",
                              "param": 9000.0, "expected": "OK:freight=25.00"}],
  "golden_master": {"dir": "golden_master", "cases": 219, "seed_rows": 60, "endpoints": 57,
                    "endpoints_covered": 57, "by_kind": {"read": 81, "operation": 100, "write": 38}}
}
```

`golden_master/seed.sql` holds the seeded rows; `golden_master/cases.json` the ordered cases:

```json
{"format": 1, "seed_sql": "golden_master/seed.sql", "ordered": true,
 "cases": [{"id": "card-07", "entity": "Card", "style": "jaxrs", "kind": "read|operation|write",
            "why": "input above record limit", "endpoint": "Card POST /{id}/charge",
            "request": {"method": "POST", "path": "/api/card/CAR-102/charge", "query": {"purchase": "200.0"}},
            "expected": {"status": 200, "body": "REJECTED:EXCEEDS_CREDIT_LIMIT"}}]}
```

## Appendix B: JobState (shared pipeline state)

| Key | Written by | Content |
| --- | --- | --- |
| project_dir, staging_dir, output_dir, meta, run_maven, run_sandbox | caller | Inputs (`run_sandbox`: off, auto, docker or local) |
| ingestion | Ingestion | Class list, LOC, deps, entry configs |
| comprehension | Comprehension | Business rules, class summaries |
| graph | Dependency Graph | Edges, entry points |
| risk | Risk & Dead-Code | Dead code, smells, ranking, CC |
| plan | Planner | Ordered steps, removals, kept items, revision, answers to the reviewers' comments |
| gate1 / gate2 | Gates | approved, reviewer, comment, seconds spent (every decision is also kept in `reviews`) |
| transform | Transformation | Log, diffs, file map, engine, model stats (classes drafted, fallbacks by reason, units, seconds, compile check) |
| security | Security Scan | CVEs and findings before and after |
| tests | Test Gen + Sandbox | Rule preservation, test counts, Maven result, golden master (rate, mismatches, URL map) |
| docs | Documentation | MIGRATION.md text |
| published | Orchestrator | Output folder and zip |
| retries | Test node | Transformation retry count |
| events | all | Timestamped agent log (append-only) |

## Appendix C: traceability (problem statement → requirements)

| Problem from the proposal | Requirements |
| --- | --- |
| No standard enterprise legacy dataset with labels | FR-G1 to FR-G16, FR-E4, FR-E5 |
| LLM non-determinism and cost in dataset creation | C1, C4, FR-G1, FR-G14 |
| Fragmented refactoring pipelines | FR-O1 to FR-O8, FR-A1 to FR-A10, FR-T1 to FR-T8, FR-S1 to FR-S4, FR-V1 to FR-V5 |
| Behaviour must be preserved | FR-G10, FR-G11, FR-V1 to FR-V5 |
| No change finalised without a human | FR-O3, FR-O4, FR-O7, FR-E7 |
| Must train own model on limited hardware | C2, C3, FR-M1 to FR-M4 |
