#!/usr/bin/env python3
"""Deterministic router for the Artifex P3-P6 loop.

The umbrella calls this script instead of deciding routine transitions itself.
Codex dispatches create_session actions; other hosts retain native spawn actions.
Every input is an event appended to <milestone folder>/run.jsonl, and the
router state is a fold over that log: no hidden memory, replayable, testable.

Commands (each takes --dir <milestone folder>):
    init      start the log for a milestone
    handoff   record an implementation or verification handoff
    result    validate an agent's result file, record it, route
    event     record a start, poll, failed run, resume, context, completion,
              dependency, P6 trigger or close
    next      print the next actions
    runs      list runs and umbrella sessions with ids and time windows
    status    print the router's status block

Every command except status/runs prints JSON: {"checkpoints": [...], "actions": [...]}.
The umbrella posts checkpoints whose "post" is true, carries out each action
literally and handles "halted" itself. A spawn action is recorded as
dispatched when printed (unless --dry-run) and stays unconfirmed until the
umbrella records `event started --run-id <id>`; until then every call prints
it again, so a spawn that never happened can't leave the router waiting on a
run that doesn't exist. If a spawn fails, record `event run-failed`.

See references/orchestration.md for the result file and the transition table.
"""

from __future__ import annotations

import argparse
import copy
import fnmatch
import hashlib
import json
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from artifex_host import detect_host

REVIEW_CAP = 3
CYCLE_CAPS = {"initial": REVIEW_CAP, "p5_rework": 1, "incremental": 1}
P5_REWORK_CAP = 2
RETRIES = 1
DEFAULT_CODE_PATTERNS = [r"\b(?:SPEC|VER|REP)-\d+\b"]
DEFAULT_DOC_PATTERNS = ["*.md", "*.markdown", "*.rst", "*.txt", "*.adoc", "docs/*", "doc/*"]

PHASES = {
    "P3": {"name": "implementation", "agent": "artifex_worker", "workflow": "workflows/P3-implementation.md"},
    "P4": {"name": "review", "agent": "artifex_reviewer", "workflow": "workflows/P4-review.md"},
    "P5": {"name": "auto verification", "agent": "artifex_verifier", "workflow": "workflows/P5-verification.md"},
    "P6": {"name": "manual verification", "agent": None, "workflow": "workflows/P6-manual-verification.md"},
}
_VERIFY_STATUSES = {"completed", "changes_requested", "inconclusive", "needs_decision", "blocked"}
STATUSES = {
    "P3": {"completed", "needs_decision", "blocked"},
    "P4": set(_VERIFY_STATUSES),
    "P5": set(_VERIFY_STATUSES),
    "P6": set(_VERIFY_STATUSES),
}
ROUTES = {"P3", "P2", "P1", "D1"}
OUTCOMES = {"pass", "fail", "inconclusive", "invalid"}
ORIGINS = {"initial", "p4", "p5", "ci", "threads", "resume"}
ORIGIN_LABELS = {"initial": "", "p4": "review rework", "p5": "P5 rework", "ci": "CI fix",
                 "threads": "PR feedback", "resume": "resumed"}
HANDOFF_FIELDS = {"implementation": ("branch", "workdir", "target"), "verification": ()}
LIST_FIELDS = ("depends_on", "auto", "manual", "auto_agent", "manual_agent", "manual_user", "p3_evidence")
PLACEHOLDERS = {"", "tbd", "todo", "pending", "unknown", "?"}
# Printed with every P5/P6 spawn so the worker sees it whatever prompt the umbrella builds: a worker resumed
# after a long hold rewrites its whole history into the prompt cache, so a hold ends the run instead.
LONG_WAIT_RULE = (
    "One stage per run. Before any hold expected to last more than about 10 minutes (a dump copy, a user step "
    "such as a cookie or sign-in, a long build, an IP block timeout), write <evidence_dir>/ledger.md with what is "
    "done, what is next, the exact resume point and what ends the hold, then write a blocked result whose summary "
    "starts with 'stage end:' and names the ledger, and end the run; do not wait in it. At start, continue from "
    "the latest ledger an earlier run of this phase left under evidence/ for the same head and handoff revision. "
    "Write bulky output (load-test, SOS/clrstack, dump-copy logs, raw request logs, browser page text) to files "
    "in the evidence directory and read only summaries or targeted greps; take screenshots only as evidence. "
    "Run shorter transfers and builds as background commands that notify on completion; no polling or sleep "
    "loops. Details: workflows/P5-verification.md, Long waits and bulky output.")
CI_OUTCOMES = ("passing", "failing", "pending", "none")
SHA_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")


class FlowError(Exception):
    """Input the router refuses to record."""


class GitError(Exception):
    pass


# --------------------------------------------------------------------------
# State and transitions (pure)
# --------------------------------------------------------------------------

def new_state() -> dict:
    return {
        "milestone": None, "ticket": None,
        "code_patterns": list(DEFAULT_CODE_PATTERNS), "doc_patterns": list(DEFAULT_DOC_PATTERNS),
        "handoffs": {}, "deps_met": [],
        # "equivalent" holds the heads whose code matches the last code push:
        # docs-only pushes, rebases and clean merges join it, so they carry an
        # earlier review or P5 pass forward instead of forcing a rerun.
        "pr": {"url": None, "head": None, "code_head": None, "equivalent": [], "heads": []},
        "review": {"mode": "initial", "cap": CYCLE_CAPS["initial"], "rounds": 0, "total": 0,
                   "open": True, "passed_head": None, "last_reviewed_head": None, "last_review": [],
                   "evidence_checked": None},
        "p5": {"passed_head": None, "reworks": 0, "rework_cap": P5_REWORK_CAP},
        "p6": {"triggered": False, "passed_head": None},
        "requests": {}, "active": {}, "seq": {},
        "handled_threads": [], "pushes": [], "ci": "unknown",
        "halt": [], "closed": False, "umbrella_sessions": [],
    }


def checkpoint(kind: str, message: str, post: bool = True, **extra) -> dict:
    return {"kind": kind, "post": post, "message": message, **extra}


def halt(state: dict, kind: str, message: str, **extra) -> dict:
    state["halt"].append({"kind": kind, "message": message, **extra})
    return checkpoint(kind, message, post=True, halted=True, **extra)


def request(state: dict, phase: str, origin: str, inputs=(), threads=(), attempts: int = 0) -> None:
    req = state["requests"].setdefault(phase, {"origins": [], "inputs": [], "threads": [], "attempts": 0})
    if origin not in req["origins"]:
        req["origins"].append(origin)
    for item in inputs:
        if item not in req["inputs"]:
            req["inputs"].append(item)
    for item in threads:
        if item not in req["threads"]:
            req["threads"].append(item)
    req["attempts"] = max(req["attempts"], attempts)


def start_cycle(state: dict, mode: str) -> None:
    review = state["review"]
    review.update(mode=mode, cap=CYCLE_CAPS[mode], rounds=0, open=True)


def is_current(state: dict, head) -> bool:
    return head is not None and head in state["pr"]["equivalent"]


def is_placeholder(value) -> bool:
    if isinstance(value, list):
        return False
    text = str(value or "").strip()
    return text.lower() in PLACEHOLDERS or (text.startswith("<") and text.endswith(">"))


def impl_fields(state: dict) -> dict:
    """The implementation handoff's frontmatter, with placeholders filled from `event context`."""
    impl = state["handoffs"].get("implementation")
    if impl is None:
        return {}
    fields = dict(impl["fields"])
    for key, value in impl.get("context", {}).items():
        if is_placeholder(fields.get(key)):
            fields[key] = value
    return fields


def open_fields(state: dict) -> list:
    fields = impl_fields(state)
    return [f for f in HANDOFF_FIELDS["implementation"] if is_placeholder(fields.get(f))]


def record_push(state: dict, head: str, push: dict) -> None:
    pr = state["pr"]
    pr["head"] = head
    if head not in pr["heads"]:
        pr["heads"].append(head)
    if push["class"] in ("initial", "code", "tests"):
        pr["code_head"] = head
        pr["equivalent"] = [head]
    elif head not in pr["equivalent"]:
        pr["equivalent"].append(head)
    if push["class"] != "none":
        state["pushes"].append(dict(push, to=head))
        if state["ci"] != "none":
            state["ci"] = "unknown"


def review_settled(state: dict) -> bool:
    return not state["review"]["open"] and is_current(state, state["review"]["passed_head"])


def scenario_groups(fields: dict) -> dict:
    """Adapt replayed fields without dropping historical phase assignments or validating old logs."""
    return {
        "auto_agent": list(fields.get("auto_agent") or fields.get("auto", [])),
        "manual_agent": list(fields.get("manual_agent", [])),
        "manual_user": list(fields.get("manual_user") or fields.get("manual", [])),
    }


def validate_verification_fields(fields: dict) -> None:
    """Validate new handoff ingress without changing historical event replay."""
    unknown = sorted(set(fields) - set(LIST_FIELDS))
    if unknown:
        raise FlowError("unknown verification handoff field(s): " + ", ".join(unknown))
    categories = ("auto_agent", "manual_agent", "manual_user")
    new_format = any(k in fields for k in categories)
    if new_format and ({"auto", "manual"} & set(fields)):
        raise FlowError("use either legacy auto/manual fields or all three new category fields; do not mix formats")
    required = categories if new_format else ("auto", "manual")
    missing = [k for k in required if k not in fields]
    if missing:
        raise FlowError("verification handoff frontmatter lacks " + ", ".join(missing))
    for key in (*categories, "auto", "manual", "p3_evidence"):
        if key not in fields:
            continue
        values = fields[key]
        if not isinstance(values, list) or any(not isinstance(v, str) or is_placeholder(v) for v in values):
            raise FlowError(f"{key} must be a list of concrete scenario IDs, or []")
    ids = [sid for group in scenario_groups(fields).values() for sid in group]
    if len(ids) != len(set(ids)):
        raise FlowError("each verification scenario must belong to exactly one run category")
    outside = sorted(set(fields.get("p3_evidence", [])) - set(scenario_groups(fields)["auto_agent"]))
    if outside:
        raise FlowError("p3_evidence may only name auto_agent scenarios: " + ", ".join(outside))


def phase_scenarios(fields: dict, phase: str) -> list:
    """P5 runs only the auto scenarios that P3's own red and green runs don't already settle."""
    groups = scenario_groups(fields)
    if phase == "P5":
        settled_by_p3 = set(fields.get("p3_evidence", []))
        return [sid for sid in groups["auto_agent"] if sid not in settled_by_p3]
    return groups["manual_agent"] + groups["manual_user"]


def after_review(state: dict, from_pass: bool) -> list:
    if not review_settled(state):
        return []
    ver = state["handoffs"].get("verification")
    if ver is None:
        if from_pass:
            return [checkpoint("awaiting_verification_handoff",
                               "Review passed; P5 waits for the verification handoff", post=False)]
        return []
    fields = ver["fields"]
    if fields.get("p3_evidence") and state["review"].get("evidence_checked") != ver["sha256"]:
        # Skipping P5 for these scenarios rests on P4 having checked P3's red and green runs,
        # and a review that never saw this handoff revision hasn't.
        start_cycle(state, "incremental")
        request(state, "P4", "evidence")
        return [checkpoint("evidence_review", "The verification handoff leaves auto scenarios to P3's red and green "
                           "runs, which the passing review didn't check; one more review round", post=False)]
    if phase_scenarios(fields, "P5"):
        return []
    if phase_scenarios(fields, "P6"):
        return [checkpoint("p6_applies", "No auto scenarios; P6 manual verification applies on the user's trigger")]
    message = ("Review passed and P3's red and green runs settle every auto scenario; needs the user's sign-off"
               if fields.get("p3_evidence")
               else "Review passed and the contract has no scenarios to run; needs the user's sign-off")
    return [checkpoint("ready_for_acceptance", message)]


def on_init(state, ev):
    if state["milestone"] is not None:
        raise FlowError("milestone already initialized")
    state.update(milestone=ev["milestone"], ticket=ev["ticket"])
    state["code_patterns"] = DEFAULT_CODE_PATTERNS + list(ev.get("code_patterns", []))
    state["doc_patterns"] = DEFAULT_DOC_PATTERNS + list(ev.get("doc_patterns", []))
    if ev.get("umbrella_session"):
        state["umbrella_sessions"].append(ev["umbrella_session"])
    return [checkpoint("initialized", f"Router started for {ev['milestone']}", post=False)]


def on_umbrella(state, ev):
    # Each event's timestamp in run.jsonl marks where this session's
    # transcript takes over, which is what per-transition token slicing needs.
    session = ev["session"]
    if state["umbrella_sessions"] and state["umbrella_sessions"][-1] == session:
        return [checkpoint("umbrella_unchanged", f"Umbrella session {session} already recorded", post=False)]
    state["umbrella_sessions"].append(session)
    return [checkpoint("umbrella_session", f"Umbrella session {session} recorded", post=False)]


def on_handoff(state, ev):
    kind = ev["kind"]
    previous = state["handoffs"].get(kind)
    context = previous.get("context", {}) if previous else {}
    state["handoffs"][kind] = {"path": ev["path"], "sha256": ev["sha256"], "fields": ev["fields"],
                               "context": context}
    out = []
    if previous is None:
        out.append(checkpoint("handoff_recorded", f"{kind} handoff recorded: {ev['path']}", post=False))
    elif previous["sha256"] != ev["sha256"]:
        out.append(checkpoint("handoff_modified", f"{kind} handoff changed: {ev['path']}", post=False))
    if kind == "implementation" and previous is None and state["pr"]["url"] is None:
        request(state, "P3", "initial")
        out.append(checkpoint(
            "compact_umbrella", "Good point to compact the umbrella: what P1 and P2 settled is now in the artifacts, "
            "state.json and run.jsonl. Tell the user this is a good time to compact; the session can't compact itself"))
    if kind == "implementation":
        out.extend(_target_ahead(state, ev.get("target_ahead")))
    if kind == "implementation" and open_fields(state):
        left = open_fields(state)
        out.append(checkpoint("handoff_open", f"The implementation handoff leaves {', '.join(left)} open; "
                              "ask the user, then record `event context`", open=left))
    if kind == "verification" and previous is not None and previous["sha256"] != ev["sha256"]:
        # The passes ran against the old contract: new or changed scenarios must run before acceptance.
        state["p6"]["triggered"] = False
        state["requests"].pop("P6", None)
        reset = [p for p in ("p5", "p6") if state[p]["passed_head"]]
        for p in reset:
            state[p]["passed_head"] = None
        if reset:
            out.append(checkpoint("verification_reset",
                                  f"The verification handoff changed; {' and '.join(p.upper() for p in reset)} "
                                  "must pass again", post=False))
    if kind == "verification":
        out.extend(after_review(state, from_pass=False))
    return out


def _target_ahead(state, ahead) -> list:
    if not ahead:
        return []
    target = impl_fields(state).get("target")
    return [halt(state, "target_unpushed",
                 f"Local {target} is {ahead['commits']} commit(s) ahead of origin/{target}. A branch cut from it "
                 f"puts those commits in the PR too. Ask the user to push {target}, or to base the branch on "
                 f"origin/{target}, or to accept them in this PR; then resume", **ahead)]


def on_dispatched(state, ev):
    phase = ev["phase"]
    req = state["requests"].pop(phase, {"origins": [], "inputs": [], "threads": [], "attempts": 0})
    state["active"][ev["run_id"]] = {
        "phase": phase, "origins": req["origins"], "inputs": req["inputs"], "threads": req["threads"],
        "attempts": req["attempts"], "round": ev.get("round"), "head": ev.get("head"),
        "started": False, "dispatched_at": ev.get("ts"),
    }
    ver = state["handoffs"].get("verification")
    if phase in ("P5", "P6") and ver is not None:
        state["active"][ev["run_id"]].update(
            verification_sha=ver["sha256"],
            # The run answers the scenarios it was given, even if the handoff changes while it runs.
            scenarios=list(phase_scenarios(ver["fields"], phase)),
            scenario_groups=scenario_groups(ver["fields"]))
    if phase == "P4" and ver is not None:
        state["active"][ev["run_id"]]["reviewed_verification_sha"] = ver["sha256"]
    state["seq"][phase] = state["seq"].get(phase, 0) + 1
    state["handled_threads"].extend(t for t in req["threads"] if t not in state["handled_threads"])
    if phase == "P4":
        state["review"]["rounds"] += 1
        state["review"]["total"] += 1
    if phase == "P6":
        state["p6"]["triggered"] = False
    return []


def on_started(state, ev):
    run = state["active"].get(ev["run_id"])
    if run is None:
        raise FlowError(f"{ev['run_id']} is not an active run")
    run["started"] = True
    if ev.get("agent"):
        run["agent"] = ev["agent"]
    return [checkpoint("started", f"{ev['run_id']} started", post=False)]


def on_context(state, ev):
    impl = state["handoffs"].get("implementation")
    if impl is None:
        raise FlowError("no implementation handoff recorded")
    if state["pr"]["url"] is not None or any(r["phase"] == "P3" for r in state["active"].values()):
        raise FlowError("branch, workdir and target are fixed once implementation has started or a PR exists")
    unknown = [k for k in ev["fields"] if k not in HANDOFF_FIELDS["implementation"]]
    if unknown:
        raise FlowError(f"not an implementation handoff field: {', '.join(unknown)}")
    impl["context"] = {**impl.get("context", {}), **ev["fields"]}
    # The file keeps its placeholder; a concrete value the user changes replaces the file's.
    for key, value in ev["fields"].items():
        if not is_placeholder(impl["fields"].get(key)):
            impl["fields"] = {**impl["fields"], key: value}
    left = open_fields(state)
    message = "Handoff context recorded" + (f"; still open: {', '.join(left)}" if left else "")
    return [checkpoint("context", message, post=False)] + _target_ahead(state, ev.get("target_ahead"))


def on_complete(state, ev):
    """The umbrella finishes P3 itself: a halted run whose answer left no agent work, or queued
    implementation the user did by hand (delivery declined)."""
    env = ev["result"]
    problems = ev.get("problems") or []
    if ev.get("queued"):
        if "P3" not in state["requests"] or any(r["phase"] == "P3" for r in state["active"].values()):
            raise FlowError("no queued implementation to complete; give --run-id for a halted run")
        if problems and not ev.get("override"):
            raise FlowError("cannot complete: " + "; ".join(problems))
        req = state["requests"].pop("P3")
        state["seq"]["P3"] = state["seq"].get("P3", 0) + 1
        state["handled_threads"].extend(t for t in req["threads"] if t not in state["handled_threads"])
        run = {"phase": "P3", "origins": req["origins"], "inputs": req["inputs"], "threads": req["threads"]}
    else:
        held = next((h for h in state["halt"] if h.get("run_id") == env["run_id"]
                     and h["kind"] in ("blocked", "needs_decision") and h.get("phase") == "P3"), None)
        if held is None:
            raise FlowError(f"{env['run_id']} is not a blocked or needs_decision implementation run")
        if problems and not ev.get("override"):
            raise FlowError("cannot complete: " + "; ".join(problems))
        state["halt"] = [h for h in state["halt"] if h is not held]
        run = {"phase": "P3", "origins": held.get("origins", []), "inputs": [], "threads": []}
    out = [checkpoint("completed_by_umbrella", ev.get("note") or f"{env['run_id']} completed by the umbrella",
                      post=False)]
    if problems:
        out.append(checkpoint("override", f"{env['run_id']} completed despite validation problems: "
                              f"{ev['override']}", post=False, problems=problems))
    return out + p3_result(state, run, env, ev)


def _clear_rejection(state, run_id):
    state["halt"] = [h for h in state["halt"]
                     if not (h["kind"] == "result_rejected" and h.get("run_id") == run_id)]


def on_run_failed(state, ev):
    run_id = ev["run_id"]
    run = state["active"].pop(run_id, None)
    if run is None:
        raise FlowError(f"{run_id} is not an active run")
    _clear_rejection(state, run_id)
    phase = run["phase"]
    if phase == "P4":
        state["review"]["rounds"] -= 1
        state["review"]["total"] -= 1
    if phase in ("P5", "P6") and _obsolete(state, run):
        return [checkpoint("obsolete_run_failed", f"{run_id} ended against an older verification handoff; "
                           "P5 uses the current one and P6 needs a new user trigger", post=False)]
    if phase == "P6":
        state["p6"]["triggered"] = True
    state["handled_threads"] = [t for t in state["handled_threads"] if t not in run["threads"]]
    reason = ev.get("reason") or "no reason given"
    if run["attempts"] < RETRIES:
        for origin in run["origins"] or ["resume"]:
            request(state, phase, origin, run["inputs"], run["threads"], attempts=run["attempts"] + 1)
        return [checkpoint("retry", f"{run_id} failed ({reason}); retrying once", post=False)]
    return [halt(state, "run_failed", f"{run_id} failed again: {reason}", run_id=run_id)]


def on_result(state, ev):
    env = ev["result"]
    run_id = env["run_id"]
    run = state["active"].get(run_id)
    if run is None:
        raise FlowError(f"{run_id} is not an active run")
    problems = ev.get("problems") or []
    if problems and not ev.get("override"):
        run["rejected"] = problems
        return [halt(state, "result_rejected", f"{run_id} result failed validation",
                     run_id=run_id, problems=problems)]
    del state["active"][run_id]
    _clear_rejection(state, run_id)
    out = []
    if problems:
        out.append(checkpoint("override", f"{run_id} accepted despite validation problems: {ev['override']}",
                              post=False, problems=problems))
    out.extend(RESULT_HANDLERS[run["phase"]](state, run, env, ev))
    return out


def _stop(state, run, env, default):
    status = env["status"]
    message = env.get("question") if status == "needs_decision" else None
    return [halt(state, status, message or env.get("summary") or default, run_id=env["run_id"],
                 artifacts=env.get("artifacts", []), phase=run["phase"], origins=run.get("origins", []))]


def p3_result(state, run, env, ev):
    if env["status"] != "completed":
        return _stop(state, run, env, f"Implementation is {env['status']}")
    pr = state["pr"]
    first = pr["url"] is None
    out = []
    if first:
        pr["url"] = env["pr_url"]
        out.append(checkpoint("pr_opened", f"PR opened: {env['pr_url']}"))
    push = ev.get("push") or {"class": "initial"}
    record_push(state, env["head"], push)
    origins = set(run["origins"])
    if first or "initial" in origins:
        request(state, "P4", "initial")
        return out
    if push["class"] == "none":
        out.append(checkpoint("no_push", f"{env['run_id']} completed without new commits", post=False))
        return out
    if "p5" in origins:
        start_cycle(state, "p5_rework")
        request(state, "P4", "p5")
        return out
    if "p4" in origins:
        request(state, "P4", "p4")
        return out
    review = state["review"]
    if review["open"]:
        out.append(checkpoint("push_recorded", f"{push['class']} push recorded; it goes into the next review round",
                              post=False))
    elif push["class"] == "code":
        start_cycle(state, "incremental")
        request(state, "P4", "incremental")
        out.append(checkpoint("incremental_review", "Code changed after the review passed; one incremental round",
                              post=False))
        if state["p5"]["passed_head"] or any(r["phase"] == "P5" for r in state["active"].values()):
            out.append(checkpoint("p5_stale", "P5 reruns on the new head after the incremental round", post=False))
    else:
        out.append(checkpoint("push_recorded", f"{push['class']} push; no review round", post=False))
    return out


def p4_result(state, run, env, ev):
    review = state["review"]
    status = env["status"]
    artifacts = env.get("artifacts", [])
    label = f"Review round {run.get('round') or review['rounds']}"
    if review["mode"] != "initial":
        label += f" ({review['mode'].replace('_', ' ')})"
    open_decision = status == "needs_decision" and env.get("head")
    if status in ("completed", "changes_requested") or open_decision:
        review["last_reviewed_head"] = env["head"]
        review["last_review"] = artifacts
    if status == "completed":
        review["open"] = False
        review["passed_head"] = env["head"]
        review["evidence_checked"] = run.get("reviewed_verification_sha")
        out = [checkpoint("review_passed", f"{label} passed", artifacts=artifacts)]
        if not is_current(state, env["head"]):
            start_cycle(state, "incremental")
            request(state, "P4", "incremental")
            out.append(checkpoint("review_gap", "Code was pushed after the reviewed head; one incremental round",
                                  post=False))
            return out
        out.extend(after_review(state, from_pass=True))
        return out
    if status == "changes_requested":
        if review["rounds"] >= review["cap"]:
            return [halt(state, "review_cap",
                         f"{label} requested changes and the {review['mode'].replace('_', ' ')} cap of "
                         f"{review['cap']} round(s) is reached", run_id=env["run_id"], artifacts=artifacts)]
        request(state, "P3", "p4", artifacts)
        return [checkpoint("changes_requested", f"{label}: {env['findings']} finding(s); rework queued",
                           artifacts=artifacts)]
    out = _stop(state, run, env, f"{label} is {status}")
    if open_decision and review["rounds"] >= review["cap"]:
        out.append(halt(state, "review_cap",
                        f"{label} ended with open decisions and the {review['mode'].replace('_', ' ')} cap of "
                        f"{review['cap']} round(s) is reached", run_id=env["run_id"], artifacts=artifacts))
    return out


def _verification_tests_pushed(state, env):
    pushed = env.get("pushed_head")
    if not pushed:
        return
    carried = is_current(state, state["review"]["passed_head"])
    record_push(state, pushed, {"class": "tests", "from": state["pr"]["head"]})
    if carried:
        state["review"]["passed_head"] = pushed


def _obsolete(state, run) -> bool:
    """The run checked a verification handoff that has since been replaced."""
    sha = run.get("verification_sha")
    return sha is not None and sha != state["handoffs"]["verification"]["sha256"]


def _obsolete_result(state, run, env):
    if is_current(state, env.get("head")):
        _verification_tests_pushed(state, env)
    return [checkpoint(f"{run['phase'].lower()}_obsolete",
                       f"{env['run_id']} ran against an older verification handoff; its {env['status']} result "
                       f"doesn't count; {run['phase']} " + ("runs again on the current one" if run["phase"] == "P5"
                       else "waits for the user's trigger on the current one"), post=False,
                       artifacts=env.get("artifacts", []))]


def p5_result(state, run, env, ev):
    status = env["status"]
    artifacts = env.get("artifacts", [])
    if status in ("completed", "changes_requested") and _obsolete(state, run):
        return _obsolete_result(state, run, env)
    stale = not is_current(state, env["head"])
    if not stale:
        _verification_tests_pushed(state, env)
    p5 = state["p5"]
    if status == "completed":
        if stale:
            p5["passed_head"] = env["head"]
            return [checkpoint("p5_stale", "P5 passed on an older head; it reruns after review", post=False)]
        p5["passed_head"] = state["pr"]["head"]
        if phase_scenarios(state["handoffs"]["verification"]["fields"], "P6"):
            return [checkpoint("p5_passed", "P5 passed; P6 manual verification applies on the user's trigger",
                               artifacts=artifacts)]
        return [checkpoint("ready_for_acceptance", "P5 passed; ready for acceptance, needs the user's sign-off",
                           artifacts=artifacts)]
    if status == "changes_requested":
        route = env["route"]
        if route == "D1":
            return [halt(state, "major_finding", "P5 found a major finding; ask the user whether to start D1",
                         run_id=env["run_id"], artifacts=artifacts)]
        if route != "P3":
            return [halt(state, "route", f"P5 failed and routes to {route}; that needs the user",
                         run_id=env["run_id"], artifacts=artifacts)]
        if p5["reworks"] >= p5["rework_cap"]:
            return [halt(state, "p5_rework_cap",
                         f"P5 failed again after {p5['reworks']} rework(s); the cap is reached",
                         run_id=env["run_id"], artifacts=artifacts)]
        p5["reworks"] += 1
        request(state, "P3", "p5", artifacts)
        return [checkpoint("p5_failed", f"P5 failed; rework {p5['reworks']} of {p5['rework_cap']} queued",
                           artifacts=artifacts)]
    return _stop(state, run, env, f"P5 is {status}")


def p6_result(state, run, env, ev):
    if env["status"] in ("completed", "changes_requested") and _obsolete(state, run):
        # P6 requires a fresh user trigger after its controlling contract changes.
        return _obsolete_result(state, run, env)
    if env["status"] == "completed" and is_current(state, env["head"]):
        _verification_tests_pushed(state, env)
        state["p6"]["passed_head"] = state["pr"]["head"]
        return [checkpoint("ready_for_acceptance", "P6 passed; ready for acceptance, needs the user's sign-off",
                           artifacts=env.get("artifacts", []))]
    if env["status"] == "completed":
        return [halt(state, "p6_stale", "P6 passed on an older head; ask the user whether to rerun it",
                     run_id=env["run_id"])]
    return _stop(state, run, env, f"P6 is {env['status']}")


RESULT_HANDLERS = {"P3": p3_result, "P4": p4_result, "P5": p5_result, "P6": p6_result}


def on_poll(state, ev):
    if ev["kind"] == "ci":
        head = ev.get("head")
        if head and head != state["pr"]["head"]:
            return [checkpoint("stale_poll", f"CI poll for {head[:12]} ignored; PR head moved", post=False)]
        was = state["ci"]
        state["ci"] = ev["outcome"]
        if ev["outcome"] == "passing":
            return [checkpoint("ci_passing", "CI passing", post=was != "passing")]
        if ev["outcome"] == "none":
            return [checkpoint("ci_none", "The repository has no CI; nothing to poll for it", post=was != "none")]
        if ev["outcome"] != "failing":
            return [checkpoint("ci_" + ev["outcome"], f"CI {ev['outcome']}", post=False)]
        if any(r["phase"] == "P3" for r in state["active"].values()):
            return [checkpoint("ci_failing", "CI failing; rechecked after the active implementation run",
                               post=False)]
        request(state, "P3", "ci")
        return [checkpoint("ci_failing", "CI failing; fix queued", post=False)]
    queued = state["requests"].get("P3", {}).get("threads", [])
    new = [t for t in ev.get("ids", []) if t not in state["handled_threads"] and t not in queued]
    if not new:
        return [checkpoint("threads_none", "No new PR feedback", post=False)]
    request(state, "P3", "threads", threads=new)
    return [checkpoint("threads_new", f"{len(new)} new PR thread update(s); fix queued", post=False)]


def on_resume(state, ev):
    if not state["halt"]:
        raise FlowError("the router is not halted")
    rejected = [rid for rid, run in state["active"].items() if run.get("rejected")]
    if rejected:
        raise FlowError(f"resubmit or fail the rejected run(s) first: {', '.join(rejected)}")
    for grant in ev.get("grants", []):
        if grant == "review":
            state["review"]["cap"] += 1
        elif grant == "p5_rework":
            state["p5"]["rework_cap"] += 1
        else:
            raise FlowError(f"unknown grant {grant}")
    state["halt"] = []
    if ev.get("request"):
        request(state, ev["request"], ev.get("origin") or "resume", ev.get("inputs", []))
    return [checkpoint("resumed", ev.get("note") or "Resumed", post=False)]


def on_dependency_met(state, ev):
    if ev["name"] not in state["deps_met"]:
        state["deps_met"].append(ev["name"])
    return [checkpoint("dependency_met", f"Dependency met: {ev['name']}", post=False)]


def on_trigger_p6(state, ev):
    ver = state["handoffs"].get("verification")
    if ver is None or not phase_scenarios(ver["fields"], "P6"):
        raise FlowError("the verification handoff has no manual scenarios")
    state["p6"]["triggered"] = True
    return [checkpoint("p6_triggered", "P6 requested by the user", post=False)]


def on_close(state, ev):
    state["closed"] = True
    return [checkpoint("closed", ev.get("note") or "Milestone closed", post=False)]


HANDLERS = {
    "init": on_init, "handoff": on_handoff, "dispatched": on_dispatched, "run_failed": on_run_failed,
    "result": on_result, "poll": on_poll, "resume": on_resume, "dependency_met": on_dependency_met,
    "trigger_p6": on_trigger_p6, "close": on_close, "umbrella": on_umbrella, "started": on_started,
    "context": on_context, "complete": on_complete,
}


def apply(state: dict, ev: dict) -> list:
    handler = HANDLERS.get(ev.get("type"))
    if handler is None:
        raise FlowError(f"unknown event type {ev.get('type')}")
    if state["milestone"] is None and ev["type"] != "init":
        raise FlowError("run init first")
    if state["closed"]:
        raise FlowError("the milestone is closed")
    return handler(state, ev) or []


def fold(events) -> dict:
    state = new_state()
    for ev in events:
        apply(state, ev)
    return state


# --------------------------------------------------------------------------
# Next actions (pure, with an injected hash lookup)
# --------------------------------------------------------------------------

def _ref(handoff) -> str:
    return f"{handoff['path']}@{handoff['sha256'][:12]}"


def spawn_action(state: dict, phase: str, run_id: str | None = None, run: dict | None = None) -> dict:
    """A new spawn or, given an unconfirmed run, the same spawn printed again."""
    if run is not None and phase in ("P5", "P6") and _obsolete(state, run):
        raise FlowError(f"{run_id} has an obsolete verification handoff; reconcile the unconfirmed run first")
    if run_id is None:
        run_id = f"{state['milestone']}-{phase}-{state['seq'].get(phase, 0) + 1}"
    req = run or state["requests"].get(phase, {"origins": [], "inputs": [], "threads": []})
    impl = state["handoffs"]["implementation"]
    ver = state["handoffs"].get("verification")
    pr = state["pr"]
    inputs = {"implementation_handoff": _ref(impl), "pr": pr["url"], "head": pr["head"]}
    extra = [state["milestone"]]
    action = {"action": "spawn", "run_id": run_id, "phase": phase, "agent": PHASES[phase]["agent"],
              "workflow": PHASES[phase]["workflow"]}
    if run is not None:
        inputs["head"] = run.get("head") or pr["head"]
    context = {k: v for k, v in impl.get("context", {}).items() if is_placeholder(impl["fields"].get(k))}
    if context:
        inputs["handoff_context"] = context
    if phase == "P3":
        inputs["origins"] = req["origins"]
        if req["inputs"]:
            inputs["findings"] = req["inputs"]
        if req["threads"]:
            inputs["pr_threads"] = req["threads"]
        extra += [ORIGIN_LABELS[o] for o in req["origins"] if ORIGIN_LABELS.get(o)]
    else:
        if ver is not None:
            inputs["verification_handoff"] = _ref(ver)
        inputs["last_reviewed_head"] = state["review"]["last_reviewed_head"]
    if phase == "P4":
        review = state["review"]
        number = run["round"] if run is not None and run.get("round") else review["rounds"] + 1
        action.update(round=number, mode=review["mode"])
        inputs["previous_review"] = review["last_review"]
        extra.append(f"round {number}")
        if review["mode"] != "initial":
            extra.append(review["mode"].replace("_", " "))
    if phase in ("P5", "P6"):
        inputs["scenarios"] = (run.get("scenarios") if run is not None and "scenarios" in run
                               else phase_scenarios(ver["fields"], phase))
        groups = (run.get("scenario_groups") if run is not None else None)
        groups = groups or scenario_groups(ver["fields"])
        categories = ("auto_agent",) if phase == "P5" else ("manual_agent", "manual_user")
        inputs["scenario_groups"] = {k: [sid for sid in ids if sid in inputs["scenarios"]] if k in categories else []
                                     for k, ids in groups.items()}
        action["evidence_dir"] = f"evidence/{run_id}"
        action["long_waits"] = LONG_WAIT_RULE
    if run is not None:
        action["unconfirmed"] = (f"printed at {run.get('dispatched_at') or 'an earlier call'} with no "
                                 "`event started`; if it is already running, record that instead of spawning again")
    action["session_name"] = " ".join([state["ticket"], phase, PHASES[phase]["name"], *extra])
    action["inputs"] = inputs
    action["result_path"] = f"results/{run_id}.json"
    return action


def _wait(phase, reason) -> dict:
    return {"action": "wait", "phase": phase, "reason": reason}


def _changed(state, kinds, hash_of):
    if hash_of is None:
        return None
    for kind in kinds:
        handoff = state["handoffs"].get(kind)
        if handoff and hash_of(handoff["path"]) != handoff["sha256"]:
            return f"the {kind} handoff changed since it was recorded; record it again with `handoff`"
    return None


def _p3_blocker(state, siblings, active_phases):
    if "P3" in active_phases:
        return "an implementation worker is already active"
    if "P5" in active_phases:
        return "P5 may be committing tests on the branch"
    if "P6" in active_phases:
        return "P6 may be committing tests on the branch"
    left = open_fields(state)
    if left:
        return f"the implementation handoff leaves {', '.join(left)} open; ask the user, then record `event context`"
    fields = impl_fields(state)
    missing = [d for d in fields.get("depends_on", []) if d not in state["deps_met"]]
    if missing:
        return f"waiting on dependencies: {', '.join(missing)}"
    return _sibling_writer(state, siblings)


WRITERS = {"P3": "an implementation", "P5": "a P5 verification", "P6": "a P6 verification"}


def _sibling_writer(state, siblings):
    """A sibling milestone with a worker that commits on the same branch or in the same checkout."""
    fields = impl_fields(state)
    for name, other in siblings:
        other_fields = impl_fields(other)
        shared = [k for k in ("branch", "workdir")
                  if not is_placeholder(fields.get(k)) and other_fields.get(k) == fields.get(k)]
        writing = sorted({r["phase"] for r in other["active"].values()} & set(WRITERS))
        if shared and writing:
            return (f"milestone {name} has {WRITERS[writing[0]]} worker on the same branch or "
                    "working directory")
    return None


def _verification_blocker(state, active_phases, siblings=(), phase="P5"):
    queued = set(state["requests"])
    if "P3" in active_phases or "P3" in queued:
        return "waits for the implementation worker"
    if "P4" in active_phases or "P4" in queued:
        return "waits for the review round"
    other = "P6" if phase == "P5" else "P5"
    if other in active_phases:
        return f"waits for {other}, which may be committing tests on the branch"
    return _sibling_writer(state, siblings)


def _delivery_blocker(delivery) -> str | None:
    """None when ungated (no initiative state) or authorized; otherwise why P3 can't start."""
    if delivery is None or delivery.get("status") == "authorized":
        return None
    if not delivery.get("status"):
        return ("no delivery authorization recorded; ask the user once whether phase workers may branch, commit, "
                "push and open the PR, and record the reply with `artifex_state.py delivery`")
    return (f"delivery is {delivery['status']}: no phase worker pushes or opens the PR. The user does the work, "
            "then record it with `event complete --head <sha> --pr-url <url> --note <n>` (no --run-id)")


def next_actions(state: dict, siblings=(), hash_of=None, delivery=None) -> list:
    if state["closed"]:
        return [{"action": "done", "reason": "milestone closed"}]
    if state["halt"]:
        return [{"action": "halted", "reasons": state["halt"]}]
    if "implementation" not in state["handoffs"]:
        return [_wait(None, "no implementation handoff recorded")]
    actions = []
    for run_id, run in state["active"].items():
        if run.get("started"):
            continue
        phase = run["phase"]
        reason = None
        if phase in ("P5", "P6"):
            if _obsolete(state, run):
                reason = (f"{run_id} has an obsolete verification handoff; confirm whether it is running, "
                          "then record started or run-failed; do not launch it with the new handoff")
            else:
                reason = _changed(state, ["implementation", "verification"], hash_of)
        actions.append(_wait(phase, reason) if reason else spawn_action(state, phase, run_id, run))
    active_phases = {run["phase"] for run in state["active"].values()}
    ver = state["handoffs"].get("verification")

    if "P3" in state["requests"]:
        reason = _p3_blocker(state, siblings, active_phases) or _delivery_blocker(delivery) \
            or _changed(state, ["implementation"], hash_of)
        actions.append(_wait("P3", reason) if reason else spawn_action(state, "P3"))

    if "P4" in state["requests"]:
        reason = ("a review round is already running" if "P4" in active_phases else None) \
            or _changed(state, ["implementation"], hash_of)
        actions.append(_wait("P4", reason) if reason else spawn_action(state, "P4"))

    settled = review_settled(state) and "P4" not in state["requests"]
    auto = bool(ver and phase_scenarios(ver["fields"], "P5"))
    if settled and auto and not is_current(state, state["p5"]["passed_head"]) and "P5" not in active_phases:
        reason = _verification_blocker(state, active_phases, siblings) \
            or _changed(state, ["implementation", "verification"], hash_of)
        actions.append(_wait("P5", reason) if reason else spawn_action(state, "P5"))

    if state["p6"]["triggered"] and "P6" not in active_phases:
        reason = None
        if not settled:
            reason = "P6 waits for a passing review on the current head"
        elif auto and not is_current(state, state["p5"]["passed_head"]):
            reason = "P6 waits for P5 to pass on the current head"
        reason = reason or _verification_blocker(state, active_phases, siblings, "P6") \
            or _changed(state, ["implementation", "verification"], hash_of)
        actions.append(_wait("P6", reason) if reason else spawn_action(state, "P6"))

    if not actions:
        if state["active"]:
            actions.append({"action": "wait", "phase": None,
                            "reason": "running: " + ", ".join(sorted(state["active"]))})
        else:
            actions.append({"action": "idle", "reason": idle_reason(state)})
    return actions


def idle_reason(state: dict) -> str:
    """Say what the router is waiting on, so the umbrella doesn't have to work it out."""
    if state["pr"]["url"] is None:
        return "no PR yet and nothing queued; record a resume with --request P3 if implementation should run"
    if not review_settled(state):
        return "the review cycle is open with nothing queued; waiting for a poll or a resume"
    ver = state["handoffs"].get("verification")
    if ver is None:
        reason = "review passed; waiting for the verification handoff"
    elif phase_scenarios(ver["fields"], "P6") and not is_current(state, state["p6"]["passed_head"]):
        reason = "P5 is done or not applicable; waiting for the user's P6 trigger (event trigger-p6)"
    else:
        reason = "ready for acceptance; waiting for the user's sign-off (event close)"
    if state["ci"] not in ("passing", "none"):
        reason += f"; CI is {state['ci']}, keep polling"
    return reason


# --------------------------------------------------------------------------
# Validation (I/O)
# --------------------------------------------------------------------------

class Git:
    def __init__(self, workdir):
        self.workdir = str(workdir)

    def run(self, *args, stdin=None, check=True):
        proc = subprocess.run(["git", "-C", self.workdir, *args], capture_output=True, text=True,
                              encoding="utf-8", errors="replace", input=stdin)
        if check and proc.returncode:
            raise GitError(f"git {' '.join(args)}: {proc.stderr.strip()}")
        return proc

    def out(self, *args) -> str:
        return self.run(*args).stdout.strip()

    def is_ancestor(self, older, newer) -> bool:
        return self.run("merge-base", "--is-ancestor", older, newer, check=False).returncode == 0

    def commit_exists(self, sha) -> bool:
        return self.run("cat-file", "-e", f"{sha}^{{commit}}", check=False).returncode == 0

    def patch_ids(self, base, tip) -> list:
        log = self.out("log", "-p", "--no-merges", "--no-color", "--no-decorate", f"{base}..{tip}")
        if not log:
            return []
        ids = self.run("patch-id", "--stable", stdin=log + "\n").stdout.split()
        return sorted(ids[0::2])

    def paths(self, commit) -> list:
        return self.out("diff-tree", "--no-commit-id", "--name-only", "-r", commit).splitlines()

    def fetch(self, *refs, check=True):
        self.run("fetch", "--quiet", "origin", *refs, check=check)

    def rev_parse(self, ref, verify=False) -> str:
        """The SHA ref names; with verify, "" for a ref that doesn't exist instead of an error."""
        if verify:
            return self.run("rev-parse", "--verify", "--quiet", ref, check=False).stdout.strip()
        return self.out("rev-parse", ref)

    def merge_base(self, a, b) -> str:
        return self.out("merge-base", a, b)

    def merges_between(self, old, new) -> list:
        return self.out("rev-list", "--merges", f"{old}..{new}").split()

    def remerge_diff(self, merge) -> str:
        """Empty for a clean merge; the conflict resolution otherwise."""
        return self.out("show", "--remerge-diff", "--no-color", "--format=", merge)

    def own_commits(self, old, new, target_ref) -> list:
        """Non-merge commits in old..new that target_ref doesn't already have."""
        return self.out("rev-list", "--no-merges", f"{old}..{new}", "--not", target_ref).split()

    def count_between(self, base, tip) -> int:
        return int(self.out("rev-list", "--count", f"{base}..{tip}"))

    def messages(self, base, tip) -> str:
        return self.out("log", "--format=%B", f"{base}..{tip}")

    def diff(self, base, tip) -> str:
        return self.out("diff", "--no-color", "-U0", base, tip)


def is_doc(path: str, patterns) -> bool:
    return any(fnmatch.fnmatch(path, p) for p in patterns)


def classify_push(git: Git, old: str, new: str, target_ref: str, doc_patterns) -> dict:
    """Decide whether a push changes code. Errs toward "code": a wrong "code"
    costs one extra review round, a wrong "docs" ships unreviewed code."""
    push = {"from": old}
    if old == new:
        return dict(push, **{"class": "none"})
    if git.is_ancestor(old, new):
        merges = git.merges_between(old, new)
        for merge in merges:
            # A remerge diff is empty for a clean merge and shows the
            # conflict resolution otherwise, which is new code.
            if git.remerge_diff(merge):
                return dict(push, **{"class": "code", "reason": f"conflict resolution in {merge[:12]}"})
        own = git.own_commits(old, new, target_ref)
        if not own:
            return dict(push, **{"class": "merge" if merges else "none"})
        paths = sorted({p for commit in own for p in git.paths(commit)})
        if paths and all(is_doc(p, doc_patterns) for p in paths):
            return dict(push, **{"class": "docs", "paths": paths})
        return dict(push, **{"class": "code", "paths": paths})
    old_base = git.merge_base(old, target_ref)
    new_base = git.merge_base(new, target_ref)
    if git.patch_ids(old_base, old) == git.patch_ids(new_base, new):
        return dict(push, **{"class": "rebase"})
    return dict(push, **{"class": "code", "reason": "history rewritten with changed patches"})


def target_ahead(fields: dict):
    """Commits on the local target branch that origin doesn't have, or None."""
    workdir, target = fields.get("workdir"), fields.get("target")
    if is_placeholder(workdir) or is_placeholder(target) or not Path(str(workdir)).exists():
        return None
    git = Git(workdir)
    try:
        git.fetch(target, check=False)
        local = git.rev_parse(f"refs/heads/{target}", verify=True)
        remote = git.rev_parse(f"refs/remotes/origin/{target}", verify=True)
        if not local or not remote:
            return None
        count = git.count_between(remote, local)
    except (GitError, ValueError, OSError):
        return None
    return {"commits": count, "local": local, "origin": remote} if count else None


def internal_code_hits(git: Git, base: str, tip: str, patterns) -> list:
    messages = git.messages(base, tip)
    diff = git.diff(base, tip)
    added = "\n".join(line[1:] for line in diff.splitlines() if line.startswith("+") and not line.startswith("+++"))
    hits = set()
    for pattern in patterns:
        hits.update(m.group(0) for m in re.finditer(pattern, messages + "\n" + added))
    return sorted(hits)[:10]


def check_shape(state: dict, run: dict, env: dict, mdir: Path) -> list:
    problems = []
    phase = run["phase"]
    status = env.get("status")
    if env.get("phase") != phase:
        problems.append(f"phase is {env.get('phase')!r}, expected {phase}")
    if status not in STATUSES[phase]:
        return problems + [f"status {status!r} is not valid for {phase}"]
    head = env.get("head")
    # A finished review that needs a decision still names what it reviewed.
    worked = (status in ("completed", "changes_requested")
              or (phase == "P4" and status == "needs_decision" and head is not None))
    if (worked or env.get("pushed_head")) and not (isinstance(head, str) and SHA_RE.match(head)):
        problems.append("head must be the full commit SHA" + ("" if worked else
                        "; a result with pushed_head names the head its tests ran on"))
    elif phase != "P3" and env.get("pushed_head") and not worked and head not in state["pr"]["heads"]:
        problems.append(f"head {head[:12]} is not a head this PR has had")
    if status == "needs_decision" and not env.get("question"):
        problems.append("needs_decision requires a question")
    if phase == "P3" and status == "completed" and not env.get("pr_url"):
        problems.append("completed implementation requires pr_url")
    if phase != "P3" and worked:
        if isinstance(head, str) and head not in state["pr"]["heads"]:
            problems.append(f"head {head[:12]} is not a head this PR has had")
        artifacts = env.get("artifacts") or []
        if not artifacts:
            problems.append("at least one artifact path is required")
        for item in artifacts:
            if not resolve(mdir, item).exists():
                problems.append(f"artifact not found: {item}")
    if phase == "P4" and status == "changes_requested":
        findings = env.get("findings")
        if not isinstance(findings, int) or findings < 1:
            problems.append("changes_requested requires findings >= 1")
    if phase in ("P5", "P6") and worked:
        problems.extend(_check_scenarios(state, run, status, env))
    pushed = env.get("pushed_head")
    if pushed is not None and not (phase in ("P5", "P6") and isinstance(pushed, str) and SHA_RE.match(pushed)):
        problems.append("pushed_head is only for P5 or P6 test commits, as a full SHA")
    return problems


def _check_scenarios(state, run, status, env) -> list:
    problems = []
    phase = run["phase"]
    expected = run.get("scenarios")
    if expected is None:
        expected = phase_scenarios(state["handoffs"]["verification"]["fields"], phase)
    scenarios = env.get("scenarios")
    if not isinstance(scenarios, dict):
        return ["scenarios must map each scenario id to pass, fail, inconclusive or invalid"]
    missing = [s for s in expected if s not in scenarios]
    if missing:
        problems.append(f"no result for scenario(s): {', '.join(missing)}")
    bad = [f"{k}={v}" for k, v in scenarios.items() if v not in OUTCOMES]
    if bad:
        problems.append(f"unknown outcome(s): {', '.join(bad)}")
    outcomes = set(scenarios.values())
    derived = "fail" if "fail" in outcomes else ("pass" if outcomes <= {"pass"} and not missing else "inconclusive")
    if status == "completed" and derived != "pass":
        problems.append(f"status is completed but the scenario results derive {derived}")
    if status == "changes_requested":
        if derived != "fail":
            problems.append(f"status is changes_requested but the scenario results derive {derived}")
        if phase == "P5" and env.get("route") not in ROUTES:
            problems.append("a P5 fail requires route: P3, P2, P1 or D1")
    return problems


def check_git(state: dict, run: dict, env: dict) -> tuple[list, dict | None]:
    """Check pushed commits against the remote and the internal-codes rule."""
    fields = impl_fields(state)
    git = Git(fields["workdir"])
    branch, target_ref = fields["branch"], f"origin/{fields['target']}"
    phase = run["phase"]
    tip = env["head"] if phase == "P3" else env.get("pushed_head")
    if not tip:
        return [], None
    try:
        git.fetch(branch, fields["target"])
        if not git.commit_exists(tip):
            return [f"commit {tip[:12]} not found in {fields['workdir']}"], None
        problems = []
        remote = git.rev_parse(f"origin/{branch}")
        if remote != tip:
            problems.append(f"origin/{branch} is at {remote[:12]}, not the reported {tip[:12]}")
        prev = state["pr"]["head"] if phase == "P3" else env["head"]
        if phase != "P3" and not git.is_ancestor(env["head"], tip):
            problems.append("pushed_head does not descend from the head under test")
        base = prev if prev and git.is_ancestor(prev, tip) else git.merge_base(target_ref, tip)
        hits = internal_code_hits(git, base, tip, state["code_patterns"])
        if hits:
            problems.append(f"internal codes in commits or added lines: {', '.join(hits)}")
        push = None
        if phase == "P3":
            push = classify_push(git, prev, tip, target_ref, state["doc_patterns"]) if prev else {"class": "initial"}
            if prev and push["class"] == "none" and set(run["origins"]) & {"p4", "p5"}:
                problems.append("no new commits answer the findings")
        return problems, push
    except GitError as error:
        return [str(error)], None


# --------------------------------------------------------------------------
# Files and CLI
# --------------------------------------------------------------------------

def resolve(mdir: Path, path: str) -> Path:
    p = Path(path)
    return p if p.is_absolute() else mdir / p


def relative(mdir: Path, path: Path) -> str:
    path = path.resolve()
    try:
        return path.relative_to(mdir.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def file_sha(path: Path):
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def _unquote(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value


def _without_yaml_comment(value: str) -> str:
    quote = None
    escaped = False
    for index, char in enumerate(value):
        if escaped:
            escaped = False
        elif char == "\\" and quote == '"':
            escaped = True
        elif quote:
            if char == quote:
                quote = None
        elif char in "\"'" and (index == 0 or value[index - 1] in " [,:\t"):
            quote = char
        elif char == "#" and (index == 0 or value[index - 1].isspace()):
            return value[:index].rstrip()
    return value


def parse_frontmatter(text: str) -> dict:
    """Flat `key: value` and `key: [a, b]` or `- item` lists; enough for handoffs."""
    lines = text.lstrip("﻿").splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    data, key = {}, None
    for line in lines[1:]:
        if line.strip() == "---":
            break
        line = _without_yaml_comment(line)
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("- ") and key is not None:
            if not isinstance(data.get(key), list):
                data[key] = []
            data[key].append(_unquote(stripped[2:]))
            continue
        key, _, value = line.partition(":")
        key, value = key.strip(), value.strip()
        if value.startswith("[") and value.endswith("]"):
            data[key] = [_unquote(v) for v in value[1:-1].split(",") if v.strip()]
        elif value == "":
            data[key] = []
        else:
            data[key] = _unquote(value)
    for name in LIST_FIELDS:
        if isinstance(data.get(name), str):
            data[name] = [data[name]] if data[name] and data[name].lower() != "none" else []
    return data


def read_events(mdir: Path) -> list:
    path = mdir / "run.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def load_siblings(mdir: Path) -> list:
    out = []
    for other in sorted(mdir.resolve().parent.iterdir()):
        if other.is_dir() and other.resolve() != mdir.resolve() and (other / "run.jsonl").exists():
            out.append((other.name, fold(read_events(other))))
    return out


def codex_session_action(session, action, initiative):
    """Adapt a router dispatch to the independent-chat transport; launch nothing here."""
    if initiative is None:
        return _wait(action["phase"], f"initiative state.json is required for Codex phase sessions at "
                     f"{session.mdir.resolve().parent.parent}; initialize it with artifex_state.py init first")
    consent = initiative.get("consent") or {}
    manual = consent.get("session_creation") == "declined" or consent.get("status") in ("declined", "manual relay")
    if not manual and (consent.get("session_creation") != "authorized" or consent.get("status") != "authorized"
                       or not consent.get("question") or not consent.get("response")):
        return _wait(action["phase"], "one-time authorization for phase/replacement-session creation and "
                     "coordination is missing; record the user's combined reply with "
                     "`artifex_state.py consent --session-creation authorized`")
    route = (session.state["umbrella_sessions"] or [consent.get("umbrella_route")])[-1]
    if not manual and not route:
        return _wait(action["phase"], "umbrella route missing; record `event umbrella --session <id>`")
    action["action"] = "manual_session" if manual else "create_session"
    action["tool"] = None if manual else "mcp__codex_app__create_thread"
    action["role_config"] = (str(Path(__file__).resolve().parent.parent / "agents" /
                                 (action["agent"].replace("_", "-") + ".toml")) if action["agent"] else None)
    if not manual:
        action["report_to"] = {"tool": "mcp__codex_app__send_message_to_thread", "threadId": route}
    for key in ("result_path", "evidence_dir"):
        if key in action:
            action[key] = str((session.mdir / action[key]).resolve())
    envelope = {key: consent.get(key) for key in
                ("status", "session_creation", "question", "response", "date", "source", "scope")}
    def quote(text):
        return "\n".join("> " + line for line in str(text).splitlines())
    skill = Path(__file__).resolve().parent.parent
    if manual:
        reporting = (
            "Automatic phase creation and coordination are not authorized for this run. Use manual relay: "
            "give the user the finalized result path to submit to the umbrella. Do not send coordination "
            "messages or create phase sessions. End with the result path.\n")
    else:
        reporting = (
            f'Read the latest umbrella session from `python "{skill / "scripts" / "artifex_flow.py"}" '
            f'runs --dir "{session.mdir.resolve()}"` before reporting; use {route} if unchanged. '
            "Send one completion/checkpoint through mcp__codex_app__send_message_to_thread to the umbrella, "
            "including run_id, phase and the finalized result path. The umbrella submits it to the router. "
            "Use the recorded initiative authorization; do not request permission again for covered messages. "
            "If the send fails, retain the result and report the exact blocker in this session; do not use a "
            "native ancestor message or a polling loop as an alternate route. End with the result path.\n")
    action["prompt"] = (
        f"You are the independent Artifex {action['phase']} session for run {action['run_id']}, "
        f"named {action['session_name']}. You are not a native subagent or the umbrella.\n"
        f"Read {skill / 'SKILL.md'} and {skill / action['workflow']}. "
        f"Initiative state: {session.mdir.resolve().parent.parent / 'state.json'}. "
        f"Milestone folder: {session.mdir.resolve()}.\n"
        "Recorded human creation/coordination decision (verify the original record before any authorized message):\n"
        f"Question, verbatim:\n{quote(envelope['question'])}\n"
        f"Reply, verbatim:\n{quote(envelope['response'])}\n"
        f"Authorization metadata: {json.dumps(envelope, ensure_ascii=False)}\n"
        f"Assigned inputs: {json.dumps(action['inputs'], ensure_ascii=False)}\n"
        f"Result path: {action['result_path']}\n"
        + (f"Evidence directory: {action['evidence_dir']}\n" if action.get("evidence_dir") else "")
        + (f"Long waits: {action['long_waits']}\n" if action.get("long_waits") else "")
        + "Work only from the assigned inputs. Do not write shared state.json or run.jsonl. "
        "The umbrella records the returned thread id with event started --agent. "
        "Do not spawn a replacement for this phase yourself.\n"
        "Finish all code and artifact writes, then write the complete result JSON to the assigned path. "
        "Publish that path only when it is ready for consumption, with no further writes to code or phase "
        "artifacts after publication. A blocked or needs_decision result must be reported too.\n"
        + reporting)
    return action


class Session:
    def __init__(self, mdir: Path, must_exist: bool = True):
        self.mdir = mdir
        self.events = read_events(mdir)
        if must_exist and not self.events:
            raise FlowError(f"no run.jsonl in {mdir}; run init first")
        self.state = fold(self.events)
        self.checkpoints = []

    def record(self, ev: dict, suppress_notifications: bool = False) -> list:
        stamped = {"seq": len(self.events) + 1, "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), **ev}
        trial = copy.deepcopy(self.state)
        cps = apply(trial, stamped)
        self.mdir.mkdir(parents=True, exist_ok=True)
        with (self.mdir / "run.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(stamped, sort_keys=True) + "\n")
        self.events.append(stamped)
        self.state = trial
        self.checkpoints.extend(cps)
        try:
            from artifex_notify import notify_committed
            notify_committed(self, stamped, cps, suppress=suppress_notifications)
        except Exception:
            print("artifex notification skipped: adapter unavailable", file=sys.stderr)
        return cps

    def initiative(self):
        path = self.mdir.resolve().parent.parent / "state.json"
        if not path.exists():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}

    def delivery(self):
        initiative = self.initiative()
        return None if initiative is None else initiative.get("delivery") or {}

    def respond(self, dispatch: bool = True, host: str | None = None) -> dict:
        initiative = self.initiative()
        delivery = None if initiative is None else initiative.get("delivery") or {}
        actions = next_actions(self.state, load_siblings(self.mdir),
                               hash_of=lambda p: file_sha(resolve(self.mdir, p)), delivery=delivery)
        host = host or detect_host()["host"]
        for index, action in enumerate(actions):
            if action["action"] == "spawn" and action["phase"] != "P4" and delivery \
                    and delivery.get("status") == "authorized":
                action["inputs"]["delivery_authorization"] = {
                    k: delivery.get(k) for k in ("question", "response", "date", "source", "scope")}
            if action["action"] == "spawn" and host == "codex":
                action = actions[index] = codex_session_action(self, action, initiative)
            if action["action"] in ("spawn", "create_session", "manual_session") and dispatch \
                    and action["run_id"] not in self.state["active"]:
                self.record({"type": "dispatched", "run_id": action["run_id"], "phase": action["phase"],
                             "round": action.get("round"), "head": action["inputs"].get("head"),
                             "session_name": action["session_name"]})
            for key in ("result_path", "evidence_dir"):
                if key in action:
                    action[key] = str((self.mdir / action[key]).resolve())
        return {"checkpoints": self.checkpoints, "actions": actions}


def load_result_file(path: Path) -> dict:
    text = path.read_text(encoding="utf-8").strip()
    fence = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.S)
    try:
        env = json.loads(fence.group(1) if fence else text)
    except json.JSONDecodeError as error:
        raise FlowError(f"{path} is not JSON: {error}") from error
    if not isinstance(env, dict) or not env.get("run_id"):
        raise FlowError(f"{path} has no run_id")
    return env


def cmd_init(args):
    session = Session(args.dir, must_exist=False)
    if session.events:
        raise FlowError(f"{args.dir / 'run.jsonl'} already exists")
    (args.dir / "results").mkdir(parents=True, exist_ok=True)
    session.record({"type": "init", "milestone": args.milestone, "ticket": args.ticket,
                    "code_patterns": args.code_pattern, "doc_patterns": args.doc_pattern,
                    "umbrella_session": args.umbrella_session}, suppress_notifications=args.dry_run)
    return session.respond(dispatch=not args.dry_run, host=args.host)


def cmd_handoff(args):
    session = Session(args.dir)
    path = Path(args.path)
    if not path.is_absolute():
        path = Path.cwd() / path
    if not path.exists():
        raise FlowError(f"{path} not found")
    fields = parse_frontmatter(path.read_text(encoding="utf-8"))
    if args.kind == "verification":
        validate_verification_fields(fields)
    if args.kind == "implementation" and not fields:
        raise FlowError(f"{path.name} has no frontmatter; use the template's, with TBD for anything not settled")
    for name in HANDOFF_FIELDS[args.kind]:
        fields.setdefault(name, "TBD")
    ev = {"type": "handoff", "kind": args.kind, "path": relative(args.dir, path), "sha256": file_sha(path),
          "fields": fields}
    first = args.kind == "implementation" and "implementation" not in session.state["handoffs"]
    if first:
        ev["target_ahead"] = target_ahead(fields)
    session.record(ev, suppress_notifications=args.dry_run)
    return session.respond(dispatch=not args.dry_run, host=args.host)


def cmd_result(args):
    session = Session(args.dir)
    env = load_result_file(Path(args.path))
    run = session.state["active"].get(env["run_id"])
    if run is None:
        # A delayed completion can arrive again after resume. Only an identical,
        # accepted envelope is safe to replay; rejected or changed results are not.
        accepted = next((ev for ev in reversed(session.events)
                         if ev["type"] == "result" and ev["result"].get("run_id") == env["run_id"]
                         and (not ev.get("problems") or ev.get("override"))), None)
        if accepted and accepted["result"] == env:
            return session.respond(dispatch=not args.dry_run, host=args.host)
        raise FlowError(f"{env['run_id']} is not an active run")
    problems = check_shape(session.state, run, env, args.dir)
    push = None
    if not problems and (env["status"] == "completed" or env.get("pushed_head")):
        git_problems, push = check_git(session.state, run, env)
        problems += git_problems
    session.record({"type": "result", "result": env, "problems": problems, "override": args.override,
                    "push": push}, suppress_notifications=args.dry_run)
    return session.respond(dispatch=not args.dry_run, host=args.host)


def cmd_event(args):
    session = Session(args.dir)
    kind = args.event
    if kind == "poll":
        if args.kind == "ci" and not args.outcome:
            raise FlowError("a CI poll needs --outcome")
        ev = {"type": "poll", "kind": args.kind, "outcome": args.outcome, "head": args.head, "ids": args.ids}
    elif kind == "run-failed":
        ev = {"type": "run_failed", "run_id": args.run_id, "reason": args.reason}
    elif kind == "resume":
        ev = {"type": "resume", "note": args.note, "grants": args.grant, "request": args.request,
              "origin": args.origin, "inputs": args.input}
    elif kind == "dependency-met":
        ev = {"type": "dependency_met", "name": args.name}
    elif kind == "trigger-p6":
        ev = {"type": "trigger_p6"}
    elif kind == "umbrella":
        ev = {"type": "umbrella", "session": args.session}
    elif kind == "started":
        ev = {"type": "started", "run_id": args.run_id, "agent": args.agent}
    elif kind == "context":
        fields = {k: getattr(args, k) for k in HANDOFF_FIELDS["implementation"] if getattr(args, k)}
        if not fields:
            raise FlowError("give at least one of --branch, --workdir, --target")
        ev = {"type": "context", "fields": fields, "note": args.note}
        impl = session.state["handoffs"].get("implementation")
        if impl and ({"workdir", "target"} & set(fields)):
            merged = {**impl["fields"], **{k: v for k, v in impl.get("context", {}).items()}, **fields}
            ev["target_ahead"] = target_ahead(merged)
    elif kind == "complete":
        ev = complete_event(session, args)
    else:
        ev = {"type": "close", "note": args.note}
    session.record(ev, suppress_notifications=args.dry_run)
    return session.respond(dispatch=not args.dry_run, host=args.host)


def complete_event(session, args) -> dict:
    state = session.state
    if args.run_id:
        held = next((h for h in state["halt"] if h.get("run_id") == args.run_id and h.get("phase") == "P3"), None)
        if held is None:
            raise FlowError(f"{args.run_id} is not a halted implementation run")
        run_id, origins = args.run_id, held.get("origins", [])
    else:
        req = state["requests"].get("P3")
        if req is None or any(r["phase"] == "P3" for r in state["active"].values()):
            raise FlowError("no queued implementation to complete; give --run-id for a halted run")
        run_id, origins = f"{state['milestone']}-P3-{state['seq'].get('P3', 0) + 1}", req["origins"]
    env = {"run_id": run_id, "phase": "P3", "status": "completed", "head": args.head,
           "pr_url": args.pr_url or state["pr"]["url"]}
    run = {"phase": "P3", "origins": origins, "inputs": [], "threads": []}
    problems = []
    if not SHA_RE.match(args.head or ""):
        problems.append("head must be the full commit SHA")
    if not env["pr_url"]:
        problems.append("no PR recorded yet; give --pr-url")
    push = None
    if not problems:
        git_problems, push = check_git(state, run, env)
        problems += git_problems
    return {"type": "complete", "result": env, "problems": problems, "override": args.override,
            "push": push, "note": args.note, "queued": not args.run_id}


def cmd_next(args):
    return Session(args.dir).respond(dispatch=not args.dry_run, host=args.host)


def run_report(events) -> dict:
    """Every run and umbrella session with its time window, for slicing token costs by transcript."""
    runs, umbrella = {}, []
    for ev in events:
        kind, ts = ev.get("type"), ev.get("ts")
        if kind == "init" and ev.get("umbrella_session"):
            umbrella.append({"session": ev["umbrella_session"], "from": ts})
        elif kind == "umbrella":
            umbrella.append({"session": ev["session"], "from": ts})
        elif kind == "dispatched":
            runs[ev["run_id"]] = {"phase": ev["phase"], "session_name": ev.get("session_name"), "dispatched": ts,
                                  "started": None, "agent": None, "ended": None, "outcome": None}
        elif kind == "started" and ev.get("run_id") in runs:
            runs[ev["run_id"]].update(started=ts, agent=ev.get("agent") or runs[ev["run_id"]]["agent"])
        elif kind in ("result", "complete") and ev["result"]["run_id"] in runs:
            run = runs[ev["result"]["run_id"]]
            if ev.get("problems") and not ev.get("override"):
                continue
            run.update(ended=ts, outcome=ev["result"]["status"] + (" (by umbrella)" if kind == "complete" else ""))
        elif kind == "run_failed" and ev.get("run_id") in runs:
            runs[ev["run_id"]].update(ended=ts, outcome="failed")
    for i, entry in enumerate(umbrella):
        entry["to"] = umbrella[i + 1]["from"] if i + 1 < len(umbrella) else None
    missing = sorted(rid for rid, r in runs.items() if not r["agent"])
    return {"umbrella": umbrella, "runs": runs, "runs_without_agent_id": missing}


def render_status(state: dict) -> str:
    review, p5, pr = state["review"], state["p5"], state["pr"]
    if state["closed"]:
        router = "closed"
    elif state["halt"]:
        router = "halted: " + "; ".join(h["message"] for h in state["halt"])
    else:
        steps = []
        for action in next_actions(state):
            if action["action"] == "spawn":
                steps.append(f"spawn {action['run_id']}")
            else:
                steps.append(action["reason"])
        router = "running; next: " + "; ".join(steps)
    active = ", ".join(f"{rid} ({run['phase']}{'' if run.get('started') else ', not confirmed started'})"
                       for rid, run in state["active"].items()) or "none"
    queued = ", ".join(sorted(state["requests"])) or "none"
    cycle = "passed" if not review["open"] else "open"
    pushes = ", ".join(f"{(p.get('to') or '')[:12]} {p['class']}" for p in state["pushes"][-5:]) or "none"
    return "\n".join([
        f"Router: {router}",
        f"Review: {review['mode'].replace('_', ' ')} cycle {cycle}, round {review['rounds']} of {review['cap']}; "
        f"{review['total']} round(s) in total. CI: {state['ci']}",
        f"P5 reworks: {p5['reworks']} of {p5['rework_cap']}. Last reviewed head: "
        f"{(review['last_reviewed_head'] or 'none')[:12]}",
        f"PR: {pr['url'] or 'none'}. Head: {(pr['head'] or 'none')[:12]}. Recent pushes: {pushes}",
        f"Active runs: {active}. Queued: {queued}",
        f"Umbrella session: {(state['umbrella_sessions'] or ['not recorded'])[-1]}"
        + (f" ({len(state['umbrella_sessions'])} in total)" if len(state["umbrella_sessions"]) > 1 else ""),
    ])


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)

    def command(name, **kw):
        p = sub.add_parser(name, **kw)
        # `event` also takes --dir after its subcommand, so it can't be required here.
        p.add_argument("--dir", type=Path, required=name != "event", help="milestone folder")
        p.add_argument("--host", choices=["codex", "claude-code", "other"],
                       help="launch transport; defaults to the detected host")
        if name not in ("status", "runs"):
            p.add_argument("--dry-run", action="store_true", help="print actions without recording dispatch")
        return p

    p = command("init")
    p.add_argument("--milestone", required=True)
    p.add_argument("--ticket", required=True)
    p.add_argument("--code-pattern", action="append", default=[], help="extra internal-code regex")
    p.add_argument("--doc-pattern", action="append", default=[], help="extra docs-only glob")
    p.add_argument("--umbrella-session", help="the umbrella's own session or thread id")
    p.set_defaults(func=cmd_init)

    p = command("handoff")
    p.add_argument("--kind", choices=sorted(HANDOFF_FIELDS), required=True)
    p.add_argument("path")
    p.set_defaults(func=cmd_handoff)

    p = command("result")
    p.add_argument("path", help="result file (JSON)")
    p.add_argument("--override", help="accept despite validation problems, with the reason")
    p.set_defaults(func=cmd_result)

    p = command("event")
    events = p.add_subparsers(dest="event", required=True)
    poll = events.add_parser("poll")
    poll.add_argument("--kind", choices=["ci", "threads"], required=True)
    poll.add_argument("--outcome", choices=list(CI_OUTCOMES), help="none: the repository has no CI")
    poll.add_argument("--head")
    poll.add_argument("--ids", nargs="*", default=[], help="unresolved threads as <thread id>:<last comment id>")
    failed = events.add_parser("run-failed")
    failed.add_argument("--run-id", required=True)
    failed.add_argument("--reason")
    resume = events.add_parser("resume")
    resume.add_argument("--note", required=True)
    resume.add_argument("--grant", action="append", default=[], choices=["review", "p5_rework"])
    resume.add_argument("--request", choices=sorted(PHASES))
    resume.add_argument("--origin", choices=sorted(ORIGINS))
    resume.add_argument("--input", action="append", default=[])
    dep = events.add_parser("dependency-met")
    dep.add_argument("--name", required=True)
    events.add_parser("trigger-p6")
    started = events.add_parser("started", help="confirm that a printed spawn actually started")
    started.add_argument("--run-id", required=True)
    started.add_argument("--agent", help="the harness's id for the agent or thread")
    context = events.add_parser("context", help="fill implementation handoff fields the user settled later")
    context.add_argument("--branch")
    context.add_argument("--workdir")
    context.add_argument("--target")
    context.add_argument("--note")
    complete = events.add_parser("complete", help="finish a blocked or needs_decision P3 run without an agent, "
                                 "or, without --run-id, queued implementation the user did by hand")
    complete.add_argument("--run-id", help="the halted run; omit it to complete the queued P3")
    complete.add_argument("--head", required=True, help="full SHA on origin/<branch>")
    complete.add_argument("--pr-url")
    complete.add_argument("--note", required=True)
    complete.add_argument("--override", help="accept despite validation problems, with the reason")
    umbrella = events.add_parser("umbrella", help="record a resumed or replacement umbrella session")
    umbrella.add_argument("--session", required=True)
    close = events.add_parser("close")
    close.add_argument("--note", required=True)
    for event_parser in events.choices.values():
        event_parser.add_argument("--dir", type=Path, default=argparse.SUPPRESS, help="milestone folder")
        event_parser.add_argument("--host", choices=["codex", "claude-code", "other"], default=argparse.SUPPRESS)
        event_parser.add_argument("--dry-run", action="store_true", default=argparse.SUPPRESS)
    p.set_defaults(func=cmd_event)

    p = command("next")
    p.set_defaults(func=cmd_next)

    p = command("status")
    p.set_defaults(func=lambda args: render_status(Session(args.dir).state))

    p = command("runs", help="runs and umbrella sessions with their ids and time windows, for cost slicing")
    p.set_defaults(func=lambda args: run_report(Session(args.dir).events))
    return parser


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if getattr(args, "dir", None) is None:
        parser.error("--dir is required")
    try:
        output = args.func(args)
    except FlowError as error:
        print(json.dumps({"error": str(error)}), file=sys.stderr)
        return 2
    print(output if isinstance(output, str) else json.dumps(output, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
