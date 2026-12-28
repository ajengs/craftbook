#!/usr/bin/env python3
"""Aggregate reviewer JSON into a ranked, deduplicated findings report.

Usage:
    python aggregate_findings.py <dir-of-reviewer-json> \
        [--json-out aggregated.json] [--md-out findings.md] [--posts-out posts.json]
        [--round N]

--posts-out writes one PR comment per finding: the rendered finding without its
Anchor line, plus the file and line to post it under.

--round N (default 1) is the review round. From round 2 on, every finding needs an
origin, the report says when earlier fixes caused most of the blockers, and
--posts-out puts all findings that don't hold up the merge in one PR-level comment.

Each *.json file in <dir> is one reviewer's response, matching the schema in
references/reviewer-prompts.md. Files may contain a bare JSON object or a
markdown ```json fence around one -- both are accepted, since agents fence
their output by habit.

The script does the mechanical work only: merge, rank, count, assign IDs,
render. Severity judgement stays with the model (references/severity.md),
which is why a weak impact or an incomplete risk assessment is reported as a
warning rather than silently downgraded.

Older reviewer output used description / blast_radius / suggestion; those are
read as finding / impact / ask so earlier rounds still aggregate.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import defaultdict
from pathlib import Path

SEVERITY_ORDER = ["critical", "high", "medium", "low", "info"]
SEVERITY_RANK = {s: i for i, s in enumerate(SEVERITY_ORDER)}
SEVERITY_LABEL = {
    "critical": "🔴 Critical",
    "high": "🟠 High",
    "medium": "🟡 Medium",
    "low": "🔵 Low",
    "info": "ℹ️ Info",
}
SEVERITY_NAME = {s: s.capitalize() for s in SEVERITY_ORDER}
ID_PREFIX = {"critical": "C", "high": "H", "medium": "M", "low": "L", "info": "I"}

# Findings are grouped by what the reader has to DO about them, not by severity.
# Severity says how bad; action class says when it lands on someone's plate — and
# that is the question a reader actually opens the document with. Two medium
# findings can be a production blocker and a missing test; grouping them as peers
# forces the reader to re-derive the distinction for every entry.
ACTION_ORDER = ["blocks-merge", "needs-decision", "verification", "non-blocking"]
ACTION_RANK = {a: i for i, a in enumerate(ACTION_ORDER)}
# Earlier rounds used these. "before-enablement" is gone because a feature being
# switched off changes neither severity nor whether a finding blocks merge.
ACTION_ALIASES = {"cleanup": "non-blocking", "before-enablement": "non-blocking"}
ACTION_HEADING = {
    "blocks-merge": "🚫 Blocks merge",
    "needs-decision": "❓ Decisions needed",
    "verification": "🧪 Verification gaps",
    "non-blocking": "💬 Non-blocking",
}
# Short phrases for the outcome line at the top of the document.
ACTION_PHRASE = {
    "blocks-merge": "blocking merge",
    "needs-decision": "needing a decision",
    "verification": "test/verification gaps",
    "non-blocking": "non-blocking",
}
FIELD_ALIASES = {"description": "finding", "blast_radius": "impact", "suggestion": "ask"}
RISK_FIELDS = ("conditions", "likelihood", "consequence", "propagation", "recovery", "fix_cost")
COST_LEVELS = ("low", "medium", "high")
# The work items: a reader acting on them needs to know when they are closed.
DONE_WHEN_CLASSES = {"blocks-merge", "needs-decision"}
# Classes that keep the PR from merging until someone acts.
HOLDS_MERGE = {"blocks-merge", "needs-decision"}
# Where a finding in a later round came from. A round whose blockers mostly come
# from earlier fixes says the approach is the problem, not the individual bugs.
ORIGIN_LABEL = {
    "new": "new",
    "missed": "missed earlier",
    "from-fix": "caused by an earlier fix",
    "still-open": "still open",
}
MIN_BLOCKERS_FOR_TREND = 2

# Phrases that signal an impact was written to satisfy the schema rather
# than to describe a real scenario.
VAGUE_PATTERNS = [
    r"\bcould cause\b",
    r"\bmay cause\b",
    r"\bmight\b",
    r"\bpotential(ly)? (issue|problem|impact)",
    r"\bunclear\b",
    r"\bpossibl[ey]\b",
    r"\bin theory\b",
    r"\btheoretical",
    r"\bsome (issues|problems)\b",
]
MIN_IMPACT_CHARS = 60

FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*\})\s*```", re.DOTALL)


# ---------------------------------------------------------------- loading


def parse_reviewer_json(raw: str):
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        pass
    match = FENCE_RE.search(raw)
    if match:
        return json.loads(match.group(1))
    # last resort: first balanced-looking object in the file
    start = raw.find("{")
    end = raw.rfind("}")
    if start != -1 and end > start:
        return json.loads(raw[start : end + 1])
    raise ValueError("no JSON object found")


def load_reviewer(path: Path) -> dict:
    data = parse_reviewer_json(path.read_text(encoding="utf-8").strip())
    if not isinstance(data, dict) or not isinstance(data.get("findings"), list):
        raise ValueError("expected a reviewer object with a findings array")
    for key in ("reviewer", "reviewer_summary"):
        if data.get(key) is not None and not isinstance(data[key], str):
            raise ValueError(f"{key} must be text")
    budget = data.get("budget_exceeded")
    if budget is not None and (
        not isinstance(budget, list) or any(not isinstance(area, str) for area in budget)
    ):
        raise ValueError("budget_exceeded must be an array of strings")
    text_fields = ("severity", "category", "title", "finding", "impact", "ask", "ask_type",
                   "done_when", "cost_to_address", "merge_condition", "file", "code_snippet",
                   "also_checked", "choice_evidence", "origin",
                   "action_class", "reviewer", *FIELD_ALIASES)
    for index, finding in enumerate(data["findings"], start=1):
        if not isinstance(finding, dict):
            raise ValueError(f"finding {index} must be an object")
        for key in text_fields:
            if finding.get(key) is not None and not isinstance(finding[key], str):
                raise ValueError(f"finding {index}: {key} must be text or null")
        if finding.get("line") is not None and type(finding["line"]) is not int:
            raise ValueError(f"finding {index}: line must be an integer or null")
        risk = finding.get("risk")
        if risk is not None and (
            not isinstance(risk, dict)
            or any(v is not None and not isinstance(v, str) for v in risk.values())
        ):
            raise ValueError(f"finding {index}: risk must be an object of text fields")
        normalize_fields(finding)
    return data


def normalize_fields(finding: dict) -> None:
    """Read the pre-risk schema's field names as the current ones."""
    for old, new in FIELD_ALIASES.items():
        value = finding.pop(old, None)
        if value and not finding.get(new):
            finding[new] = value


# ---------------------------------------------------------------- merging


def normalize_title(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (title or "").lower()).strip()


def normalize_file(path: str) -> str:
    return (path or "").replace("\\", "/").strip().lower()


def normalize_action_class(value: str | None) -> str:
    value = (value or "").strip().lower()
    return ACTION_ALIASES.get(value, value)


def dedupe(findings: list[dict]) -> tuple[list[dict], list[str]]:
    """Merge identical findings; return (merged, warnings)."""
    merged: dict[tuple, dict] = {}
    order: list[tuple] = []
    warnings: list[str] = []

    for finding in findings:
        key = (
            normalize_file(finding.get("file", "")),
            finding.get("line"),
            normalize_title(finding.get("title", "")),
        )
        existing = merged.get(key)
        if existing is None:
            finding["reviewers"] = [finding.get("reviewer", "unknown")]
            merged[key] = finding
            order.append(key)
            continue

        # Choose the severity and action class independently.
        keep, drop = existing, finding
        if SEVERITY_RANK.get(finding.get("severity"), 9) < SEVERITY_RANK.get(
            existing.get("severity"), 9
        ):
            keep, drop = finding, existing
            keep["reviewers"] = existing["reviewers"].copy()
            merged[key] = keep

        reviewer = drop.get("reviewer", "unknown")
        incoming_reviewer = finding.get("reviewer", "unknown")
        if incoming_reviewer not in keep["reviewers"]:
            keep["reviewers"].append(incoming_reviewer)
        classes = {
            action_class
            for item in (keep, drop)
            if (action_class := normalize_action_class(item.get("action_class"))) in ACTION_RANK
        }
        if classes:
            strictest = min(classes, key=ACTION_RANK.__getitem__)
            keep["action_class"] = strictest
            if len(classes) > 1:
                ordered = sorted(classes, key=ACTION_RANK.__getitem__)
                warnings.append(
                    f"'{keep.get('title') or '?'}' has conflicting action classes "
                    f"({', '.join(ordered)}). Kept {strictest}."
                )
        drop_desc = (drop.get("finding") or "").strip()
        if drop_desc and drop_desc not in (keep.get("finding") or ""):
            keep["finding"] = (
                (keep.get("finding") or "").rstrip()
                + f" *Also raised by {reviewer}:* {drop_desc}"
            )
        for field in ("impact", "ask", "ask_type", "done_when", "cost_to_address",
                      "merge_condition", "risk", "also_checked", "choice_evidence", "origin"):
            if not keep.get(field) and drop.get(field):
                keep[field] = drop[field]

    result = [merged[k] for k in order]

    # Different titles at the same location are often the same defect seen
    # through two lenses. Too risky to auto-merge; worth a human glance.
    by_location: dict[tuple, list[dict]] = defaultdict(list)
    for finding in result:
        by_location[
            (normalize_file(finding.get("file", "")), finding.get("line"))
        ].append(finding)
    for (file, line), group in by_location.items():
        if len(group) > 1 and file:
            titles = " | ".join(f.get("title") or "?" for f in group)
            warnings.append(
                f"Same location {file}:{line} has {len(group)} findings "
                f"with different titles — check for a duplicate: {titles}"
            )
    return result, warnings


def check_impact(findings: list[dict]) -> list[str]:
    warnings = []
    for finding in findings:
        if finding.get("severity") not in ("critical", "high"):
            continue
        impact = (finding.get("impact") or "").strip()
        title = finding.get("title", "?")
        if not impact:
            warnings.append(
                f"[{finding['severity']}] '{title}' has NO impact — "
                "downgrade it or write one."
            )
            continue
        if len(impact) < MIN_IMPACT_CHARS:
            warnings.append(
                f"[{finding['severity']}] '{title}' has a very short impact "
                f"({len(impact)} chars) — check it names a real scenario."
            )
        hits = [p for p in VAGUE_PATTERNS if re.search(p, impact, re.IGNORECASE)]
        if hits:
            warnings.append(
                f"[{finding['severity']}] '{title}' has a hedged impact "
                f"(matched {hits[0]!r}) — concrete or demote."
            )
    return warnings


def check_assessment(findings: list[dict]) -> list[str]:
    """Flag findings whose severity or ask isn't backed by the fields that justify it.

    Runs after action classes are applied, because done_when and merge_condition
    only matter for the classes a reader has to act on.
    """
    warnings = []
    for finding in findings:
        title = finding.get("title", "?")
        severity = finding.get("severity")
        if severity not in ("low", "info"):
            risk = finding.get("risk") if isinstance(finding.get("risk"), dict) else {}
            missing = [f for f in RISK_FIELDS if not (risk.get(f) or "").strip()]
            if missing:
                warnings.append(
                    f"[{severity}] '{title}' has no risk {', '.join(missing)} — "
                    "assess it (references/severity.md) before trusting the severity."
                )
        cost = (finding.get("cost_to_address") or "").strip().lower()
        if cost in COST_LEVELS:
            finding["cost_to_address"] = cost
        else:
            warnings.append(
                f"'{title}' has cost_to_address {cost or 'missing'!r} — use low, medium or high."
            )
            finding["cost_to_address"] = None
        if not (finding.get("ask") or "").strip():
            warnings.append(f"'{title}' has no ask.")
        if not (finding.get("ask_type") or "").strip():
            warnings.append(f"'{title}' has no ask_type.")
        action = finding.get("action_class")
        if action in DONE_WHEN_CLASSES and not (finding.get("done_when") or "").strip():
            warnings.append(f"'{title}' is {action} with no done_when — say what closes it.")
        if action == "blocks-merge" and not (finding.get("also_checked") or "").strip():
            warnings.append(
                f"'{title}' has no also_checked — say where else the same problem was looked for."
            )
        if action == "needs-decision" and not (finding.get("choice_evidence") or "").strip():
            warnings.append(
                f"'{title}' is needs-decision with no choice_evidence — without written proof "
                "that the behavior was chosen, class it as an ordinary finding."
            )
        if (finding.get("merge_condition") or "").strip() and action != "blocks-merge":
            warnings.append(
                f"'{title}' has a merge_condition but is {action} — a conditional merge "
                "blocker must be classed blocks-merge."
            )
    return warnings


def check_origins(findings: list[dict], round_number: int) -> list[str]:
    """Normalize origins; from round 2 on, every finding needs one."""
    warnings = []
    for finding in findings:
        origin = (finding.get("origin") or "").strip().lower()
        finding["origin"] = origin if origin in ORIGIN_LABEL else None
        if round_number > 1 and finding["origin"] is None:
            warnings.append(
                f"'{finding.get('title', '?')}' has origin {origin or 'missing'!r} — "
                f"use {', '.join(ORIGIN_LABEL)}."
            )
    return warnings


def fix_driven(findings: list[dict], round_number: int) -> tuple[int, int] | None:
    """(caused by fixes, all blockers) when earlier fixes caused most of the blockers."""
    if round_number < 2:
        return None
    blockers = [f for f in findings if f.get("action_class") == "blocks-merge"]
    caused = sum(1 for f in blockers if f.get("origin") == "from-fix")
    if len(blockers) >= MIN_BLOCKERS_FOR_TREND and caused * 2 > len(blockers):
        return caused, len(blockers)
    return None


def default_action_class(finding: dict) -> str:
    """Fallback when the caller did not classify a finding.

    Deliberately crude — the real call needs merge context (is this a stacked
    draft PR? is the feature flag-gated?) that only the orchestrating agent has.
    This exists so an unclassified finding lands somewhere sane instead of being
    dropped, and the warning tells the caller to classify it properly.
    """
    severity = finding.get("severity")
    category = (finding.get("category") or "").lower()
    if severity in ("critical", "high"):
        return "blocks-merge"
    if "test" in category or "coverage" in category:
        return "verification"
    return "non-blocking"


def apply_action_classes(findings: list[dict]) -> list[str]:
    warnings = []
    for finding in findings:
        raw = normalize_action_class(finding.get("action_class"))
        if raw in ACTION_RANK:
            finding["action_class"] = raw
            continue
        guess = default_action_class(finding)
        finding["action_class"] = guess
        finding["action_class_inferred"] = True
        warnings.append(
            f"'{finding.get('title', '?')}' had no valid action_class "
            f"(got {raw or 'nothing'!r}) — guessed {guess!r}. Classify it "
            "explicitly: the grouping is what makes the document actionable."
        )
    return warnings


def sort_findings(findings: list[dict]) -> list[dict]:
    return sorted(
        findings,
        key=lambda f: (
            ACTION_RANK.get(f.get("action_class"), 9),
            SEVERITY_RANK.get(f.get("severity"), 9),
            normalize_file(f.get("file", "")),
            f.get("line") if isinstance(f.get("line"), int) else 10**9,
        ),
    )


def assign_ids(findings: list[dict]) -> None:
    counters: dict[str, int] = defaultdict(int)
    for finding in findings:
        severity = finding.get("severity", "info")
        counters[severity] += 1
        finding["display_id"] = f"{ID_PREFIX.get(severity, 'X')}{counters[severity]}"


# ---------------------------------------------------------------- rendering


def blocks_merge_label(finding: dict) -> str:
    if finding.get("action_class") == "needs-decision":
        return "Until decided"
    if finding.get("action_class") != "blocks-merge":
        return "No"
    condition = (finding.get("merge_condition") or "").strip()
    return f"Conditional ({condition})" if condition else "Yes"


def anchor(finding: dict) -> str:
    file = (finding.get("file") or "?").replace("\\", "/")
    line = finding.get("line")
    return f"`{file}`, line {line}" if line is not None else f"`{file}`"


def render_finding(finding: dict, with_anchor: bool = True) -> str:
    fid = finding["display_id"]
    title = finding.get("title", "(untitled)")
    cost = finding.get("cost_to_address")
    meta = " | ".join([
        f"**Severity:** {SEVERITY_NAME[finding.get('severity', 'info')]}",
        f"**Blocks merge:** {blocks_merge_label(finding)}",
        f"**Ask type:** {(finding.get('ask_type') or '?').strip()}",
        f"**Cost to address:** {cost.capitalize() if cost else '?'}",
        *([f"**Origin:** {ORIGIN_LABEL[finding['origin']].capitalize()}"] if finding.get("origin") else []),
    ])
    # On the PR the comment sits on the anchor itself, so repeating it is noise.
    head = [f"**Anchor:** {anchor(finding)}  "] if with_anchor else []
    parts = [f"### [{fid}] {title}", "", *head, meta]
    for label, field in (("Finding", "finding"), ("Impact", "impact"),
                         ("Proof it was chosen", "choice_evidence"), ("Ask", "ask"),
                         ("Also checked", "also_checked"), ("Done when", "done_when")):
        value = (finding.get(field) or "").strip()
        if value:
            parts += ["", f"**{label}:** {value}"]
    return "\n".join(parts)


def render_posts(findings: list[dict], round_number: int = 1) -> list[dict]:
    grouped = [f for f in findings if f.get("action_class") not in HOLDS_MERGE] if round_number > 1 else []
    single = [f for f in findings if f not in grouped]
    posts = [
        {
            "id": f["display_id"],
            "title": f.get("title", "(untitled)"),
            "file": (f.get("file") or "").replace("\\", "/") or None,
            "line": f.get("line"),
            "blocks_merge": f.get("action_class") in HOLDS_MERGE,
            "body": render_finding(f, with_anchor=False),
        }
        for f in single
    ]
    if grouped:
        title = f"Round {round_number}: findings that don't block the merge"
        posts.append({
            "id": ", ".join(f["display_id"] for f in grouped),
            "title": title,
            "file": None,
            "line": None,
            "blocks_merge": False,
            "body": "\n\n---\n\n".join([f"## {title}", *(render_finding(f) for f in grouped)]),
        })
    return posts


def render_index(findings: list[dict]) -> str:
    rows = ["| ID | Finding | Severity | Blocks merge | Ask type |", "|---|---|---|---|---|"]
    for finding in findings:
        title = (finding.get("title") or "(untitled)").replace("|", "\\|")
        rows.append(
            f"| {finding['display_id']} | {title} | {SEVERITY_NAME[finding.get('severity', 'info')]} "
            f"| {blocks_merge_label(finding)} | {(finding.get('ask_type') or '?').strip()} |"
        )
    return "\n".join(rows)


def render_outcome(findings: list[dict], incomplete: bool = False) -> str:
    """The one-line answer, for the top of the document.

    A reader opens a review to learn whether they can merge and what they owe
    before shipping. Making them read the findings to reconstruct that is the
    single biggest cost in a long review, so it is stated first and the rest of
    the document becomes supporting evidence.
    """
    by_class = defaultdict(list)
    for finding in findings:
        by_class[finding["action_class"]].append(finding)

    clauses = []
    for action in ACTION_ORDER:
        group = by_class.get(action)
        if group:
            clauses.append(f"**{len(group)}** {ACTION_PHRASE[action]}")
    if not clauses:
        return "Review incomplete · no findings in usable reviewer outputs" if incomplete else "No findings."
    if incomplete:
        clauses.insert(0, "Review incomplete")
    elif not any(by_class.get(action) for action in HOLDS_MERGE):
        clauses.append("nothing blocking merge")
    return " · ".join(clauses)


def render(findings: list[dict], summaries: list[tuple], budgets: list[tuple],
           skipped_reviewers: dict[str, str] | None = None, round_number: int = 1) -> str:
    counts = {s: 0 for s in SEVERITY_ORDER}
    for finding in findings:
        severity = finding.get("severity", "info")
        if severity in counts:
            counts[severity] += 1

    out: list[str] = [render_outcome(findings, incomplete=bool(skipped_reviewers)), ""]

    trend = fix_driven(findings, round_number)
    if trend:
        out.append(f"> ⚠️ **Earlier fixes caused {trend[0]} of the {trend[1]} blockers in this round.** "
                   "Decide whether to keep patching or change the approach before another round.")
        out.append("")

    if skipped_reviewers:
        out.append("> ⚠️ **Missing reviewer coverage**")
        for name, error in skipped_reviewers.items():
            out.append(f"> - `{name}` · {error}")
        out.append("")

    if budgets:
        # A coverage gap qualifies the outcome above, so it belongs with it
        # rather than buried in the appendix.
        out.append("> ⚠️ **Not fully checked** (reviewer tool budget exhausted):")
        for name, areas in budgets:
            out.append(f"> {name}: {', '.join(areas)}")
        out.append("")

    if findings:
        # The index lets a reader see every finding's weight before reading any.
        out.append("## Findings\n")
        out.append(render_index(findings))
        out.append("")

    for action in ACTION_ORDER:
        group = [f for f in findings if f.get("action_class") == action]
        if not group:
            continue
        out.append(f"## {ACTION_HEADING[action]}\n")
        out.append("\n\n---\n\n".join(render_finding(f) for f in group))
        out.append("")

    # Reference material last: useful for auditing the review, not for acting on it.
    out.append("---\n")
    out.append("<details>\n<summary>Review metadata</summary>\n")
    out.append("| Severity | Count |")
    out.append("|---|---|")
    for severity in SEVERITY_ORDER:
        out.append(f"| {SEVERITY_LABEL[severity]} | {counts[severity]} |")
    out.append("")
    if summaries:
        for name, summary in summaries:
            out.append(f"- *{name}*: {summary}")
        out.append("")
    out.append("</details>")

    return "\n".join(out).rstrip() + "\n"


# ---------------------------------------------------------------- main


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input_dir", help="Directory of reviewer *.json files")
    parser.add_argument("--json-out", help="Where to write aggregated.json")
    parser.add_argument("--md-out", help="Where to write the rendered findings body")
    parser.add_argument("--posts-out", help="Where to write one PR comment per finding")
    parser.add_argument("--round", type=int, default=1, help="Review round, 1 for the first review")
    args = parser.parse_args()
    if args.round < 1:
        parser.error("--round must be 1 or more")

    input_dir = Path(args.input_dir).resolve()
    output_paths = {Path(path).resolve() for path in (args.json_out, args.md_out, args.posts_out)
                    if path}
    files = sorted(input_dir.glob("*.json"))
    files = [f for f in files if f.name != "aggregated.json" and f not in output_paths]
    if not files:
        print(f"No reviewer JSON found in {input_dir}", file=sys.stderr)
        return 1

    all_findings: list[dict] = []
    summaries: list[tuple] = []
    budgets: list[tuple] = []
    reviewers: list[str] = []
    skipped_reviewers: dict[str, str] = {}
    # Observations a reviewer chose not to raise; kept so the orchestrator's dismissed pass
    # and the archived round can still see them.
    dismissed: list[tuple[str, list]] = []

    for path in files:
        try:
            data = load_reviewer(path)
        except (OSError, ValueError) as exc:
            skipped_reviewers[path.name] = str(exc)
            print(f"WARNING: skipping {path.name}: {exc}", file=sys.stderr)
            continue
        reviewer = data.get("reviewer") or path.stem
        reviewers.append(reviewer)
        if data.get("reviewer_summary"):
            summaries.append((reviewer, data["reviewer_summary"]))
        if data.get("budget_exceeded"):
            budgets.append((reviewer, data["budget_exceeded"]))
        if isinstance(data.get("dismissed"), list) and data["dismissed"]:
            dismissed.append((reviewer, data["dismissed"]))
        for finding in data["findings"]:
            finding["reviewer"] = finding.get("reviewer") or reviewer
            severity = (finding.get("severity") or "info").lower()
            finding["severity"] = severity if severity in SEVERITY_RANK else "info"
            all_findings.append(finding)

    if not reviewers:
        print(f"No usable reviewer JSON found in {input_dir}", file=sys.stderr)
        return 1

    merged, dup_warnings = dedupe(all_findings)
    impact_warnings = check_impact(merged)
    class_warnings = apply_action_classes(merged)
    assessment_warnings = check_assessment(merged) + check_origins(merged, args.round)
    merged = sort_findings(merged)
    assign_ids(merged)

    body = render(merged, summaries, budgets, skipped_reviewers, args.round)

    if args.md_out:
        Path(args.md_out).write_text(body, encoding="utf-8")
    else:
        print(body)
    if args.posts_out:
        Path(args.posts_out).write_text(
            json.dumps(render_posts(merged, args.round), indent=2, ensure_ascii=False), encoding="utf-8"
        )

    counts = {s: sum(1 for f in merged if f["severity"] == s) for s in SEVERITY_ORDER}
    action_counts = {
        a: sum(1 for f in merged if f["action_class"] == a) for a in ACTION_ORDER
    }
    trend = fix_driven(merged, args.round)
    payload = {
        "round": args.round,
        "origin_counts": {o: sum(1 for f in merged if f["origin"] == o) for o in ORIGIN_LABEL},
        "blockers_mostly_from_fixes": trend is not None,
        "reviewers": reviewers,
        "skipped_reviewers": skipped_reviewers,
        "reviewer_summaries": dict(summaries),
        "budget_exceeded": dict(budgets),
        "dismissed": dict(dismissed),
        "counts": counts,
        "action_counts": action_counts,
        "outcome_line": render_outcome(merged, incomplete=bool(skipped_reviewers)),
        "total_raw": len(all_findings),
        "total_after_dedupe": len(merged),
        "findings": merged,
        "warnings": impact_warnings + class_warnings + assessment_warnings + dup_warnings,
    }
    if args.json_out:
        Path(args.json_out).write_text(
            json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8"
        )

    print(
        f"\n{len(all_findings)} raw findings -> {len(merged)} after dedupe  "
        + "  ".join(f"{s}={counts[s]}" for s in SEVERITY_ORDER)
        + "\n"
        + "  ".join(f"{a}={action_counts[a]}" for a in ACTION_ORDER),
        file=sys.stderr,
    )
    for warning in impact_warnings + class_warnings + assessment_warnings + dup_warnings:
        print(f"WARNING: {warning}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
