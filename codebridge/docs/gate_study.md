# CodeBridge gate study: instructions for reviewers

Thank you for helping. CodeBridge migrates old Java EE projects to Spring Boot 3, and nothing is
published until a person approves it at two gates. In this study you are that person. We measure
how often a migration is approved the first time, and how long a review takes.

**What is recorded:** the name you type (initials are fine), your decision (approve or reject), your
comment, and the time between the gate appearing and your click. Nothing else is recorded.

## Before you start (the project owner does this)

The laptop runs the app (`streamlit run app.py`) and has jobs waiting at Gate 1, named `study-01` to
`study-16`. Review one job at a time, in any order. Plan for about 15 minutes per job, half of it waiting
for the agents; reviewers can take turns. `study-11` to `study-16` are for reviewers outside the project
team: the owner does not decide them.

## For each job

1. **Open the job.** In the sidebar, under **2. Migration jobs**, the study jobs are at the top of the
   **Job** list. Select a `study-NN` job that is *waiting at gate 1*, then click **Open job**. Go to the
   **Migration pipeline** tab: a blue box must say **study-NN is waiting for your review at gate 1**.
   Do not use *Start another migration job*. It creates a new job, and a review made there is not
   part of the study.
2. **Gate 1: the migration plan.** Check:
   - the classes to migrate and the target for each (for example, a DAO becomes a `@Repository`);
   - the **dead code to remove**: each method, with the reason it is thought to be unused. The
     **Analysis vs ground truth** tab shows dead code, smells and business rules if you want to check
     something.

   Type your name (without one, nothing is saved). **Approve** if the plan is right. If something on the
   list should not be removed,
   **Reject** with a comment such as `keep OrderService.legacyAudit`. The planner then makes a new plan
   that keeps it, and you review that plan.
3. **Wait** while the agents migrate, scan and test the code, and replay the app (about 7 minutes).
4. **Gate 2: the migrated code.** Scroll up to the blue box first: the page can open part-way down. Check:
   - the **diffs**: pick a file in the *Diff* list (lines starting with `-` were removed, `+` added);
   - **security**: dependency CVEs after the migration (and the change), and any code findings left open;
   - **tests**: business rules preserved, Maven test result, and the **golden master** (the old and
     new apps get the same HTTP requests; the rate is the share of identical answers);
   - the engine line: which classes the fine-tuned model drafted and which the rules wrote.

   Type your name again, then **Approve** to publish the migrated project, or **Reject** with a comment
   saying what is wrong (the job goes back to the planner).
5. A green box says **study-NN is finished**. Only then open the next job.

## Please

- Decide on the evidence shown. There is no right answer we are hoping for: a rejection with a good
  reason is as useful as an approval.
- Keep the timer honest. It starts when the gate appears and stops at your click. If you are
  interrupted while a gate is open, say so in the comment (for example `interrupted 5 min`).
- Leave the page open while the agents are running. If it was refreshed or closed by accident, open the same job
  again: it shows the progress, and the review when it is ready. It does not start twice.
- When you have finished your jobs, tell the project owner.

## For the project owner

```powershell
python scripts/gate_study.py prepare --count 16 --sandbox local
```
```powershell
python scripts/gate_study.py status
```
```powershell
python scripts/gate_study.py report --team <names of the project team, as typed>
```

`status` shows the decisions saved for each job: a finished job has at least 2. Decisions made on a study
project in any other job are listed as "not counted".

`report` writes `workspace/results/gate_study.csv` (one row per decision) and `gate_study.json`
(first-time approval rate overall and per gate, minutes per review, decisions per reviewer, comments). Decisions
of the project team and of independent reviewers are reported apart.
