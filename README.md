# craftbook

Reusable agent skills for engineering work. Each skill is a self-contained folder: a `SKILL.md` entry point plus its own policies, standards, workflows, templates and references. No skill depends on another one being installed, and none assumes a particular company, stack or tracker.

**Status:** drafts, not yet exercised end to end. Skills are instructions, not an enforcement mechanism: nothing here locks files, enforces approvals or guarantees that an agent was launched.

## Skills

| Skill | What it does |
|---|---|
| [`artifex`](skills/artifex/SKILL.md) | A user-led engineering workflow for larger changes. One umbrella session coordinates six phases: research, development analysis (specs, a verification contract, handoffs), implementation, independent review, auto verification and manual verification, plus a bug track (D1) that reproduces, diagnoses and fixes a bug. Bundled scripts keep initiative state and route P3–P6 transitions. Human-facing documents are reviewed on whatever commentable surface the host offers and recorded as approved markdown. |
| [`benchmark-designer`](skills/benchmark-designer/SKILL.md) | Designs and runs a benchmark from one template: an approval contract (question, configurations, workloads, decision rule, validity, schedule) and an agent runbook that executes it. Works for any stack. |
| [`pr-review-pipeline`](skills/pr-review-pipeline/SKILL.md) | A verdict-first pull request review. It builds a commit-accurate diff, runs two or three specialist reviewers in parallel, sets severity from a risk assessment that also prices the fix, and writes a local review that separates what blocks the merge from what must be fixed before a feature is switched on. Works with any git host. On request it posts each finding under its anchor, votes, and watches the blocker threads in the background, re-reviewing on author updates for up to three rounds. |
| [`status-page`](skills/status-page/SKILL.md) | Sets up a remote status page for any session: a Claude Doc the user reads and comments on from a phone, plus a polling job that answers the comments. Works on its own, with or without another workflow. |

## Install

See [`INSTALL.md`](INSTALL.md) for Linux, macOS and Windows, Claude Code, Claude.ai, Codex CLI, Gemini CLI and other agents.

## How the pieces fit

`artifex` names tools by capability and binds each one in its `SKILL.md` ("Optional tools"). If a tool isn't installed, it falls back instead of failing.

| Capability | Default | Fallback |
|---|---|---|
| Benchmark designer | `benchmark-scenario`, if you have it installed | `benchmark-designer` from this repo |
| Handoff writer | A `handoff` skill, if available | Follow the same instructions directly: a self-contained document that references artifacts instead of copying them |
| PR reviewer | `pr-review-pipeline` from this repo | Review by hand: coverage against the approved specs, correctness, unjustified complexity and scope expansion |
| PR feedback handler | Any handler you have installed | `standards/pr-feedback.md` |
| Evidence collector (D1) | The environment's observability and debugging tools | Ask the user for the artifacts and note which were unavailable |
| Debug loop (D1) | `diagnosing-bugs`, if available | Steps 2 and 3 of `workflows/D1-bug-investigation.md` |
| Review surface for human-facing documents | Chosen per host by `artifex_state.py doc surface`: Claude Docs in Claude Code, the annotating file viewer in Codex desktop | Passage comments in chat on the markdown file |
| Phase sessions and optional native helpers | Whatever your environment provides | The umbrella prepares a brief and asks you to start the session |

## Local verification tools

Artifex verification distinguishes automatic agent runs, user-triggered agent runs, and runs requiring user interactions. Copy [`tools-catalog.example.md`](skills/artifex/references/tools-catalog.example.md) to `artifex-tools.local.md` at your implementation repo/worktree root (ignored here), or to `~/.agents/artifex-tools.local.md`, and edit it with your own tools and skills. An explicit catalog path takes precedence. Each contract selects tools and evidence per run and records actual readiness; catalog entries are only candidates. See [verification tools planning](skills/artifex/references/verification-tools.md).

## Layout

```
skills/
  artifex/
    SKILL.md              entry point
    policies/             what must be respected
    standards/            how artifacts and work are produced
    workflows/            one procedure per phase, plus D1 for bugs
    templates/            artifact starting points
    references/           state, orchestration, notifications, verification tools, status page
    scripts/              state store, P3–P6 router, notifications, tool catalog, token cost (+ tests)
    agents/               Codex subagent definitions (worker, reviewer, verifier)
    profiles/             Codex model profiles and their Claude Code equivalents
  benchmark-designer/
    SKILL.md
    templates/
    references/
  pr-review-pipeline/
    SKILL.md
    references/
    scripts/              findings aggregation and the blocker-thread watcher (+ tests)
  status-page/
    SKILL.md
    polling-rules.md      copied into the session folder and run by the poll
```

## Tests

Run both suites from the repository root:

```bash
(cd skills/artifex/scripts && python -m unittest discover)
python -m unittest discover -s skills/pr-review-pipeline/scripts
```

## Conventions

- A skill folder is self-contained. Scripts, templates and references live inside it and are referenced relative to it.
- Skills name other tools by capability and give a fallback. They don't hard-code personal paths, company names or tracker names.
- Codes a skill invents for tracking stay in notes. They don't go into code, commits, pull requests or tickets.
