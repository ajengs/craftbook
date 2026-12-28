# Severity assessment

Severity is a judgment about risk, not about how wrong the code looks. Every finding gets the same six questions. The answers go in the finding's `risk` object, a few words each. They are evidence for the severity and the ask, and they stay out of the rendered finding.

## The six questions

| Field | Question | Answer with |
|---|---|---|
| `conditions` | Under what conditions can the scenario occur? | The trigger: which path, which input, which timing or configuration |
| `likelihood` | How likely are those conditions in practice? | `common`, `occasional`, `rare` or `theoretical`, plus why ("runs every minute", "needs a manual override nobody sets") |
| `consequence` | How severe is the result when it happens? | What breaks: data lost or corrupted, a security gap, an outage, a wrong result, degraded performance, wasted work, misleading docs |
| `propagation` | How far does it spread? | One call or record, one feature or tenant, every tenant, or persisted and passed downstream |
| `recovery` | How easily does the system recover? | Self-heals, the next run fixes it, a manual step fixes it, it needs replay or data repair, or it can't be undone. Say whether anyone would notice |
| `fix_cost` | What does addressing it cost us? | The change size, the complexity it adds, the new failure modes it opens, and what we'd have to maintain from then on |

The first five set the **severity**. `fix_cost` sets the **ask** and the `cost_to_address` label, never the severity: an expensive fix doesn't make a risk smaller.

## From answers to severity

Start from the consequence, then move up or down with the others.

| Severity | Typical shape |
|---|---|
| **Critical** | Data lost or corrupted, a security gap or an outage, under common or occasional conditions, spreading past one record or hard to recover |
| **High** | A serious consequence under realistic conditions. Or data loss under rare but real conditions when it's silent or needs repair to undo |
| **Medium** | Wrong behavior that is contained or easy to recover from. Or a serious consequence that needs unlikely conditions |
| **Low** | Degraded performance, wasted or duplicate work that self-heals, a misleading log, docs that disagree with the code |
| **Info** | A note with no runtime consequence |

Adjustments:

- **Silent is worse.** A failure nobody notices recovers no better than one that can't be undone. Move it up one level when nothing (log, metric, error) would surface it.
- **Theoretical is not realistic.** If you can't name conditions that happen in a real deployment, it's medium at most.
- **Contained and self-healing moves it down.** A wrong result the next scheduled run corrects is low unless something acts on it first.
- **Off by default is not a discount.** Code that ships disabled gets switched on later, often by a config change with no second review. Judge it as it will be once it's on. Being off changes neither severity nor whether it blocks merge.
- **Not wired yet is not a discount.** "Nothing calls it yet", "there's only one instance today" and "the caller comes in a later PR" are the same discount as off by default. Judge each public member against every call order its contract allows (after dispose, twice, concurrently, from its own callback, during shutdown), not against today's callers.
- **Configuration varies.** "Works on the default configuration" is not "works". Consider the settings customers actually change.

## From cost to the ask

The ask has to be proportional to the risk. Compare `fix_cost` with what the risk would cost us if left alone.

- **Cheap fix, any real risk:** ask for the code fix.
- **Expensive fix, high risk:** still ask for the fix, and name the smallest version that removes the risk.
- **Expensive fix, contained risk:** ask for documentation, a guard, a log line or an explicit acceptance instead, and say why the full fix isn't worth owning.
- **A fix that opens a new failure mode** (a new lock, a retry loop, a second source of truth): name that failure mode in the ask. Don't trade a rare known bug for a new unknown one.
- **A fix that adds stored state, a table or queue, a background job or a processing step** is a design change. Its `cost_to_address` is `high`. Name the smallest alternative that removes the risk, so whoever decides sees both.

`cost_to_address` is `low` (a few lines, no new moving parts), `medium` (a real change or a new test harness, contained in one area) or `high` (a design change, new state, or something we'd have to operate).
