---
name: pr-review-pipeline
description: Verdict-first pull request review that says what blocks the merge, judged as if the feature is live, and what has to be in place before it is switched on. Builds a commit-accurate diff, runs two or three specialist reviewers in parallel, sets each finding's severity from a risk assessment (conditions, likelihood, consequence, propagation, recovery, cost to fix), and writes a local review document with a suggested verdict. Use when the user names a PR by id or URL, or a branch range, and wants to know "can I merge this", "what would block this PR", or "review this PR before I approve". Works with any git host, standalone or as Artifex's P4 reviewer. Writes a local file; posts findings and votes on the PR only when the user asks, then watches the blocker threads and re-reviews until no blocker is left.
---

# PR review pipeline

Two or three specialist reviewers read the same diff in parallel, or one set per area when the PR is large. You merge their findings, calibrate severity, and write one review that leads with the verdict. What makes this better than "just review the PR":

1. **A correct diff.** Most bad automated reviews reviewed the wrong bytes. Step 2 prevents that.
2. **Severity that survives contact with reality.** Every finding answers the same six risk questions (`references/severity.md`), and the ask is priced against what the fix would cost us to own. An ungrounded "high" trains the author to ignore the review.
3. **Findings grouped by what the reader must do**, not by who found them or how bad they are.
4. **A decision, not a transcript.** The review answers "can I merge" and "what do I owe before it ships", and keeps the rest as evidence.

**Scope:** this writes a local review file and reports to the user. It posts to the PR only when the user asks (step 10), and then runs the later rounds on its own. Under Artifex (P4) it never posts or watches: the umbrella owns PR threads and review rounds.

## Setup

- **Target:** a PR id or URL, or two branch names or a commit range. If none was given, ask. Don't guess.
- **Review folder:** the user's choice. Default `~/pr-reviews/` (`%USERPROFILE%\pr-reviews` on Windows). Never write review files inside the project folder.
- **Project notes:** if the repo has review notes (`.review/notes.md`) or conventions in `AGENTS.md` or `CLAUDE.md`, take the parts that matter for review and pass them to the reviewers as PROJECT NOTES. Otherwise leave the section out.
- **Ticket context (always gather it):** the PR description is the author's summary of what they think they did, never the scope. Read the ticket the PR is for (step 1): its description, requirements, scope, acceptance criteria, and the parent and sibling tickets that say what this piece must and must not do. Add any specs the user or a caller gives (an Artifex umbrella passes approved specs). This goes to every reviewer as TICKET CONTEXT; where it disagrees with the PR description, the ticket wins and the gap is a finding. If no ticket can be found or read, say so in the verdict's coverage line: the review then rests on the author's own account.
- **Requirements:** the ticket's acceptance criteria plus any specs given. They go to the logic reviewers, who report each as covered, partly covered or not covered, and raise a finding for any not covered.
- **Previous review (optional):** the path of an earlier review of this PR. If given, later rounds review only what changed since it (see step 2).
- Track the steps below with a todo list (step 10 only when the user asks to post).

## 1. PR source

Get these however the environment offers them (a CLI, an MCP, an API, or the user pasting them): **title, description, source branch, target branch, changed file paths, the PR's link and author, and whether the user is a required or optional reviewer on it**. Then the ticket: the linked work item, or failing one the ticket ID from the title or branch name, read from its tracker (description, requirements, scope, acceptance criteria, parent and child tickets). The review header shows all of these (`references/review-template.md`). If a field is missing, ask or derive it from git. With no PR service at all, take a branch range and use the newest commit messages as the description. From here on it is plain git.

## 2. Build a commit-accurate diff

**Never diff branch against branch.** `git diff target..source` includes the inverse of every commit that landed on the target after the source diverged, so it reports the author as having deleted code they never touched. Reviewers then spend their budget on phantom regressions.

1. Sync the source branch without touching the working tree: fetch it into a local ref (`git fetch origin <source>:<source>` if it is missing or stale). Don't check out or merge, because the user may have work in progress.
2. List the PR's commits: `git log <target>..origin/<source> --oneline`.
3. **One commit:** diff it against its own parent (`git diff <hash>^..<hash>`). **Several:** find the merge base (`git merge-base origin/<source> <target>`) and diff from it (`git diff <base>..origin/<source>`).
4. **Sanity-check** the diff's scope against the commit messages and description. "Updated 6 call sites" with 50 changed hunks means the range is wrong: re-derive it before going on.
5. Never truncate the diff. If it's too long for one reviewer, split it (step 3, Large PRs).

**Incremental rounds.** If a previous review is given, read the commit it reviewed (the "Reviewed commit" line). If that commit is an ancestor of the current source head (`git merge-base --is-ancestor <reviewed> origin/<source>`), diff only `<reviewed>..origin/<source>`, embed only the files that diff touches, and give the reviewers the previous review's blocks-merge and needs-decision findings to verify. If it isn't an ancestor (the branch was rebased or force-pushed), fall back to the full diff and say so. Either way, record the head commit you reviewed.

## 3. Build the context

- **Large PRs.** Count the implementation files (paths without "test" or "spec"). If there are more than 10, or the diff is over about 20,000 characters, split the review by area:
  1. Leave out generated, vendored and lock files, and list them as skipped.
  2. Group the other files, tests included, by what they do together: one flow, one component, one migration. Keep each area's diff under about 20,000 characters. Split a bigger area by sub-flow, and a single bigger file by hunks.
  3. Order the areas by risk: anything that writes, moves or deletes data first, then concurrency, public contracts and the rest.
  4. If there are more than 6 areas, tell the user how many and ask whether to cover all of them or only some. Under Artifex, or when nobody can answer, cover all of them.
  5. Add one more area for the connections: the contracts, shared state and call order between the areas, with the diffs of just those files.

  Record each area and whether it was covered for the coverage table. An area nobody reviewed is a coverage gap, never an implied pass.
- **Files.** Embed each changed implementation file whole if it is 150 lines or fewer. Otherwise embed only the changed hunks plus about 40 lines either side, prefixed `[TRUNCATED: diff-relevant sections only. Full file: <path>]`.
- **Tests.** For each implementation file, find tests by naming convention: test or spec files and folders that mention the class or module name. Embed what matches, plus any test files already in the PR. Implementation files with no test go into MISSING_TESTS. Tests go to the tests reviewer only.

## 4. Run the reviewers

Read `references/reviewer-prompts.md`. The shared preamble carries the risk assessment from `references/severity.md` in short form, so the reviewers don't need the file. Assemble each prompt as shared preamble plus one lens, and send them **in one message** so they run concurrently. For a large PR, each area gets its own `logic-reviewer` and `test-reviewer`, named `logic-reviewer-<area>` and so on, with only that area's diff, files and requirements. The connections area gets a `logic-reviewer` only. The `config-reviewer` runs once, on the configuration, registration and migration files. Run at most 6 reviewers at a time, highest-risk areas first.

You may add PR-specific pointers to a lens, but they name **where to look, never what to find**. Ask open questions ("check whether anything depends on this line's log level, and whether the description intends that") rather than ones that presume the defect ("what would silently go quiet?"). Keep your own theory of the failure mechanism out of PROJECT NOTES too: a reviewer handed a hypothesis tends to return it confirmed.

Pointers are never the scope. A list handed to a reviewer reads as the whole job, so build pointers from more than the PR description's "where to look" section: the ticket's requirements and acceptance criteria, the promises in the changed public contract's doc comments (timeouts, limits, "does nothing when", "at most"), and call orders the contract allows that the PR doesn't use yet (after dispose, twice, concurrently, during shutdown). End every pointer list with "these are starting points, not the boundary".

| Reviewer | When | Tool calls |
|---|---|---|
| `logic-reviewer`: correctness, design, performance | Always | 8 |
| `test-reviewer`: test coverage | Always | 8 |
| `config-reviewer`: configuration and wiring drift | Only if the diff touches configuration, dependency registration, public contracts or migrations | 15 |

Each returns one JSON block. If one returns prose or malformed JSON, re-prompt that reviewer once for the block instead of discarding its work.

**If you can't start sub agents** (the environment doesn't allow it, or you are already running as one), run the lenses yourself one after another. Give each its own tool budget, produce its own JSON block, and keep them separate, then continue at step 5.

## 5. Summarize what the PR does

Write the PR summary: four or five sentences grounded in the diff and commit messages, no speculation. Answer exactly four questions: what does it enable, what changed since the previous review (which earlier findings are resolved), is it safe to merge, and what still blocks production enablement. Don't narrate the architecture. A detail earns a sentence only if it was previously wrong. State shared context that recurs ("the flag is off by default") here, once. The reviewers were told not to repeat it per finding.

## 6. Aggregate and rank

**Dismissed pass, done by you, first.** Read every reviewer's `dismissed` array, and any defect a reviewer mentions only in prose outside its JSON. Re-judge each as if the feature is live and fully wired. A dismissal that rests on "nothing calls it yet", "only one instance today", "the caller comes later" or "off by default" is not a reason: turn it into a finding with the reviewer's details. Keep the others dismissed and list them in the coverage notes.

**Intent pass, done by you.** Read each finding's `impact` against the ticket context and the PR description. If the impact is an effect the description states as its goal or an accepted trade-off (a quieter log, a dropped alert it set out to drop, a behavior it says changes), drop the finding. Keep it only if the goal itself is wrong, and then rewrite it as a design finding about the goal. A rewording of the PR's own promise is not a risk. A finding that the code contradicts a given requirement always stays: the description can't overrule a requirement.

**Severity pass, done by you.** Read `references/severity.md`. For every finding, check its `risk` answers against the code and set the severity they support. Reviewers see one lens; you see the merge context, so likelihood and propagation are often yours to correct. Downgrade a critical or high whose `impact` is empty, hedged ("could cause issues") or purely theoretical. **Do not downgrade because the feature is off by default or flag-gated.** Code ships disabled to be switched on later, often by a config change with no second review. Judge each finding at the severity it carries once enabled. Being off changes neither the severity nor whether it blocks merge. The same goes for code with no caller yet: judge it against the callers its contract allows, not the ones in this PR.

**Decision pass, done by you, when requirements were given.** A finding that says the code contradicts a requirement stays a finding unless both are true: the behavior does no harm on its own (ignoring the requirement, it loses no work or data, breaks nothing that works today and doesn't fail in production), and `choice_evidence` names something written that shows this exact behavior was chosen. Open the evidence and check it. A passing test doesn't count. When both hold, class it `needs-decision`, add the requirement's date to `choice_evidence`, and make the ask the question: change the requirement or change the code. Proof that someone chose it isn't approval, and a choice older than the requirement may have been overruled by it.

**Same-problem pass, done by you.** Every blocks-merge finding needs `also_checked`. If the reviewer left it empty or ran out of budget, do the search yourself. Merge findings that are the same problem in different places into one.

**Origin pass, done by you, from round 2 on.** Set `origin` on every finding. Check the history of the lines at fault (`git blame`, `git log -L`), don't guess:

| Origin | Means |
|---|---|
| `new` | The code changed since the last review, for a reason other than answering a finding |
| `missed` | The code was already there when an earlier round reviewed it |
| `from-fix` | A change made to answer an earlier finding introduced it |
| `still-open` | An earlier finding that isn't resolved |

**Ask pass, done by you.** Check each ask against its `fix_cost`. If the fix costs more to own than the risk it removes, rewrite the ask toward docs, a guard or an explicit acceptance, and set `ask_type` and `cost_to_address` to match. Every blocks-merge finding needs a `done_when`.

**Action class, done by you.** Add `action_class` to every finding. It depends on merge context the reviewers never saw: whether this is a stacked draft, what the target feeds, what ships next.

| Class | Means |
|---|---|
| `blocks-merge` | Cannot merge until fixed. If it blocks only until a check clears it ("if deployed configs are affected"), also set `merge_condition` to that condition: it renders as `Blocks merge: Conditional` |
| `needs-decision` | The code contradicts a requirement, harmlessly and on purpose (Decision pass). Holds the merge until someone decides, but isn't counted as a defect |
| `verification` | A test or coverage gap: nothing is known broken, but nothing proves it isn't |
| `non-blocking` | Doesn't block merge: fix as agreed, or at the author's discretion |

**Blocks merge is decided as if the feature is live.** A flag never turns a blocker into a non-blocker: a code defect is either a blocker or acceptable in production, so there is no "merge now, fix before switch-on" for code.

**Then run the script**, which does dedup, ranking, counting, IDs and rendering deterministically:

```bash
# save each reviewer's JSON block as <reviewer-name>.json in a temp dir first
python scripts/aggregate_findings.py <temp-dir> --json-out <temp-dir>/aggregated.json --md-out <temp-dir>/findings.md --posts-out <temp-dir>/posts.json --round <n>
```

From round 2 on, the script says when earlier fixes caused most of the round's blockers (`blockers_mostly_from_fixes`). Then the problem is probably the approach, not the individual bugs. Say so in the verdict, and give the options: keep patching, use a simpler design, or cut the part that keeps breaking.

Read its warnings (missing risk answers, a missing ask, `done_when`, `also_checked`, `choice_evidence` or `origin`, an invalid `cost_to_address`), fix the JSON and rerun. For duplicate findings with conflicting action classes, the script keeps the strictest class and reports the conflict for you to resolve. Every finding needs an exact line number. If a reviewer returned `null`, find the line in the pre-loaded content.

The script exits with an error if zero reviewer files are usable. If only some are usable, it preserves their findings and marks the outcome as incomplete in both reports. Recover the missing reviewer output if possible. If the coverage gap remains, identify the affected reviewer and scope in the verdict and the handoff.

**Keep the raw reviewer JSON.** Copy the temp folder's reviewer files to `<review-dir>/<review-file-name-without-extension>.reviewers/`, so a later check can measure which reviewer found what. Copy `aggregated.json` and `posts.json` there too: the next round reads the findings from them.

## 7. Decide the verdict

Pick one of the four verdicts using the criteria in `references/review-template.md`. Produce: the label with the **target branch named in it**, a one-line state sentence (what changed since any previous review), a two or three sentence rationale citing finding IDs, and **separate ID lists**: what blocks the merge, the decisions needed, and the switch-on prerequisites. A switch-on prerequisite is a non-blocking finding whose ask is a task outside the code that must be done before the feature is turned on: a runbook rule, a check of existing configuration or data, monitoring, a migration run. Pick them yourself from the findings; none when the PR turns the feature on by default. Never list a code fix there. Keeping those apart is most of the verdict's value. A verdict must never rest on "the flag is off". Base any merge recommendation on the coverage actually obtained.

## 8. Write the document

Write it yourself from `references/review-template.md`, in one pass, to `<review-dir>/PR-<id>-<title-slug>-<YYYY-MM-DD>.md` (title lowercased, spaces to hyphens, special characters stripped, 40 characters at most). If the user has a writing-style guide, apply it to the verdict, summary and rationale only. **Put the verdict block at the top**, above the summary. **Splice `findings.md` in verbatim**: don't re-rank, re-word, re-severity or drop findings. Every finding renders as Anchor, a Severity / Blocks merge / Ask type / Cost to address line, then Finding, Impact, Ask and Done when. If a finding reads long, fix its JSON and rerun the script rather than editing the document.

## 9. Report back

In chat, result first: the verdict, the outcome line from the script, the review file path, and one line for each `blocks-merge` finding, each decision needed and each switch-on prerequisite. Mention any coverage gap (a reviewer's `budget_exceeded`, an area that wasn't covered). Don't preview the other findings: they are in the file.

## 10. Post and watch (only when the user asks)

The user asking to post the review is the go-ahead for round 1. Later rounds post on their own.

**Post.** For each entry in `posts.json`, post `body` as is under its anchor: a line comment on `file` at `line`, on the new version of the file. A finding with no line becomes a PR-level comment. From round 2 on, `posts.json` holds one PR-level comment with everything that doesn't hold up the merge; post it as one comment, so only blockers and decisions open new threads. Don't post the summary, the verdict or the review document. Record the thread id of each finding with `blocks_merge: true`, decisions included (on GitHub, the comment id; `kind: "issue"` for a PR-level comment).

**Vote** under the user's own account (the authenticated CLI or MCP identity), from the findings, not the verdict label:

| Findings | Azure DevOps vote | GitHub review |
|---|---|---|
| Any blocks-merge, conditional included, or any needs-decision | Waiting for author | Request changes |
| Only non-blocking ones | Approved with suggestions | Approve |
| None | Approved | Approve |

GitHub has no "with suggestions" vote, and refuses a review on your own PR: say so rather than working around it.

Below, "blockers" includes open decisions.

**No blockers:** stop after the vote. **Blockers:** write `<review-dir>/<review-file-name-without-extension>.watch.json` (schema in `scripts/watch_pr.py`) with the host, the PR, `round: 1`, `max_rounds: 3` and the blocker threads. Then:

```bash
python scripts/watch_pr.py sync --state <watch.json>
python scripts/watch_pr.py poll --state <watch.json> --interval 3600   # as a background command
```

Run `poll` with `run_in_background` (or the environment's equivalent background command that notifies on exit). It checks hourly by default (the user can set another interval), stays silent, and exits only with something to act on, so the session wakes once per actionable event. Don't use a scheduled prompt, a cron job or a polling agent: those wake the session on every check. The watch ends with the session; to resume one, rerun `poll` (never `sync` first, which would mark missed replies as seen).

**On wake,** read the JSON line:

- `author_update`: the PR author replied on or changed the status of a blocker thread. If there are no new commits and no reply argues a finding is resolved ("will do", a question), answer any question, `sync`, and poll again: it doesn't count as a round. Otherwise run the next round:
  1. Review incrementally against the previous review (step 2, Incremental rounds), with the author's replies on each blocker thread as input. A reply can resolve a finding by explanation.
  2. Reply on each blocker thread: "Verified fixed in `<sha>`." or what is still missing, in one or two sentences. Leave thread status to the author.
  3. Post new findings as in Post, with no go-ahead needed, and update the vote by the same table.
  4. Write that round's review document (step 8) and increment `round`.
  5. No blockers left: the vote is now Approve, or Approve with suggestions while non-blocking threads are still open. Stop watching and report.
  6. Earlier fixes caused most of this round's blockers: stop watching and ask the user whether to keep patching or change the approach. Resume the watch only on their answer.
  7. Blockers left and `round` below `max_rounds`: update the blocker threads (drop verified ones, add new blockers), `sync`, and poll again.
  8. Blockers left after round 3: stop watching and escalate to the user with the open blockers, their threads and what the author said. The vote stays Waiting for author.
- `pr_closed`: stop and tell the user the PR was merged or closed.
- `no_activity`: no author update within `--max-wait` (seven days by default). Tell the user and ask whether to keep watching.
- `fetch_failed`: tell the user the error. Don't restart the watch until it's fixed.

Report only these wakes, round results and the final vote. A check that found nothing is never reported.
