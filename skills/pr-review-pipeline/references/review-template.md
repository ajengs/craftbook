# Review document template

Write the file in one pass to `<review-dir>/PR-<id>-<title-slug>-<YYYY-MM-DD>.md`.

## The one rule

**The result goes first.** A reader opens a PR review to answer two questions: can this merge, and what do I owe before it ships. Everything else is evidence. Nobody should have to reach the bottom to learn they can merge.

## Structure

```markdown
## PR review: {{PR_TITLE}}

PR [{{PR_ID}}]({{PR_URL}}) · Author **{{AUTHOR_NAME}}** · `{{SOURCE_BRANCH}}` → `{{TARGET_BRANCH}}` · {{DATETIME}}
Reviewed commit: `{{HEAD_SHA}}` · Scope: {{full, or incremental since `{{PREVIOUS_SHA}}`}} · {{REVIEWER_ROLE}}{{IF task:}} · Task [{{TASK_ID}}]({{TASK_URL}}){{END IF}}

> ## {{VERDICT_LABEL}} into `{{TARGET_BRANCH}}`
>
> {{ONE_LINE_STATE}}
> {{OUTCOME_LINE}}
>
> {{RATIONALE}}
>
> {{IF blocking IDs:}}**Before merge:** [C1] short reason · [H2] short reason{{END IF}}
> {{IF decision IDs:}}**Decisions needed:** [M3] the question in a few words{{END IF}}
> {{IF enablement IDs:}}**Before production enablement:** [M1] short reason · [M2] short reason{{END IF}}

{{IF the PR was split into areas, or anything wasn't covered: the coverage table}}

## What this PR does

{{PR_CHANGE_SUMMARY}}

<<< findings.md, verbatim: outcome line, findings index, findings grouped by blocks merge / decisions needed / verification gaps / non-blocking, metadata block >>>
```

Header fields:

- `PR_TITLE` is the PR's title as is, ticket prefix included: `PR review: [29W9Q9] fix: stop queue stats waiting on other tables' schema changes`.
- `PR_URL` is the PR's web link. With only a branch range and no PR, write `Branch range` in place of the PR link.
- `AUTHOR_NAME` is the PR author's display name.
- `REVIEWER_ROLE` is the user's place on the PR: `Required reviewer`, `Optional reviewer`, or `Not a reviewer`. GitHub has no optional reviewers: write `Requested reviewer` or `Not a reviewer`.
- The task is the PR's linked work item, or failing that the ticket ID in the title or branch name, with its tracker link. Leave the segment out when there is none. Don't guess a link you can't confirm.

`ONE_LINE_STATE` is one sentence: what changed since any previous review, and whether earlier findings are resolved. `OUTCOME_LINE` comes from the script. `RATIONALE` is two or three sentences citing finding IDs. The **Before production enablement** line lists switch-on prerequisites: non-blocking findings whose ask is a task outside the code (a runbook rule, a config or data check, monitoring). Leave it out when there are none. Never list a code fix there.

The coverage table has one row per area: `Area | Files | Covered`, where Covered is `Yes`, `Partly (what's missing)` or `No (why)`. Generated, vendored and lock files that were skipped get one row together.

Example opening:

> **💬 Approve with suggestions for merge into `main`.**
> All six earlier high-severity issues are fixed. No new critical or high findings.
> **3** test/verification gaps · **2** non-blocking · nothing blocking merge

## Finding format

The script renders every finding the same way, whatever its severity. Shown here so you know what the reviewers' fields turn into:

```markdown
### [H1] SQL-to-Redis transfer can lose a late request

**Anchor:** `XCortex/OrangeLogic.Services/Search/Indexing/Queue/RedisIndexingV2TransferSources.cs`, line 248
**Severity:** High | **Blocks merge:** Yes | **Ask type:** Code | **Cost to address:** Low

**Finding:** The transfer writes the page to Redis, then deletes every SQL row of those records added up to the time it read. A producer that enqueues the same record in between finds a pending row and inserts nothing, so the delete removes the row that stood for its request.

**Impact:** That edit isn't indexed until the record changes again. The window is narrow, but it runs in the at-rest flush every minute and in the migration copy.

**Ask:** Have producers bump the pending row's `DateAdded` instead of skipping, so the delete by date keeps it.

**Done when:** A test that enqueues between the Redis write and the SQL delete shows the request still queued, for both the at-rest flush and the migration copy.
```

What each part carries:

- **Title:** the defect in plain words, 60 characters at most. It says what goes wrong, not which method it's in.
- **Anchor:** the one place a reader should open first.
- **Severity:** from `references/severity.md`.
- **Blocks merge:** `Yes` (blocks-merge), `Conditional (<condition>)` (blocks-merge until a check clears it), `Until decided` (needs-decision), or `No`.
- **Ask type:** what kind of response is wanted: `Code`, `Test`, `Docs`, `Confirm` (a decision the author makes), `Check` (something to look at before deciding). Combine when it really is both: `Check / code if affected`.
- **Cost to address:** `Low`, `Medium` or `High`, from the `fix_cost` assessment.
- **Origin:** later rounds only: `New`, `Missed earlier`, `Caused by an earlier fix` or `Still open`.
- **Finding:** what is wrong and the mechanism. Two or three sentences.
- **Impact:** what happens in production, how often and to whom. One or two sentences.
- **Proof it was chosen:** decisions only. The written record that this behavior was picked on purpose, its date, and the date of the requirement it contradicts.
- **Ask:** the smallest change that removes the risk. Name a cheaper alternative only when it's a real option.
- **Also checked:** other places searched for the same problem, and which have it. The next round checks each of them.
- **Done when:** the observable condition that closes the finding, usually a test or a documented decision.

The six-question risk assessment behind each severity stays in `aggregated.json`, not in the document.

## Writing rules

- The findings body is final. Splice it in verbatim. No re-ranking, re-wording, severity edits or dropped entries.
- Findings are short: main points only. No history of how the code got here, no restated code, no narration of how it was found.
- State shared context once, in the summary, not inside findings.
- The summary answers four questions and stops. Don't walk the architecture.
- Write what is true and what to do, not how it was discovered.
- Code goes in backticks, in the summary, verdict and findings alike: types, methods, members, parameters, file names, config or parameter keys, and literal strings. Error numbers, product names and plain prose stay unformatted. Example: "6005 and 18401 via `IsServerUnavailableException`", "single-error `SqlException`s". A finding that comes back without them is fixed in its JSON and the script rerun, not edited in the document.
- Error codes, status codes and SqlStates get a short explanation in parentheses the first time each appears, in the summary, the verdict and every finding: "6005 (shutdown in progress)". Findings don't rely on each other's explanations, because each one is posted on its own.

## Verdict criteria

| Verdict | Criteria |
|---|---|
| ✅ **Approve** | No findings. |
| 💬 **Approve with suggestions** | Nothing blocks merge or needs a decision, but there are findings the author should act on or explicitly accept, verification gaps included. Severity doesn't move a PR out of this row: a high that doesn't block merge lands here too. |
| ⏳ **Wait for author** | At least one blocks-merge finding, conditional ones included, or at least one open decision. |
| ❌ **Reject** | A fundamental design flaw, a data-safety risk (loss or corruption possible), a required migration that is missing, or a violation of core architecture principles. |

The label follows the findings' action classes, not their severity, so it always matches the vote step 10 would cast: Approve ↔ Approved, Approve with suggestions ↔ Approved with suggestions, Wait for author ↔ Waiting for author. Reject has no row in the vote table: ask the user how to vote.

**Mergeable is not enablement-ready.** A change can be safe to merge while switch-on still needs prerequisites outside the code: a runbook, a config check, monitoring. The verdict lists them separately. A code defect is never one of them: judged as if live, it either blocks merge or is acceptable in production.

**Not yet enabled is not a discount.** Judge the PR at the state it will be in when live.
