# CLAUDE.md

Guidance for Claude Code working in this repository.

## What this project is

CodeBridge is a final-year college project owned by Kali Gupta. It has two parts:

1. A **zero-LLM generator** of legacy Java EE projects (Servlets, Struts 1, JAX-RS, raw JDBC, Maven) with exact ground truth (`ground_truth.json`).
2. A **9-agent LangGraph pipeline** that migrates them to Spring Boot 3 behind two human approval gates.

Requirements: `docs/SRS.md`. Current state and milestones: `docs/handoff.md`.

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
streamlit run app.py                                      # UI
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
```

After changing the generator, check three things: `pytest` passes, `batch_eval.py` scores have not dropped (for every `--size` and every `--difficulty`), and `release_check.py` passes (on an `easy` and a `hard` dataset), plus `cli.py migrate --maven` on at least 3 seeds (migrated code in `workspace/staging/...`). Bump `GENERATOR_VERSION` when output changes.

## Architecture

```
codebridge/
  generator/   domains.py  data only: domain packs, CVE table, filler fields
               generate.py build_spec(seed) -> render_* templates -> finalize() -> files + ground truth
               golden.py   golden-master seed.sql + ordered HTTP cases with predicted responses (FR-G11)
  analysis/    javaparse.py  tree-sitter -> ProjectModel (ClassInfo, MethodInfo, cc)
               analyzers.py  call graph (+ dispatch, reflection), entry points, dead code, smells,
                             business rules (+ nested ifs, predicate methods), CVEs, risk; ablation()
               run.py        analyze(project) -> JSON-ready dict
  evaluation/  score.py      analysis vs ground truth (P/R/F1, MAE, rule recall by form)
               pmd_baseline.py, pmd_ruleset.xml  PMD + CPD smell baseline (FR-E2)
               similarity.py 5-gram Jaccard over Java tokens (dataset diversity filter)
  security/    scanners.py   OSV-Scanner + Semgrep (semgrep_rules.yml), offline fallback (FR-S1/S2/S4)
  sandbox/     runner.py     run legacy (JDK 8 + Jetty 9.4) / migrated (JDK 17) app on seeded H2: Docker or local
               docker/       legacy.Dockerfile, modern.Dockerfile, run.sh (built once, IMAGE_VERSION tag)
               replay.py, routes.py, check.py  golden master: record legacy, replay migrated, preservation rate
  tools.py     find_tool(): PMD_HOME / OSV_SCANNER / SEMGREP, PATH, then CODEBRIDGE_TOOLS (~/tools)
  transform/   rule_based.py rules T1..T13, transform_project()
               model_transformer.py  optional fine-tuned model, falls back to rules
  pipeline/    graph.py      JobState, 9 agent nodes, gate1/gate2 interrupts, retry loop, publish,
                             SQLite checkpointer, list_jobs / job_result for resuming
app.py, cli.py  UI and CLI    training/  pair export, Kaggle training, evaluation
scripts/        batch_eval.py, make_dataset.py (FR-G13/15), release_check.py (FR-G14)
```

Pipeline order: ingestion → comprehension → dependency_graph → risk_deadcode → planner → gate1 → transformation → security_scan → test_sandbox (retry to transformation up to 3 times) → documentation → gate2 → publish. Rejecting at either gate goes back to the planner.

## Conventions

- **Template markers.** Templates emit `//@@B <kind> key=value ...` and `//@@E` lines around injected code. `finalize()` strips them and records exact line spans. Kinds: `method` (needs `name=` and `cc=`), `dead` (`kind=method|class|branch`, `symbol=`), `smell` (`type=`), `rule` (`id=`, `shape=`, `form=plain|nested|split`), `pred` (`id=` of the split rule whose predicate method it wraps). Attribute values contain no spaces. Markers nest.
- **Adding a domain** is data-only: add a pack to `DOMAINS` in `domains.py` with the same role keys and at least 12 entities (the `large` size draws up to 12). No template change. `op` must not be a Java keyword or one of the template's own method names (`list`, `get`, `count`, `byStatus`, `create`, `update`, `setStatus`, `delete`, `legacyAudit`, `auditTrail`, `invoke`, `record`, and the predicate names in `PREDICATES`), and the entity, param and tier-label variable names must stay distinct under all three naming styles. `tests/test_generator.py::test_domain_names_compile_safely` checks this.
- **Size knob.** `SIZES` in `generate.py` sets entity count, filler columns and CRUD operations per entity. `small` is about 1,300 to 2,000 lines, `medium` (default) 3,300 to 4,500, `large` 5,500 to 6,500.
- **Difficulty knob (FR-G16).** `DIFFICULTIES` in `generate.py`: `easy` (default) is byte-identical to generator 0.2.0; `moderate` and `hard` add nested-if combo rules, rules split into private predicate methods, web classes logging through the `AuditSink` interface (`MailAuditSink` never instantiated), and `LegacyHelper.invoke(service, "auditTrail", rec)` reflective calls (`hard` also builds the name by concatenation). Features come from a separate RNG in `apply_difficulty()`, so the base project (entities, rules, deps) is the same at every level, and each non-easy project has every feature at least once.
- **Analyzer features and ablation.** The analyses for the harder variants (`dispatch`, `reflection`, `nested_ifs`, `predicates`) can be switched off with `ablation(...)` in `analyzers.py` or `batch_eval.py --ablate`; with all four off the analyzer behaves as in M1. Keep that true when adding analyses for new variants.
- **External tools are optional.** PMD, OSV-Scanner and Semgrep are found by `codebridge/tools.py`; every caller falls back to built-in analysis and reports which source it used. The test suite sets `CODEBRIDGE_SCANNERS=off` (`tests/conftest.py`) and uses recorded tool output; never make a test depend on Java, PMD, network, Docker or the scanners.
- **Golden master (FR-G11).** `generator/golden.py` writes `golden_master/seed.sql` and `golden_master/cases.json` (ordered HTTP cases with expected responses from the reference model; reads and operations first, writes last, each on its own row). It uses its own RNG, so other files do not change. A new endpoint or response format needs a case and a matching prediction; the Docker record step checks the predictions against the real legacy app (`legacy_vs_expected` must stay 100%).
- **Sandbox.** Containers run one at a time, capped at 2 GB, ports on 127.0.0.1 only, project and seed mounted read-only. Change `docker/*` → bump `IMAGE_VERSION` in `runner.py`. Legacy recordings are cached in `workspace/sandbox/recordings` by project content hash. Migrated URLs differ (`/x.do` → `/x`, `/api/x` → `/x`); `routes.py` maps them for the replay and MIGRATION.md lists them.
- **Checkpoints.** `build_graph()` uses SQLite at `CODEBRIDGE_CHECKPOINTS` (default `workspace/checkpoints.sqlite`); tests point it at a temp folder. Pass a checkpointer explicitly in tests that need isolation.
- **Threshold smells.** `long_method` and `god_class` are defined by size (SRS FR-A7), so `threshold_smells()` records them from method markers and the class span rather than from markers. All other smells are injected with markers.
- **Copy-paste smell** = 5 or more consecutive statements repeated verbatim inside one class (`CLONE_MIN_STATEMENTS`). Templates must not repeat 5 statements in a class by accident; cross-class JDBC boilerplate is intentionally out of scope.
- **Web templates and the transformer.** Every `out.print(...)` is followed by `return;`/`return null;` or ends the method (T6), a request parameter is declared at most once per method (T5), and JAX-RS endpoints use only `@PathParam`/`@QueryParam` with distinct (verb, path) pairs.
- **Adding a smell or dead-code kind:** inject it with markers in the generator, detect it in `analyzers.py`, add a test, and check `batch_eval.py`.
- **Adding a transformation rule:** a separate function in `rule_based.py`, a new `T<n>` id appended to `log`, and a test.
- **Agents** are plain functions `(state) -> partial state dict`. Keep heavy objects (tree-sitter nodes, graphs) out of the state; re-run `ingest()` inside the agent instead. State must stay JSON-serialisable for the checkpointer. Append to `events` with `ev(agent, msg)`.
- Generated Java targets Java 8 and must compile with `--release 8`. Migrated Java targets Java 17 and Spring Boot 3.3.x.
- Python 3.10+. Type hints with `from __future__ import annotations`. No new heavy dependencies in the runtime path without a reason in the PR description.
- `workspace/` is output only. Never commit it.

## Things that look wrong but are intentional

- Generated legacy code is deliberately bad: string-built SQL, swallowed exceptions, magic numbers, static mutable maps, dead methods. Do not "fix" templates unless the task is about the generator.
- Bean getters and setters in `model` classes count as reachable once the class is used (reflection by JSP EL and serializers).
- Unresolved call receivers link to every project method with that name. This is conservative on purpose: it avoids false dead-code reports.
- Perfect scores on generated data are expected; harder variants and real repos are where the evaluation matters.
