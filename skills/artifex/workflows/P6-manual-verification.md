# P6 — Manual verification

**Codex execution:** The umbrella creates a separate top-level phase chat under the initiative's one-time creation/coordination authorization. This phase is not a native subagent. Finalize all writes, then report the result path through the cross-session channel in `references/orchestration.md`, Result delivery. If creation or coordination was declined, the user launches the router's `manual_session` handoff and relays its result path. Other hosts keep their existing isolated-worker mechanism.

**Entry:** Passing review **and** user-approved verification contract, reconciled to the latest approved specs. For a bug, the diagnosis replaces the contract and the handoff, and a manual reproduction is its manual scenario (`workflows/D1-bug-investigation.md`, Verification). P5 has finished or is not applicable. **Owner:** Verification agent; user signs off closure.

**Applicability:** only when the contract marks scenarios **manual agent run** (`manual_agent`) or **manual user run** (`manual_user`), functional, benchmark or both. If it has none, P6 is not applicable and sign-off follows P5.

**Start:** only on the user's explicit trigger: the user asks the umbrella to start P6. It runs as an isolated phase worker working from the manual scenarios in the verification handoff, and the approved specs and contract.

**Codes:** internal codes stay in notes. Keep them out of test names, code, commits, the PR and ticket (`policies/core.md`).

Before execution, check the per-run tools and evidence plan against the current environment (`references/verification-tools.md`). Record actual readiness and any gap; do not install, enable, or substitute a collector silently. Preserve required evidence or report the scenario blocked/inconclusive. Update the report with planned versus used tools, artifacts collected/missing, their purposes and any deviations.

**Long waits and bulky output:** as in P5 (`workflows/P5-verification.md`, Long waits and bulky output): one stage per run, ending at any hold expected to last more than about 10 minutes with a ledger and a `stage end:` result; a new run resumes from the latest ledger; bulky output goes to files in the `evidence_dir`; shorter waits run as background commands that notify on completion. A user interaction that takes longer than a few minutes (a cookie renewal, a sign-in, a manual step on the site) is such a hold.

1. Check that the reviewed changeset and contract/spec revisions align. If not, stop and reconcile affected approvals.
2. Execute **the manual agent and manual user scenarios**. For manual agent runs, the agent performs all operations and evidence collection after the trigger. For manual user runs, prepare the environment and collectors, relay the specified interaction through the umbrella, and wait for the user's actual action/observation before resuming; if it will take longer than a few minutes, relay it in the `stage end:` result and end the run, and the next run resumes with the observation the umbrella passes on. A trigger or silence is not a user observation; incomplete interactions cannot pass. Execute with the same care as P5: raw output and derived calculations kept separate, workloads and pass conditions never altered to make a run pass, tests committed only once the umbrella confirms that no implementation worker is active on the PR's branch, and any push reported to the umbrella. A benchmark marked manual runs through the benchmark designer's Run mode (`SKILL.md`, Optional tools), which refuses to run unless the contract is approved as local markdown. Its session adds the harness it needs.
3. Add the results to the milestone's **same verification report**; create it here if P5 was not applicable (`SKILL.md`, Documents). **Notify the umbrella when results are in** by writing the result file to the given `result_path` (`references/orchestration.md`), with the outcome of every manual scenario, and report the finalized path as `references/orchestration.md`, Result delivery describes.
4. Derive `pass`, `fail`, or `inconclusive` **from the contract**, not confidence or prose. Treat `tradeoffs.md` as in P5: it never relaxes a pass condition, and behavior outside a row's boundary is a finding.
5. On `fail`, route as in P5: defects to P3, design/spec issues to P2, invalid research assumptions to P1, major findings to a bug investigation (D1), through the umbrella; unclear cases to user triage.
6. On `pass`, with P5 also passed or not applicable, mark **ready for acceptance** and request **explicit user sign-off**. Only the umbrella may record `closed` after that approval.

**Output:** The verification report extended with the manual scenarios' results and a verdict, with their evidence excerpts in the report (`standards/evidence.md`, Evidence in one file).

**Exit:** User signs off closure. **Deployment, merging and backports are outside this six-phase skill** unless separately authorized and defined; successful verification does not authorize them.
