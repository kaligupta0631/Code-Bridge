# CodeBridge handoff

For: Kali Gupta, or anyone continuing the project. Written 10 Dec 2026, right after the demo was built;
updated 11 Dec 2026 when milestones M1 (Generator v1), M2 (Analysis + harder variants) and M3 (Sandbox)
were built, 21 Dec 2026 when M4 (own model: trained on Kaggle, evaluated on the held-out domain)
was finished, and 21 Dec 2026 again for M5 (real code) and M6 (experiments).
New target (owner's decision, 21 Dec 2026): finish the project before 30 Dec 2026. Formal final
submission stays 10 Mar 2027.

## Server version for several users (28 Dec 2026, branch `deploy`)

Asked for by the owner. SRS section 1.2 lists production deployment as out of scope, so this is an extra. Guide: `codebridge/docs/deploy.md`.

| Part | Where | Status |
| --- | --- | --- |
| Accounts, sessions, queue, limits | `codebridge/codebridge/server/` (`store.py`, `web.py`, `config.py`), `server_app.py` | Done; tested, also in a browser |
| Project upload, a folder per user | `server/uploads.py`, `server/space.py`, `server/ui.py` | Done; tested, also in a browser |
| Jobs in a separate worker, go on after a restart | `server/worker.py` | Done; tested without containers |
| Isolated builds and tests | `sandbox/runner.py` (server mode), `sandbox/docker/` (image version 3) | Done; a hostile test build on GitHub reached no internet, server, other container or users' files |
| Installation | `codebridge/deploy/` | Works on fresh Ubuntu machines at GitHub (x86 and ARM). **No public server yet**: the owner picks the host (first choice: Azure for Students, no card) |
| Test of the two lines above | `deploy/smoke_test.sh`, `.github/workflows/deploy-test.yml` | Passed on 28 Dec: banking seed 42, small, worker killed in the middle: 57/57 tests, 126/126 golden-master responses, 27/27 rules, published. Runs on every push to `deploy` |

**GitHub Codespaces (28 Dec 2026):** the free way to show the full server version at a demo or the viva; not always on.
Guide: `codebridge/docs/codespaces.md`. Files: `.devcontainer/devcontainer.json`, `deploy/compose.codespaces.yaml`,
`deploy/setup.sh` (knows a codespace). GitHub's port forwarding replaces Host and Origin with `localhost`, so sign-in now
also uses `Sec-Fetch-Site`, a `__Host-` session cookie, and a page token tied to the session. Tested in a browser behind a
stand-in for that forwarding; the `codespace` job in `deploy-test.yml` builds the same machine and runs the smoke test.
Still open: the first start in a real codespace, by the owner.

Not tested yet: the trained model inside the worker (it is not in git, so GitHub ran the rules only; its libraries load), a
certificate for a real domain, and several people using it at once for a long time.

The laptop version works as before: every server feature is behind `CODEBRIDGE_SERVER=1`.

## 0. M5 (Real code) and M6 (Experiments): what changed on 21 Dec 2026

| Deliverable | Where | Status |
| --- | --- | --- |
| Real Java EE projects through the pipeline (FR-T8) | `transform/real_code.py` (classify, rules T14-T24, support classes, `manual/`, `compile_quarantine()`), `sandbox/runner.py::docker_maven_test`, `pipeline/graph.py` | Done on DayTrader 7 |
| Java EE entry points in the analyzer | `analysis/analyzers.py` (`jee` feature: component annotations, descriptor- and view-named classes, lifecycle and event callbacks, `@Remote`/`@WebService` interfaces, JavaBeans properties named in views), `analysis/javaparse.py` (every Maven module, JSP/JSF views) | Done; generated-project scores unchanged |
| Hand-labelled dead code (FR-E6) | `codebridge/evaluation/labels/daytrader7_dead_code.csv` (28 rows), `scripts/real_eval.py` | Done; labels need a second team member's check |
| Gate timing and job list (FR-O5, FR-O8) | `reviews` in JobState with seconds per decision; job list in the app's sidebar | Done |
| Realism, KS distances (FR-E4) | `scripts/realism.py` | Done |
| Baselines and ablations (FR-E2, FR-E3) | `scripts/ablation.py` (configs `full`, `rules_only`, `model_only`, `no_risk`, `no_security`, `no_retries`; `JobState.ablate`), `--rescan-security` | Done (OpenRewrite not run), see below |
| Gate study pack (FR-E7) | `scripts/gate_study.py prepare/status/report`, `codebridge/docs/gate_study.md` | Done on 30 Dec: `study-01` to `study-10` reviewed at both gates and published (see below) |
| Charts and CSVs (FR-E8), experiments tab (FR-U4) | `scripts/report_figures.py` → `workspace/results/report/`, Experiments tab in `app.py` | Done |

**DayTrader 7** (github.com/samisalkosuo/sample.daytrader7, a fork of WASdev/sample.daytrader7, kept in
`workspace/real/daytrader7`, never committed): 113 classes, 995 methods, 15,374 lines in two code
modules (EJB and web). `cli.py migrate workspace/real/daytrader7 --maven --sandbox docker` takes 302 s.

| Measure | Result |
| --- | --- |
| Dead-code findings, Java EE analysis on / off (M1 analyzer) | 26 / 814 |
| Precision against the hand labels | 26 of 26 = 1.0 (M1 analyzer at most 0.032). The first labelled run had 2 false findings (a method of a `@Remote` interface, a JSF bean property bound in a view); both led to analyzer fixes |
| Classes that compile on Spring Boot 3.3.5 / Java 17 | 93 of 108 (86%); the other 15 are in `manual/` with their first compile error (JSF beans and CDI interceptors go there by rule) |
| Tests on JDK 17 in Docker | 35 of 45 pass; 8 of the failures need DayTrader's database to be built first, 2 depend on the original server |
| Business rules kept | 11 of 11 in compiled classes, plus 1 in a `manual/` class |
| Dependency advisories after migration | 142 in 30 of 122 resolved artifacts (16 critical, 47 high, 65 medium, 13 low, 1 unknown), all from the Spring Boot 3.3.5 line. The legacy project declares only `provided` Java EE APIs, so its count is 0. Moving to a newer Spring Boot line needs the owner's approval (new downloads) |

**Realism** (`scripts/realism.py --seeds 0-59`, 2,352 generated classes vs DayTrader's 113): KS distance
0.195 lines per class, 0.268 methods per class (median 6 vs 4: generated model classes have getters and
setters for every filler column), 0.066 complexity per method, 0.165 fan-out per class.

**Baselines and ablations** (`scripts/ablation.py --seeds 0,11,12,40,41 --sandbox local`, 30 runs on
21 Dec, then `--rescan-security`; logistics, held out from training: small easy, small hard, medium easy,
medium moderate, medium hard; 174 classes). Every configuration passed all 347 Maven tests, matched all
1,029 golden-master responses and kept all 174 business rules.

| Configuration | Drafted by the model | Dead methods left | Lines | Code findings at Gate 2 | Median minutes |
| --- | --- | --- | --- | --- | --- |
| full | 117 | 0 | 15,276 | 61 | 9.3 |
| rules_only | 0 | 0 | 15,276 | 61 | 2.1 |
| model_only (no fallback, no compile check) | 117 | 0 | 15,276 | 61 | 2.0 |
| no_risk | 117 | 114 (+9 dead classes) | 16,137 | 62 | 2.1 |
| no_retries | 117 | 0 | 15,276 | 61 | 1.7 |
| no_security | 117 | 0 | 15,276 | 0 | 0.8 |

Read with care: the model's drafts are computed in the `full` run and cached for the other configurations,
and `full` also records the legacy app, so only `full`'s time includes inference. No run needed a retry or
a fallback, so on generated code those safeguards show their cost, not their benefit. One `model_only` run
(seed 41) took 51 minutes, 45 of them between the Maven tests and the end of the replay; cause not found
(the laptop may have slept). CVEs after migration are 0 because the starters' versions come from the parent
and are "not checked". Results: `workspace/results/ablation.json`, `report/ablation_summary.csv`.

**Semgrep found nothing for a while.** Semgrep skips files that git ignores, and every project lives
under the git-ignored `workspace/`, so it scanned 0 files and the Security agent reported 0 code findings
(the DayTrader run and the first ablation runs included). `security/scanners.py` now passes
`--no-git-ignore`; test `test_semgrep_scans_git_ignored_projects`. Legacy logistics seed 0 small now
gives 3 findings (CWE-89, CWE-209 twice). `scripts/ablation.py --rescan-security` re-runs both scanners
on the saved stages of a finished ablation.

**Performance on the laptop** (measured while the ablation ran, so upper bounds): PR1 a large project
(6,167 lines) generates in 0.24 s; PR2 analysis 2.7 s for a large project and 4.2 s for DayTrader
(scanners off); PR3 rule transformation 0.45 s.

**25 Dec: string-built SQL is now rewritten (FR-T4).** Rule T25 (`rule_based.py::bind_sql_parameters`)
turns a `Statement` whose query concatenates quoted values (`"... = '" + x + "'"`) into a
`PreparedStatement` with one `setString` per value, and drops the `Statement` import when nothing else
uses it. It runs after the engine is chosen, on the rules' class and on the model's draft alike, so the
model's units and targets are unchanged (`export_pairs.py` calls `transform_project(..., bind_sql=False)`,
and the model needs no retraining). Tests: `test_t25_binds_quoted_values_and_leaves_the_rest`,
`test_t25_on_a_generated_project_and_off_for_the_model_pairs`. Re-run of `ablation.py --configs
full,rules_only` on the same 5 projects (`workspace/results-t25/`): 347/347 tests, 1,029/1,029
golden-master responses, 174/174 business rules, model and rules output still identical; code findings at
Gate 2 went from 61 to 26 (CWE-89 35 → 0; CWE-209 20, CWE-396 3 and CWE-470 3 unchanged).
`pytest tests`: 109 passed.

**25 Dec: model speed and memory, measured again.** On 24 held-out units, 4 threads take 4.19 s per unit,
8 threads 5.41 s and 10 threads 5.51 s, with the same exact output (24/24): the extra threads land on the
i5-1235U's slower efficiency cores, so the default of 4 stays. Dynamic int8 also keeps the output exact
(24/24) but does not lower the peak, because the fp32 weights are loaded first (peak working set 1.48 GB
before, 1.57 GB with int8). Medium projects repeat about 10 of their 125 units, so caching them would save
about 8%, not enough for PR3. PR3 with the model (medium projects) and PR5 memory stay as limits; both
would need a new runtime (ONNX Runtime) or a pre-quantised model file, which means a new download.

**30 Dec: last open requirements.** What was still open and could be done without a download:

| Requirement | Result |
| --- | --- |
| FR-T5, static mutable state | Rule T26 (`transform/shared_state.py`): static collections of a bean move to an injected `<Class>State` component. Synchronized collections, not concurrent ones, because those reject null keys. `new XService()` still works for the characterization tests. Runs after the engine like T25; `transform_project(..., post_rules=False)` (was `bind_sql=False`) switches both off for the model's pairs. 5 held-out projects, rules only: 347/347 tests, 1,029/1,029 responses, 174/174 rules (`workspace/results-t26/` in the deploy worktree) |
| FR-A11, symbol solver | Not needed. `scripts/callgraph_recall.py` takes javac's own call instructions as the reference: 1,290 of 1,290 calls between project methods found on DayTrader (recall 1.00, precision 0.37). Fixed on the way: calls in static blocks and field initializers, calls to inherited methods, nested classes with the same name in two files. DayTrader findings unchanged; `batch_eval.py` still 1.0 at every size and difficulty; with all analyses off the scores equal the M1 analyzer's |
| FR-T2, reviewer comments | `pipeline/feedback.py`: a rejection is always answered at the next Gate 1. The study's two real questions ("Ddbutil risk is very high", "why legacyHelper have high risk now") now get the numbers behind the score. Since 1 Jan 2027 a kept item keeps the dead code it needs (`analyzers.also_needed`): in the demo rehearsal `keep DepositDao.deleteAllLegacy` still removed the helper that method calls, and the migrated project did not compile |
| PR5, model memory under 1 GB | Met with `model-int8.pt` (`training/compact_model.py`, once per trained model): peak 0.83 GB instead of 1.65 GB. 299 of 300 held-out units exact (32-bit: 300); test-418 loses a space (`StringDutyCeilingParam`), does not parse and falls back to the rules. Results: `workspace/eval/model-eval-int8` |
| PR3, medium project with the model under 5 minutes | Met since 1 Jan 2027 for a typical medium project, narrowly: seed 40 (medium, moderate) takes 253 s, 298 s with loading the model (one run, plugged in, OneDrive nearly idle); 41 of 41 files equal the rules'. It was 359 s with 4 threads and OneDrive busy. One thread is now the default for the 8-bit model, and repeated units are drafted once (113 drafts for 124 units). Estimated from the length of the units: medium 213 to 302 s (18 projects, median 257), large 395 to 421 s (6 projects), plus 15 to 45 s for loading, so the biggest medium projects and all large ones go over |

`pytest tests`: all 178 tests pass (run in parts). OneDrive syncs every file the pipeline writes under `workspace/` and used 3 to 4 cores for
hours; pause it (or keep the project outside OneDrive) before timing anything. Since 1 Jan 2027 the sandbox talks to the
local apps directly (`replay.DIRECT`): behind a network proxy the requests to 127.0.0.1 went to the proxy and the run hung.

Left on purpose: OpenRewrite (FR-E2) and the SCARF applications (FR-E6), not downloaded by the owner's decision.

**1 Jan 2027: second model (FR-M4), for comparison only.** LoRA on Qwen2.5-Coder 0.5B, same pairs and same held-out
domain as CodeT5+. The application does not use it.

| Measure (logistics, never seen in training) | CodeT5+ 220M (in the app) | Qwen2.5-Coder 0.5B |
| --- | --- | --- |
| Training on one Kaggle T4 | all weights, 78 min | LoRA (8.8 of 503 million values), 59 min |
| On the laptop | 8-bit, PyTorch, 1 thread, 0.83 GB | 4-bit GGUF, llama.cpp, 4 threads, 540 MB |
| 300 units exact, plain greedy | 93.7% (32-bit) | 97.3% |
| 300 units exact, with the placeholder rule | 99.7% (32-bit: 100%) | 97.3% (the rule was never needed) |
| CodeBLEU, units that parse | 0.9991, 99.7% | 0.9945, 100% |
| Classes used in 3 projects | 63 of 66 (32-bit; 3 over the input limit) | 63 of 66 (3 do not compile) |
| `mvn test` of the 3 projects | pass | pass |
| Same 12 units, same load | 2.0 s per unit | 5.4 s per unit |

- Qwen counts long `INSERT` placeholder lists correctly, CodeT5+'s one weak spot. Its own 8 misses are all in web
  classes: five declare a variable twice, two leave an `out.print`, one writes the annotation `Delete`. All parse; the
  compile check has to catch them.
- The 3 classes that do not compile are the same 3 that are over CodeT5+'s input limit (web classes of seed 25 with a method
  of 797 to 802 CodeT5+ tokens; the training pairs end at 768). Qwen accepts the length but leaves
  `String id = request.getParameter("id");` in each, and nothing else differs from the rules' class.
- The 4-bit file lives outside the repository and OneDrive in `~/tools/codebridge-qwen05b` (also in the private kernel
  `codebridge-train-qwen`), llama.cpp b13880 in `~/tools/llama.cpp`. Results: `workspace/eval/model-eval-qwen`; the laptop
  slept twice during that run, so use `speed.txt` there for times, not `seconds_per_class`.
- Kaggle shows a kernel's log only after it has ended. The preflight of the script finds tool and memory problems in the
  first two minutes.

**30 Dec: gate study finished (FR-E7).** `study-01` to `study-10` are reviewed at both gates and published.

| Decisions by | Reviewers | Decisions | Approved first time | Gate 1 | Gate 2 | Minutes: mean / median / longest |
| --- | --- | --- | --- | --- | --- | --- |
| Independent reviewers | 8 | 13 | 80% | 3 of 5 | 5 of 5 | 0.74 / 0.41 / 1.85 |
| Project team ("sam" is the owner) | 1 | 10 | 100% | 5 of 5 | 5 of 5 | 0.90 / 0.24 / 3.70 |
| Everyone | 9 | 23 | 90% | 8 of 10 | 10 of 10 | 0.81 / 0.38 / 3.70 |

Made with `gate_study.py report --team sam --same salonu=saloni` (one person typed two spellings), then
`report_figures.py`. To say wherever these numbers are used:
- 15 of 23 decisions took under 30 s and 8 have a comment: acceptance, not a careful check.
- The 3 rejections (study-04 twice, study-09 once) did not change the plan: at that time the planner read only `keep <Class>` comments and said nothing about the others (changed the same day, see above; the study was not repeated).
- 4 jobs were decided by the project team alone, 4 by independent reviewers alone, 2 by both.
- study-08 was run again once from its saved gate 1 approval, after overlapping runs damaged its files (`run_job()` prevents that now).
- `study-11` to `study-16` were added after the first results and have no reviews. Decisions in jobs outside the study are not counted.
- study-10 showed 77/79 golden-master responses at gate 2: the busy laptop did not answer two requests to the legacy app within
  30 s, and the time-outs were stored as its behaviour. A fresh recording gives 79/79. `record_legacy()` now refuses such a
  recording. All ten projects together: 436/436 tests, 977/977 responses, 212/212 business rules.

**28 Dec: gate study, review screen fixed.** At that time the study had no counted reviews. On 25 Dec six decisions were made, but in three new jobs started from study-09's project
(a9cbb39f, 7091dd18, 456918cc), 4 to 20 s each and with Maven off. They cover one project outside the study,
so they are not counted. The screen caused it: a project left in the picker replaced the opened job, and
"Start migration job" was the most visible button. In `app.py`, study jobs now come first in the list, an
opened job stays open, a blue box names the job and gate, starting another job is folded away during a
review, and a decision needs a reviewer name. `gate_study.py status` and `report` name decisions made outside
the study jobs. The whole path was rehearsed on a separate job outside the study (logistics seed 408, small
hard, own checkpoint file): gate 1 to gate 2 took about 8 minutes, 56/56 tests, 121/121 golden-master
responses, 28/28 rules. New `tests/test_app.py`; `pytest tests`: 112 passed.

**Not done, by the owner's decision.** The SCARF applications and OpenRewrite were not downloaded, so
FR-E6 has one real application instead of three and FR-E2 has no OpenRewrite baseline. Both are listed as
limits in the report.

**Report and slides.** Drafted as Claude artifacts (private to the owner until shared): the report
"CodeBridge final project report (draft)" and the deck "CodeBridge final presentation". Team names, roll
numbers and the guide's name are placeholders to fill in. On 28 Dec the
Phase-I references were checked: 1, 4, 10, 25 and 27 do not exist as cited, and 3, 5, 8 and 26 have wrong
details. The corrections are suggestions in the report draft, for the owner to accept or reject.

## 0-M4. M4 (Own model): what changed on 11–21 Dec 2026

| M4 deliverable | Where | Status |
| --- | --- | --- |
| Member-level pairs from verified migrations (FR-M1) | `training/export_pairs.py` → `training/data/{train,validation,test}.jsonl` + `manifest.json` | Done |
| Model wired in: units, parse check, compile check, fallback rate (FR-T6, FR-D2) | `transform/members.py`, `transform/model_transformer.py`, Code Transformation agent, MIGRATION.md, Gate 2 | Done (tested with stand-in models) |
| Training on Kaggle (FR-M2) | `training/train_codet5_kaggle.py`, `training/kaggle_run.py` → `models/codebridge-codet5p-220m` (not committed) | Done (78 minutes on one T4) |
| Held-out results (FR-M3) | `training/evaluate_model.py` → `workspace/eval/model-eval/summary.json`, `units.csv` | Done: 300/300 logistics units exact; 63 of 66 classes drafted by the model, all compile; `mvn test` passes |

**Why units, not classes.** The SRS asked for class-level pairs, but every DAO class (about 2,000
tokens) and 48 of 55 web classes are longer than CodeT5+ can read (1,024 tokens), and generating a
whole class on a CPU takes about a minute. Every rule is one method in, one method out, plus the class
header, so the model migrates units: the header (package, imports, annotations, fields; the prompt adds
the URL path of a servlet or Struts action, which lives in web.xml, and `jdbc` when a method opens a
connection) and each method that uses a legacy API (servlet, Struts, JAX-RS, `getConnection`). Other
methods are kept, as the rules keep them. The units are put back together (`members.assemble`); with a
perfect model this gives exactly the rules' classes (test `test_perfect_drafts_are_used_and_match_the_rules`).
Longest units in the generated projects: about 700 tokens (servlet `doGet`); limits 768 in, 896 out.

**Speed on the laptop CPU (4 threads).** Plain greedy decoding runs at about 23 tokens/s (beam search
4 at 11, int8 dynamic quantisation no faster, bf16 much slower), which would put a DAO class near a
minute. Most of a migrated unit is copied from its input, so the decoder proposes the tokens that
follow the 3 it just wrote in the input (or, failing that, earlier in its own output: repeated imports
and `@RequestParam(...)`), and the model checks them in one pass (72 ms for 16 tokens vs 39 ms for
one); the look-ahead adapts between 4 and 24 tokens. The output is token-for-token the same as greedy
decoding (checked against `model.generate` on the base model, and in `tests/test_model.py` on a tiny
model). Timed with the real network on banking seed 2 (medium, hard), choosing the rules' tokens as a
perfectly trained model would: the first version (input only, 16 tokens) took 14.7 s per DAO class,
2.2 s per service and 29.8 s per web class, 6.2 minutes for the project. Measured with the trained
model (below): median 2.8 s per unit, 13.2 s per class over three held-out projects, 12.3 s per class in
a full pipeline run.

**Checks on a draft.** Every unit must fit and end in time; the assembled class must parse and declare
a class with a new name not already used; then `mvn compile` runs on the migrated project and every
model-drafted class in an error (or all of them, if the errors are elsewhere) goes back to the rules'
version, up to 3 rounds. A retry after failed tests uses the rules only. MIGRATION.md and Gate 2 show
how many classes the model drafted, the fallback rate with reasons, and the compile check.

**Data.** Train = banking, insurance, telecom (telecom placed by the owner, gap 2c); validation =
healthcare; test = logistics. Difficulty cycles easy/moderate/hard and size small/medium/large with the
seed (gap 2g). Each class gives the original units plus one noisy variant: locals and parameters
renamed in the legacy class (then the rules run again, so the target stays exact; names the rules
match on, such as `request` and `out`, are kept) and source formatting changed. Checked: a hard project
with every class renamed, and its migration, both pass `mvn test`. Exact duplicates are dropped, and so
are validation/test pairs also in train.

`export_pairs.py --seeds 0-149 --verify` (42 minutes; all 150 migrated projects passed `mvn test`):

| Split | Domains | Projects | Pairs | DAO methods | Web methods | Headers (web/service/DAO) |
| --- | --- | --- | --- | --- | --- | --- |
| train | banking, insurance, telecom | 83 | 11,433 | 5,839 | 3,663 | 853 / 893 / 185 |
| validation | healthcare | 34 | 4,467 | 2,314 | 1,437 | 331 / 325 / 60 |
| test | logistics | 33 | 4,166 | 2,053 | 1,456 | 320 / 270 / 67 |

20,066 pairs in all (13,518 exact duplicates dropped: the same entity classes recur within a domain;
283 over the length limits; 82 validation and 85 test pairs also in train, dropped). Longest source
768 tokens, longest target 748. Levels are about a third each. Data is in `training/data/` (not
committed, about 46 MB); `manifest.json` lists every project, seed, level, size and pair count.

**Training (done 13 Dec).** `python training/kaggle_run.py all` uploads train + validation as a private
dataset (the logistics test set stays on the laptop), pushes a private GPU kernel, waits, and downloads
the model to `models/codebridge-codet5p-220m`; on a failure it fetches the kernel log (`log` step) into
`workspace/kaggle/output/log.txt`. `all --skip-upload` reuses the dataset. Settings: transformers 4.57.6
(the laptop's version), 3 epochs, learning rate 5e-5, 4 pairs per step and 4 accumulation steps (16 per
update, 2,145 updates), fp16, gradient checkpointing, one T4, best checkpoint by healthcare eval loss.
Result: 77.6 minutes; eval loss 0.017 after 250 updates, 0.0005 at the best checkpoint (1,750); the
kernel's own greedy check on 100 healthcare units: 93% exact. Saved as fp16 safetensors (446 MB) with
`train_log.json` and `run.json`. Two runs failed first: without phone verification Kaggle gives the
kernel no internet (no pip, no base model) and no GPU, and the script now says so; on two T4s torch's
DataParallel ran out of memory on the first, longest batch, so the script uses one GPU with gradient
checkpointing and keeps only the eval loss (not 800 × 896 × 32k logits).

**Held-out results (FR-M3).** `python training/evaluate_model.py --units 300 --projects 3` on logistics
(never seen in training), 4 CPU threads:

| | Plain greedy | Final decoder (placeholder rule, below) |
| --- | --- | --- |
| 300 random test units: exact match / parse | 93.7% / 94.7% | **100% / 100%** (CodeBLEU 1.0; disguised variants 100%) |
| Seconds per unit (median / mean) | 2.8 / 6.1 | **2.8 / 4.1** |
| 3 whole projects, 66 web/service/DAO classes: drafted, compiled, equal to the rules | not run to the end | **63 (95.5%)**; fallback 4.5%: 3 classes of the large project have a unit over 768 tokens |
| Seconds per class | — | **13.2** (12.1 small easy, 15.1 large moderate, 10.7 small hard) |
| `mvn test` on the 3 migrated projects | — | 3/3 pass |

Full pipeline, `cli.py migrate --maven --sandbox local` on logistics seed 40 (medium, moderate): the
model drafted 27/27 classes (124 units in 333 s, 12.3 s per class), compile check passed, 80/80
characterization tests, golden master 264/264 responses preserved, 575 s for the whole job.

Against the budgets: PR5 time (under 20 s per class) is met. PR3 (under 5 minutes per project with the
model) is met for small projects (2 to 3 minutes) but not for medium (5.5 minutes) or large (8.3
minutes). PR5 memory: the weights are 850 MB in fp32, but the process is about 1.6 GB, because
importing torch and transformers alone takes about 600 MB (peak 2.05 GB while loading). Dynamic int8
quantisation did not help (torch keeps the fp32 copy: 3 GB) and bf16 is slow on this CPU. The pipeline
now frees the model right after the transformation step, before Maven and the sandbox start their JVMs.
Times were taken on the 7.7 GB laptop with the Claude app open (about 0.6 to 0.8 GB free, some paging),
so they are upper bounds.

**The one weakness: counting placeholders.** Every miss of plain greedy decoding was in a DAO
`INSERT INTO t (c1, ..., cn) VALUES (?, ?, ...)`, a line copied unchanged from the source: on 13 to 24
columns the model lost count of the identical `?, ` tokens (3 units wrote too many, 16 never stopped
and hit the length limit, up to 60 s each). The compile check cannot see this (it is inside a string).
The decoder now enforces one `?` per column the model has just written: when a run passes n it is
closed with n, the rest of that line is copied from the source (`)");`) and the model goes on; a short
list in a finished draft is filled up (`placeholder_overrun`, `close_placeholders`, `fill_placeholders`;
counted in `repairs`, reported in `summary.json`). It fired on 19 of the 300 units. Closing with `)`
alone was not enough (96.7%): the model then guessed the end of the line wrongly.

**Evaluation on a small laptop.** `evaluate_model.py` writes each unit to `units.jsonl` at once and
`--resume` goes on from there; it reports the median time per unit (a unit that spans a sleep does not
skew it); `--work` puts the regenerated projects outside OneDrive; the model is freed before Maven runs.
Two runs were spoiled by sleep, battery saver and paging before these changes.

**What the checks catch (tried with real Maven).** A stand-in model that writes every unit back
unchanged: the 5 servlet classes did not compile and went back to the rules (2 rounds, 17 s); the DAO
and service drafts compiled, but without `@Repository`/`@Service` the Spring context fails, so `mvn
test` fails and the pipeline's retry runs the rules only. Parse check → syntax, compile check → types,
tests → wiring and behaviour.

**Also fixed in M4.** Local-mode sandbox runs left their JVMs running: on Windows `java` on the PATH is
Oracle's launcher, which starts the real JVM as a child, and only the launcher was stopped. The sandbox
now ends the whole process tree (`taskkill /T`, a process group elsewhere); test added. 8 leftover JVMs
from the M3 checks were stopped.

## 0a. M3 (Sandbox): what changed on 11 Dec 2026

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

## 0b. M2 (Analysis + harder variants): what changed on 11 Dec 2026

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

## 0c. M1 (Generator v1): what changed on 11 Dec 2026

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
python training/export_pairs.py --seeds 0-149 --verify   # model pairs -> training/data (needs training/requirements.txt)
python training/kaggle_run.py all [--skip-upload] | upload | train | status | log | download   # Kaggle training -> models/
python training/evaluate_model.py --units 300 --projects 3 [--resume] [--work <folder outside OneDrive>]   # FR-M3
python cli.py migrate workspace/real/daytrader7 --maven --sandbox docker   # real Java EE app (FR-T8)
python scripts/real_eval.py workspace/real/daytrader7 --labels codebridge/evaluation/labels/daytrader7_dead_code.csv --resolve   # FR-E6
python scripts/realism.py --seeds 0-59                 # FR-E4: KS distances, generated vs DayTrader
python scripts/ablation.py --seeds 0,11,12,40,41 --sandbox local   # FR-E2/E3 (hours); --rescan-security re-scans the saved stages
python scripts/gate_study.py prepare|status|report     # FR-E7 (reviewer sheet: codebridge/docs/gate_study.md)
python scripts/report_figures.py                       # FR-E8: CSV + charts -> workspace/results/report
```

`--maven` and the UI checkbox need JDK 17+ and Maven 3.9 on PATH. PMD, OSV-Scanner and Semgrep are optional (see README, "Optional tools"); without them the pipeline uses the offline CVE table and built-in checks. They are looked up in `~/tools` (`%USERPROFILE%\tools` on Windows) unless `CODEBRIDGE_TOOLS` points elsewhere. Everything else needs only Python.

Evaluation runtime: analysis alone takes about 1.5 s per project; `--pmd` adds about 5 s and `--scanners` about 10 s (each starts PMD, OSV-Scanner or Semgrep once per project). Scanner results do not depend on the level, so run `--scanners` once.

Demo script for the viva (about 10 minutes with the model, rehearsed without internet on 1 Jan 2027):

1. Generate seed 42, banking, small, moderate. Show a servlet, the pom.xml with old libraries, and the ground truth.
2. Run the analysis. Point out the no-callers baseline missing dead code that only dead code calls.
3. Start the migration with the tests and the sandbox `local`. At Gate 1, reject with "Why is DbUtil high risk? Please
   keep DepositDao.deleteAllLegacy" and show the answer in plan 2. Approve, and explain the pipeline while the model works.
4. At Gate 2, show a servlet → controller diff, CVEs dropping to 0, the open findings, the preserved responses and rules.
   Approve and download the zip.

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
| `codebridge/transform/rule_based.py` | Rules T1 to T13, legacy → Spring Boot (T12: DataSource into controllers that run JDBC; T13: interface-typed fields kept), and T25 (string-built SQL → PreparedStatement with bound parameters, run after the engine is chosen; `post_rules=False` for the model's pairs) |
| `codebridge/transform/shared_state.py` | Rule T26: static collections of a bean → injected `<Class>State` component (FR-T5) |
| `codebridge/transform/compact_model.py` | The model as 8-bit integers on disk (`model-int8.pt`, made by `training/compact_model.py`) |
| `codebridge/pipeline/feedback.py` | Reviewer comments: `keep ...`, risk explained, or "not understood" |
| `codebridge/evaluation/callgraph.py`, `scripts/callgraph_recall.py` | Call-graph recall against javap (FR-A11) |
| `codebridge/transform/members.py` | Class → header + methods (the model's units), `assemble()`, `canonical()` |
| `codebridge/transform/model_transformer.py` | Fine-tuned CodeT5+ from `models/` if present: unit drafts, copy look-ahead decoding, parse check, `compile_check()` |
| `codebridge/transform/real_code.py` | Real Java EE projects (FR-T8): `classify()`, rules T14-T24 (EJB, CDI, MDB, JNDI, timers, resources → Spring), support classes, `manual/`, `compile_quarantine()` |
| `codebridge/evaluation/labels/` | Hand labels for real projects (`daytrader7_dead_code.csv`) |
| `scripts/real_eval.py`, `realism.py`, `ablation.py`, `gate_study.py`, `report_figures.py` | FR-E6, FR-E4, FR-E2/E3, FR-E7, FR-E8 |
| `codebridge/docs/gate_study.md` | One-page sheet for the gate-study reviewers |
| `codebridge/generator/golden.py` | Golden-master seed and ordered HTTP cases with predicted responses (FR-G11) |
| `codebridge/sandbox/runner.py`, `docker/` | Builds and runs legacy (JDK 8 + Jetty 9.4) or migrated (JDK 17) app on seeded H2, in Docker or on the local JDK |
| `codebridge/sandbox/replay.py`, `routes.py`, `check.py` | Record legacy, map URLs, replay migrated, preservation rate |
| `codebridge/pipeline/graph.py` | LangGraph: JobState, 9 agents, 2 gates, retry loop, publish, SQLite checkpoints, job list |
| `app.py`, `cli.py` | UI and command line |
| `training/` | `export_pairs.py` (member-level pairs), `train_codet5_kaggle.py`, `kaggle_run.py`, `evaluate_model.py` |
| `SRS.md`, `handoff.md`, `CLAUDE.md` | At the repo root, next to `codebridge/` |

## 4. Known gaps and shortcuts

1. ~~Generated projects are 1,100 to 1,700 lines~~ Done in M1 (size knob).
2. ~~Only 3 domains~~ Done in M1 (5 domains).
2a. FR-G14 asks for JDK 8. The release check compiles with `--release 8` (Java 8 API) on JDK 17+, and tests run on the newer JVM. Since M3 the Docker sandbox builds and runs legacy projects on a real JDK 8 (all sandbox runs so far built and served correctly); `release_check.py` itself still uses the host JDK, which is faster for 50 projects.
2b. Same-domain projects are fairly similar (5-gram Jaccard about 0.5 on average; the 0.6 filter re-seeded 9 of 50 slots). The difficulty levels did not change this (hard dataset: mean 0.263, max 0.600, 9 re-seeded), because they add the same constructs to every project. More structural variety (different layering, other frameworks) is still open.
2c. ~~Telecom not placed in the model split~~ Decided in M4: train.
2d. Copy-paste detection is per class (5+ identical statements). Cross-class JDBC boilerplate is not labelled. Measured in M2: CPD across files has precision 0.446 (518 false alarms on 50 hard projects, mostly DAO boilerplate); same-file CPD is exact but misses short clones (recall 0.541). Explain both in the report.
2e. The PMD baseline uses stock rules with PMD's default thresholds. Its definitions differ from FR-A7 (GodClass uses WMC/ATFD/TCC metrics and never fires here; NcssCount counts statements, not lines), and no stock PMD rule covers string-built SQL. Report it as "an off-the-shelf tool on our ground truth", not as a tuned competitor.
2f. Rapid type analysis only sees `new X()`. Real code that creates objects through a DI container, `Class.forName` or factories will show live overrides as dead. The same goes for reflection with a target whose type is unknown (for example `Object`). Expect this in M5 and add entry-point configuration there.
2g. ~~Pair export levels~~ Decided in M4: all three levels mixed (and all three sizes).
3. ~~No golden-master HTTP tests~~ Done in M3. Left: cases are replayed in order on one seeded database, so a wrong write in the migrated app can also change later reads (the mismatch list then shows the first case that differs, which is the one to look at). Only status and body are compared, not headers. Error responses (5xx) compare by status only. Real projects (M5) have no generated cases: cases will need to come from the endpoint analysis plus recorded responses.
4. ~~OSV-Scanner and Semgrep are not wired in~~ Done in M2. Left: OSV-Scanner cannot resolve versions inherited from `spring-boot-starter-parent`, so the migrated project's 4 starters are listed as "not checked" rather than scanned (a resolved SBOM from Maven in the M3 sandbox would fix this). Semgrep runs 4 local rules (CWE-89, 209, 470, 396) offline; `CODEBRIDGE_SEMGREP_CONFIG=p/java` uses the registry pack but needs the network.
5. ~~The checkpointer is in memory~~ SQLite since M3. Left: the UI lists saved jobs per project only; the full job list (FR-O8) and gate timing (FR-O5) are M5. `langgraph-checkpoint-sqlite` is pinned to 3.1.3 because 3.2.0 pulls in `meteorjson`, a package first published on 9 Dec 2026; revisit once it has a track record.
6. The sandbox needs about 2 GB per container plus Docker Desktop's VM; on an 8 GB laptop, close other apps. Disk: Docker Desktop's disk image is about 4 GB and each release check leaves a Maven `target/` per project (about 9 MB each); drive C: filled up during M3, and removing the 125 `target/` folders in `workspace/` freed space. Delete old `workspace/` folders when space runs low; everything there can be regenerated. Jetty 9.4 and Jersey 1.x are end-of-life (fine for a legacy sandbox, never for the migrated code). The images fetch Jetty runner, H2 and Jersey from Maven Central when first built.
6a. The model is trained and matches the rules on held-out generated code (section 0), with the placeholder rule in the decoder. It learns the rules' output, so on generated code it can at best equal them; its value is on code the rules have not seen (M5) and in the rules-vs-model comparison (M6). Units over 768 tokens (some DAO methods of `large` projects) always fall back. The model is not committed (446 MB): retrain with `kaggle_run.py all` or copy `models/` by hand.
7. ~~The transformer only knows the generator's code shapes~~ M5 added rules T14-T24 for real Java EE code (DayTrader 7: 93 of 108 classes compile). Left: JSF beans, CDI interceptors and anything that does not compile go to `manual/`; the model is not used on real projects (trained on generated layouts only).
8. ~~String-built SQL is reported, not fixed~~ Done on 25 Dec (T25, FR-T4). Left: only values written as `'" + x + "'` are bound; a value concatenated without quotes (a number, a column name, SQL text) is left alone and still reported, and so is a `Statement` used more than once in its method.
9. After migration, `DbUtil.getConnection` becomes unused. Re-run dead-code analysis on the output.
10. ~~Gate timing is not recorded~~ Done in M5 (`reviews`, FR-O5).
11. One real application only (SCARF apps not downloaded) and no OpenRewrite baseline: owner's decision, reported as limits.
12. The DayTrader dead-code labels come from one annotator; a second team member should check `daytrader7_dead_code.csv`.
13. Spring Boot is pinned at 3.3.5; its dependency line carries 142 advisories on DayTrader. A newer line needs new downloads (owner's approval) and a re-run of the checks.

## 5. Milestones

| # | Dates | Deliverable | Done when |
| --- | --- | --- | --- |
| M0 | 10–12 Dec | Demo | Done |
| M1 | 13–26 Dec (built 11 Dec) | Generator v1 | 5 domains; size knob reaches 3,000+ lines; copy-paste smell; JDBC-in-servlet style; similarity check; `scripts/release_check.py` (mvn package + tests + lizard) passes on 50 projects |
| M2 | 27 Dec–9 Jan (built 11 Dec) | Analysis + harder variants | Difficulty levels (reflection, interfaces, rules split across methods, nested ifs); PMD baseline; OSV-Scanner + Semgrep wired in; scores on 50 projects per difficulty |
| M3 | 10–23 Jan (built 11 Dec) | Sandbox | Dockerfiles for legacy (JDK 8 + Jetty) and modern (JDK 17); golden-master record and replay; behaviour-preservation rate; SQLite checkpointer |
| M4 | 24 Jan–6 Feb (done 21 Dec) | Own model | Export 13k to 22k verified pairs; train CodeT5+ 220M on Kaggle; held-out-domain results; model wired in with parse + compile check; fallback rate reported |
| M5 | 7–20 Feb (done 21 Dec) | Full pipeline on real code | DayTrader 7 through the pipeline (SCARF apps not downloaded, owner's decision); rules T14-T24; gate timing; job list in UI |
| M6 | 21–27 Feb (built 21 Dec) | Experiments | Baselines (rules only, model only; OpenRewrite not downloaded), ablations, realism (KS), diversity (Jaccard), gate study with 10 reviewed migrations (30 Dec) |
| M7 | 28 Feb–10 Mar (drafted 21 Dec; owner's target 30 Dec) | Report and viva | Report chapters, charts from CSVs, slides, rehearsed demo |

Buffer: if M4 slips, skip the Qwen stretch model. If M5 slips, use one real app instead of three.

## 6. Decisions already made (do not reopen without a reason)

| Decision | Why |
| --- | --- |
| tree-sitter, not JavaParser/javalang | pip-installable, handles Java 1.4 to 21, works on broken code |
| CodeT5+ 220M as the main model | Encoder-decoder for code-to-code; trains on one free T4; runs on CPU in about 1 GB |
| Pairs from the verified rule-based transformer | Exact, unlimited and checked by compile + tests; noise added so the model generalises |
| Member-level units (header + legacy-API methods), not whole classes | Classes do not fit in 1,024 tokens and take a minute each on CPU; every rule is one method in, one out |
| Greedy decoding with copy look-ahead | Same output as greedy, far fewer forward passes on copy-heavy code; beam search was half the speed and int8/bf16 no faster on this CPU |
| transformers 4.57.6 pinned on the laptop and on Kaggle | A checkpoint saved by a newer major version may not load in the older one |
| The logistics test set is not uploaded to Kaggle | It is only used on the laptop, after training |
| A rejected or uncompilable draft falls back for the whole class | One clear count for the fallback rate; mixing model and rule units inside a class would hide which one failed |
| The decoder enforces one `?` per INSERT column | The model's only systematic error; it is a hard SQL invariant that neither the parse nor the compile check sees |
| Train on one T4 with gradient checkpointing | DataParallel on two T4s ran out of memory on the longest batch; one GPU took 78 minutes |
| Free the model after the transformation step | On an 8 GB laptop the model (1.6 GB with torch) and Maven's JVMs together swap; reloading costs about 10 s |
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
- Kaggle account for training (phone verification is needed to enable GPUs and internet in kernels). Create an API token in Kaggle Settings → API and save it as `%USERPROFILE%\.kaggle\access_token` (or the legacy `kaggle.json` in that folder); `training/kaggle_run.py` uses it. Dataset and kernel are private.
- No API keys are needed. Do not add any LLM API key to the project.

## 8. First week checklist

- [x] Create the GitHub repo in the provided account; commit this code as-is (github.com/kaligupta0631/Code-Bridge; M3 on branch `m3-sandbox`).
- [x] Run `pytest`, the UI, and one `--maven` migration on your laptop.
- [ ] Read `generate.py` top to bottom; it explains the marker trick.
- [x] M1: size knob, healthcare and telecom packs, copy-paste smell, JDBC-in-servlet, similarity check, release check.
- [x] M2: difficulty levels, analyses for them, PMD + CPD baseline, OSV-Scanner + Semgrep, scores on 50 projects per level.
- [x] M3: golden-master cases, Docker sandbox (JDK 8 + Jetty, JDK 17), record and replay, preservation rate, SQLite checkpoints.
- [x] Decide where telecom goes in the model split (gap 2c: train) and whether pair export mixes levels (gap 2g: mixed).
- [x] M4: pairs exported, model trained on Kaggle (`training/kaggle_run.py all`), held-out results with `training/evaluate_model.py`, full pipeline run with the model.
- [x] M5: DayTrader 7 through the pipeline (rules T14-T24, Docker tests on JDK 17), Java EE entry points, hand labels, gate timing, job list.
- [x] M6: realism, diversity, rules-only/model-only baselines and ablations, charts and CSVs, Experiments tab, gate-study pack.
- [x] Gate study: both gates of `study-01` to `study-10` decided by 9 reviewers, results in `workspace/results/gate_study.json` and the report, section 7.8.
- [ ] Report and slides: fill in names and roll numbers, accept or reject the reference suggestions, edit and submit.
