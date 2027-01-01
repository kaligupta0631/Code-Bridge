# CLAUDE.md

Guidance for Claude Code working in this repository.

## What this project is

CodeBridge is a final-year college project owned by Kali Gupta. It has two parts:

1. A **zero-LLM generator** of legacy Java EE projects (Servlets, Struts 1, JAX-RS, raw JDBC, Maven) with exact ground truth (`ground_truth.json`).
2. A **9-agent LangGraph pipeline** that migrates them to Spring Boot 3 behind two human approval gates.

Requirements: `SRS.md`. Current state and milestones: `handoff.md` (both at the repo root, next to this file; the code is in `codebridge/`).

## Hard rules

- **No LLM APIs.** Never add code, dependencies or config that calls OpenAI, Anthropic, Google, Mistral, Cohere or any hosted model, not even in tests or scripts. The only learned component is the team's own fine-tuned model in `models/`, loaded by `codebridge/transform/model_transformer.py`.
- **CPU-only inference within 8 GB RAM.** Nothing in the runtime path may need a GPU. Training scripts in `training/` target Kaggle or Colab and are never imported by the app.
- **Never use Apurva's personal GitHub.** Do not push to it, add it as a remote, link it in docs, or put that account in commit metadata. Use only the repository the project owner has set up for this project. Ask if unsure.
- **The generator must stay deterministic.** Same seed and version give identical output. Use the `random.Random(seed)` instances passed around; never the global `random`, time, or dict ordering from sets.
- **Ground truth must stay exact.** Any code a template injects must be wrapped in markers (below), and the stated cyclomatic complexity must match lizard.
- **Human gates stay on.** Do not remove or bypass `interrupt()` in `gate1_node` / `gate2_node`. `--auto-approve` is debug only.

## Commands

```bash
pip install -r requirements.txt
python -m pytest -q tests                                 # fast, no Java needed
streamlit run app.py                                      # UI (one person)
(cd deploy && ./setup.sh <domain> && ./smoke_test.sh)     # several users, on a Linux server: docs/deploy.md (free demo: docs/codespaces.md)
python cli.py generate --seed 42 --domain banking [--size small|medium|large] [--difficulty easy|moderate|hard]
python cli.py analyze workspace/generated/banking-legacy-42
python cli.py migrate workspace/generated/banking-legacy-42 [--maven] [--sandbox auto|docker|local] [--auto-approve]
python cli.py jobs                                        # saved jobs (workspace/checkpoints.sqlite)
python cli.py resume <job id>                             # continue a job after a restart
python cli.py sandbox <legacy project> <migrated project> [--mode docker|local]   # golden master only
python scripts/batch_eval.py --seeds 0-19 [--size medium] [--difficulty hard] # all scores must stay at their current level
python scripts/batch_eval.py --seeds 0-49 --difficulty hard --pmd --scanners  # + PMD/CPD baseline, OSV-Scanner, Semgrep
python scripts/batch_eval.py --seeds 0-19 --difficulty hard --ablate all      # M1 analyzer (FR-G16 analyses off)
python scripts/make_dataset.py --count 50 --size medium [--difficulty hard]   # dataset + manifest.json, 5-gram Jaccard filter
python scripts/release_check.py workspace/dataset         # FR-G14: mvn package --release 8, tests, CC = lizard
(cd workspace/generated/<project> && mvn -q test)         # legacy project must compile and pass
python training/export_pairs.py --seeds 0-149 --verify    # model pairs -> training/data (needs training/requirements.txt)
python training/kaggle_run.py all|upload|train|status|log|download  # train on Kaggle (owner's account, private) -> models/
python training/evaluate_model.py --units 300 --projects 3 --resume  # held-out logistics: units + whole projects (FR-M3)
python cli.py migrate workspace/real/daytrader7 --maven --sandbox docker  # real Java EE app (FR-T8): rules T14-T24, tests on JDK 17
python scripts/real_eval.py workspace/real/daytrader7 --labels codebridge/evaluation/labels/daytrader7_dead_code.csv --resolve  # FR-E6
python scripts/realism.py --seeds 0-59                                 # FR-E4: KS distances, generated vs DayTrader
python scripts/ablation.py --seeds 0,11,12,40,41 --sandbox local        # FR-E2 rules/model only + FR-E3 ablations (hours)
python scripts/gate_study.py prepare|status|report                     # FR-E7 (reviewer sheet: codebridge/docs/gate_study.md)
python scripts/report_figures.py                                       # FR-E8: CSV + charts -> workspace/results/report
python scripts/callgraph_recall.py workspace/staging/daytrader7-modern --source workspace/real/daytrader7  # FR-A11 (needs javap)
python training/compact_model.py                                       # model-int8.pt: less memory, faster (PR3, PR5)
python training/kaggle_run.py all --skip-upload --model qwen --to ~/tools/codebridge-qwen05b   # second model (FR-M4), comparison only
python training/evaluate_model.py --model ~/tools/codebridge-qwen05b --out workspace/eval/model-eval-qwen --resume   # needs llama.cpp in ~/tools
```

Model work needs `training/requirements.txt` (PyTorch CPU, transformers 4.57.6, kaggle; codebleu with `--no-deps`). Without them, or without `models/codebridge-codet5p-220m`, the pipeline runs the rules only.

After changing the generator, check three things: `pytest` passes, `batch_eval.py` scores have not dropped (for every `--size` and every `--difficulty`), and `release_check.py` passes (on an `easy` and a `hard` dataset), plus `cli.py migrate --maven` on at least 3 seeds (migrated code in `workspace/staging/...`). Bump `GENERATOR_VERSION` when output changes.

## Architecture

```
codebridge/
  generator/   domains.py  data only: domain packs, CVE table, filler fields
               generate.py build_spec(seed) -> render_* templates -> finalize() -> files + ground truth
               golden.py   golden-master seed.sql + ordered HTTP cases with predicted responses (FR-G11)
               similarity.py 5-gram Jaccard over Java tokens (dataset diversity filter)
  analysis/    javaparse.py  tree-sitter -> ProjectModel (ClassInfo, MethodInfo, cc); every Maven module,
                             JSP/JSF views and descriptor-declared classes for real projects
               analyzers.py  call graph (+ dispatch, reflection), entry points (+ Java EE container entry
                             points), dead code, smells, business rules (+ nested ifs, predicate methods), CVEs,
                             risk; ablation()
               run.py        analyze(project) -> JSON-ready dict
  evaluation/  score.py      analysis vs ground truth (P/R/F1, MAE, rule recall by form)
               pmd_baseline.py, pmd_ruleset.xml  PMD + CPD smell baseline (FR-E2)
               callgraph.py   call-graph recall against javap (FR-A11)
               labels/       hand labels for real projects (daytrader7_dead_code.csv, FR-E6)
  security/    scanners.py   OSV-Scanner + Semgrep (semgrep_rules.yml), offline fallback (FR-S1/S2/S4)
  sandbox/     runner.py     run legacy (JDK 8 + Jetty 9.4) / migrated (JDK 17) app on seeded H2: Docker or local;
                             docker_maven_test() runs a real project's tests on JDK 17
               docker/       legacy.Dockerfile, modern.Dockerfile, run.sh (built once, IMAGE_VERSION tag)
               replay.py, routes.py, check.py  golden master: record legacy, replay migrated, preservation rate
  server/      the version for several users (docs/deploy.md): config.py limits, store.py accounts + sessions +
               queue + quotas (SQLite), space.py a folder per user, uploads.py checks a .zip, web.py sign-in and
               the check in front of Streamlit, ui.py what app.py shows only there, worker.py runs the jobs, admin.py
  tools.py     find_tool(): PMD_HOME / OSV_SCANNER / SEMGREP, PATH, then CODEBRIDGE_TOOLS (~/tools)
  transform/   rule_based.py rules T1..T13 and T25 (bound SQL parameters), apply_rules(), transform_project()
               shared_state.py  rule T26 (FR-T5): static collections of a bean -> injected <Class>State component
               members.py    class -> header + methods (the model's units), assemble(), canonical()
               compact_model.py  8-bit form of the model on disk (model-int8.pt), used while it matches the checkpoint
               model_transformer.py  optional fine-tuned CodeT5+ (copy look-ahead decoding), parse check,
                             compile_check() (rules back for drafts that do not compile)
               real_code.py  real Java EE projects (FR-T8): classify(), rules T14-T24 (EJB, CDI, MDB, JNDI,
                             timers, resources -> Spring), support classes, manual/, compile_quarantine()
  pipeline/    graph.py      JobState, 9 agent nodes, gate1/gate2 interrupts, retry loop, publish,
                             SQLite checkpointer, list_jobs / job_result for resuming
               feedback.py   what the planner does with reviewer comments (keep ..., risk explained, or "not understood")
app.py, cli.py  UI (with the Experiments dashboard, FR-U4) and CLI; server_app.py = app.py behind the sign-in
deploy/         Dockerfile (web, worker), compose.yaml, Caddyfile, maven-mirror.conf, setup.sh, smoke_test.sh, backup.sh
training/       export_pairs.py (member-level pairs), train_codet5_kaggle.py, kaggle_run.py, evaluate_model.py;
                second model for comparison (FR-M4): train_qwen_kaggle.py (LoRA -> 4-bit GGUF), gguf_model.py (llama.cpp on 127.0.0.1)
scripts/        batch_eval.py, make_dataset.py (FR-G13/15), release_check.py (FR-G14), real_eval.py (FR-E6),
                realism.py (FR-E4), ablation.py (FR-E2/E3), gate_study.py (FR-E7), report_figures.py (FR-E8)
docs/           gate_study.md: one-page sheet for the gate-study reviewers; deploy.md: the server version; codespaces.md: the same in a
                GitHub Codespace (../.devcontainer, deploy/compose.codespaces.yaml)
```

Pipeline order: ingestion → comprehension → dependency_graph → risk_deadcode → planner → gate1 → transformation → security_scan → test_sandbox (retry to transformation up to 3 times) → documentation → gate2 → publish. Rejecting at either gate goes back to the planner.

## Conventions

- **Template markers.** Templates emit `//@@B <kind> key=value ...` and `//@@E` lines around injected code. `finalize()` strips them and records exact line spans. Kinds: `method` (needs `name=` and `cc=`), `dead` (`kind=method|class|branch`, `symbol=`), `smell` (`type=`), `rule` (`id=`, `shape=`, `form=plain|nested|split`), `pred` (`id=` of the split rule whose predicate method it wraps). Attribute values contain no spaces. Markers nest.
- **Adding a domain** is data-only: add a pack to `DOMAINS` in `domains.py` with the same role keys and at least 12 entities (the `large` size draws up to 12). No template change. `op` must not be a Java keyword or one of the template's own method names (`list`, `get`, `count`, `byStatus`, `create`, `update`, `setStatus`, `delete`, `legacyAudit`, `auditTrail`, `invoke`, `record`, and the predicate names in `PREDICATES`), and the entity, param and tier-label variable names must stay distinct under all three naming styles. `tests/test_generator.py::test_domain_names_compile_safely` checks this.
- **Size knob.** `SIZES` in `generate.py` sets entity count, filler columns and CRUD operations per entity. `small` is about 1,300 to 2,000 lines, `medium` (default) 3,300 to 4,500, `large` 5,500 to 6,500.
- **Difficulty knob (FR-G16).** `DIFFICULTIES` in `generate.py`: `easy` (default) is byte-identical to generator 0.2.0; `moderate` and `hard` add nested-if combo rules, rules split into private predicate methods, web classes logging through the `AuditSink` interface (`MailAuditSink` never instantiated), and `LegacyHelper.invoke(service, "auditTrail", rec)` reflective calls (`hard` also builds the name by concatenation). Features come from a separate RNG in `apply_difficulty()`, so the base project (entities, rules, deps) is the same at every level, and each non-easy project has every feature at least once.
- **Analyzer features and ablation.** The analyses for the harder variants (`dispatch`, `reflection`, `nested_ifs`, `predicates`) and for real Java EE code (`jee`: component annotations, descriptor- and view-named classes, lifecycle and event callbacks, `@Remote`/`@WebService` interfaces, JavaBeans properties named in views) can be switched off with `ablation(...)` in `analyzers.py` or `batch_eval.py --ablate`; with all five off the analyzer behaves as in M1. Keep that true when adding analyses for new variants. `jee` must leave generated-project scores unchanged (`batch_eval.py`).
- **Real projects (FR-T8).** A project without `ground_truth.json` gets `meta.real`. Ingestion reads every Maven module; the planner's targets come from `real_code.classify()`; the transformation is `transform_real_project()` (rules T14-T24, the model is not used: it was trained on generated layouts). JSF beans and CDI interceptors go to `manual/` by rule, then `compile_quarantine()` moves every class that still does not compile to `manual/` with its first error (compile rate = classes left in the build). With the sandbox on, the tests run on JDK 17 in Docker (`docker_maven_test`); there is no golden master (no cases), and no retry (the rules would repeat). Business rules are compared modulo `RENAMED_TYPES`, and rules in `manual/` classes are counted apart. Downloaded projects stay in `workspace/real/` (untrusted, never committed).
- **Experiment switches.** `JobState.ablate` (`risk`, `security`, `retries`, `model`, `fallback`) is set only by `scripts/ablation.py`. It is never exposed in the UI or the CLI, and the gates stay in the graph (the script approves them as reviewer "experiment").
- **Tool output is UTF-8.** Every `subprocess.run(..., text=True)` passes `encoding="utf-8", errors="replace"`: with Windows' default code page, one advisory with a non-cp1252 character silently emptied the OSV-Scanner result.
- **External tools are optional.** PMD, OSV-Scanner and Semgrep are found by `codebridge/tools.py`; every caller falls back to built-in analysis and reports which source it used. The test suite sets `CODEBRIDGE_SCANNERS=off` (`tests/conftest.py`) and uses recorded tool output; never make a test depend on Java, PMD, network, Docker or the scanners.
- **Golden master (FR-G11).** `generator/golden.py` writes `golden_master/seed.sql` and `golden_master/cases.json` (ordered HTTP cases with expected responses from the reference model; reads and operations first, writes last, each on its own row). It uses its own RNG, so other files do not change. A new endpoint or response format needs a case and a matching prediction; the Docker record step checks the predictions against the real legacy app (`legacy_vs_expected` must stay 100%).
- **Sandbox.** Containers run one at a time, capped at 2 GB, ports on 127.0.0.1 only, project and seed mounted read-only. Change `docker/*` → bump `IMAGE_VERSION` in `runner.py`. Legacy recordings are cached in `workspace/sandbox/recordings` by project content hash. A recording with an unanswered request (status 0) is refused, not stored. Migrated URLs differ (`/x.do` → `/x`, `/api/x` → `/x`); `routes.py` maps them for the replay and MIGRATION.md lists them.
- **Server mode** (`CODEBRIDGE_SERVER=1`, set by `server_app.py`; the laptop version must keep working without it). The page never runs the pipeline: `Store.enqueue` queues a step and the worker runs it. Every path or job id from the browser goes through `UserSpace.project()` / the user check in `Store`. Anything that starts Maven or a project's code must go through `runner.maven()` or `running_app()`, which use a locked-down container when `CODEBRIDGE_ISOLATION=container` and fail rather than run on the server. Never show server paths, logs or traces in the page, and add a limit for every new expensive action. GitHub Codespaces replaces Host and Origin with `localhost`, so never rely on them alone against other websites: forms also check `Sec-Fetch-Site`, and the websocket and uploads need the page token (`page_token()` in `web.py`). `docker/*` changes also need the new tag in `deploy/compose.yaml` (a test checks it).
- **One run per job.** `app.py` starts agents only through `run_job()`: one run per job and per staging folder at a
  time, for all tabs and devices, and only from the state the page shows. A Streamlit script goes on after its page is
  refreshed, so a direct `graph.invoke()` lets a job opened again run twice, and the runs delete each other's staging files.
- **Checkpoints.** `build_graph()` uses SQLite at `CODEBRIDGE_CHECKPOINTS` (default `workspace/checkpoints.sqlite`); tests point it at a temp folder. Pass a checkpointer explicitly in tests that need isolation.
- **Threshold smells.** `long_method` and `god_class` are defined by size (SRS FR-A7), so `threshold_smells()` records them from method markers and the class span rather than from markers. All other smells are injected with markers.
- **Copy-paste smell** = 5 or more consecutive statements repeated verbatim inside one class (`CLONE_MIN_STATEMENTS`). Templates must not repeat 5 statements in a class by accident; cross-class JDBC boilerplate is intentionally out of scope.
- **Web templates and the transformer.** Every `out.print(...)` is followed by `return;`/`return null;` or ends the method (T6), a request parameter is declared at most once per method (T5), and JAX-RS endpoints use only `@PathParam`/`@QueryParam` with distinct (verb, path) pairs.
- **Adding a smell or dead-code kind:** inject it with markers in the generator, detect it in `analyzers.py`, add a test, and check `batch_eval.py`.
- **Adding a transformation rule:** a separate function in `rule_based.py`, a new `T<n>` id appended to `log`, and a test. Keep every rule one method in, one method out (plus the class header): the model's units rely on it, and `test_perfect_drafts_are_used_and_match_the_rules` checks it. A rule that changes the units' targets needs a new pair export and retraining. T25 (string-built SQL -> PreparedStatement, FR-T4) and T26 (static collections -> injected `<Class>State` bean, FR-T5) are the exception by design: they run after the engine is chosen, on the rules' class and the model's draft alike, and `export_pairs.py` calls `transform_project(..., post_rules=False)`, so the pairs stay the ones the model was trained on.
- **Model units (FR-M1).** The model sees a class as its header (`migrate <layer> header[ path=/x][ jdbc]: ...`) and each method that uses a legacy API (`migrate <layer> method: ...`, `LEGACY_API` in `members.py`); other methods are kept. The export, the Kaggle script and the decoder share `MAX_SOURCE`/`MAX_NEW`; changing the prompt format, the unit split or the limits means a new export and a new model. Only web, service and DAO classes go to the model. Tests set `CODEBRIDGE_MODEL` to an empty folder and use stand-in models; only the decoder tests need torch (skipped without them).
- **Second model (FR-M4).** Qwen2.5-Coder 0.5B is ours too (LoRA on the same pairs) and only compared with CodeT5+ in `evaluate_model.py`. The application never loads it: `codebridge/` must not import `training/`. `SEP` must be the same in `train_qwen_kaggle.py` and `gguf_model.py` (a test checks it).
- **Decoder.** Greedy with copy look-ahead (output identical to plain greedy), plus one enforced invariant: an `INSERT ... VALUES (?, ...)` gets one `?` per column (`close_placeholders`, `fill_placeholders`). Do not add other output rewrites without measuring them separately, as `evaluate_model.py` does (`decoder_repairs`). The pipeline frees the model after the transformation step (`unload_model()`); keep it that way on 8 GB laptops. `model-int8.pt` (one thread) is used when it is there; `CODEBRIDGE_MODEL_COMPACT=0` gives the 32-bit weights (four threads), which every result before 30 Dec used.
- **Reviewer comments.** `pipeline/feedback.py` reads the comments of all earlier decisions: `keep` stays in force for every later plan and brings along the dead code the kept item needs to compile (`also_needed()` in `analyzers.py`), and each comment of the latest rejected plan gets an answer in `plan["feedback"]`, shown at Gate 1. It is text matching only; never add a model there.
- **Agents** are plain functions `(state) -> partial state dict`. Keep heavy objects (tree-sitter nodes, graphs) out of the state; re-run `ingest()` inside the agent instead. State must stay JSON-serialisable for the checkpointer. Append to `events` with `ev(agent, msg)`.
- Generated Java targets Java 8 and must compile with `--release 8`. Migrated Java targets Java 17 and Spring Boot 3.3.x.
- Python 3.10+. Type hints with `from __future__ import annotations`. No new heavy dependencies in the runtime path without a reason in the PR description.
- `workspace/` is output only. Never commit it.

## Things that look wrong but are intentional

- Generated legacy code is deliberately bad: string-built SQL, swallowed exceptions, magic numbers, static mutable maps, dead methods. Do not "fix" templates unless the task is about the generator.
- Bean getters and setters in `model` classes count as reachable once the class is used (reflection by JSP EL and serializers).
- Unresolved call receivers link to every project method with that name. This is conservative on purpose: it avoids false dead-code reports.
- Perfect scores on generated data are expected; harder variants and real repos are where the evaluation matters.
