"""Tests for artifex_flow.py. Run: python -m unittest test_artifex_flow -v"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import artifex_flow as af  # noqa: E402


def setUpModule():
    environment = patch.dict(os.environ)
    environment.start()
    unittest.addModuleCleanup(environment.stop)
    os.environ.pop("ARTIFEX_GOOGLE_CHAT_WEBHOOK_URL", None)
    # Unit tests use FakeGit; real git is covered by test_artifex_git_integration.py.
    no_git = patch.object(af.Git, "run", side_effect=AssertionError("unit tests must not launch git"))
    no_git.start()
    unittest.addModuleCleanup(no_git.stop)


def sha(n: int) -> str:
    return f"{n:040x}"


class Sim:
    """Drives the pure core: events in, actions out, dispatch recorded."""

    def __init__(self, auto=("V1",), manual=(), depends_on=(), verification=True):
        self.state = af.new_state()
        self.checkpoints = []
        self.apply({"type": "init", "milestone": "M1", "ticket": "T-1"})
        self.apply({"type": "handoff", "kind": "implementation", "path": "implementation-handoff.md",
                    "sha256": "i" * 64, "fields": {"branch": "b", "workdir": "w", "target": "main",
                                                   "depends_on": list(depends_on)}})
        if verification:
            self.verification(auto, manual)

    def verification(self, auto=("V1",), manual=(), sha256="v" * 64):
        self.apply({"type": "handoff", "kind": "verification", "path": "verification-handoff.md",
                    "sha256": sha256, "fields": {"auto": list(auto), "manual": list(manual)}})

    def apply(self, ev):
        cps = af.apply(self.state, ev)
        self.checkpoints.extend(cps)
        return cps

    def step(self, siblings=(), hash_of=None, start=True):
        actions = af.next_actions(self.state, siblings, hash_of)
        for a in actions:
            if a["action"] == "spawn" and a["run_id"] not in self.state["active"]:
                self.apply({"type": "dispatched", "run_id": a["run_id"], "phase": a["phase"],
                            "round": a.get("round"), "head": a["inputs"].get("head")})
            if a["action"] == "spawn" and start:
                self.apply({"type": "started", "run_id": a["run_id"]})
        return actions

    def spawned(self, siblings=()):
        return [a for a in self.step(siblings) if a["action"] == "spawn"]

    def result(self, run_id, status="completed", head=None, push="code", problems=(), override=None, **env):
        phase = self.state["active"][run_id]["phase"] if run_id in self.state["active"] else run_id.split("-")[1]
        envelope = {"run_id": run_id, "phase": phase, "status": status, "head": head, **env}
        if phase == "P3" and status == "completed":
            envelope.setdefault("pr_url", "https://example/pr/1")
        if phase == "P4" and status == "changes_requested":
            envelope.setdefault("findings", 2)
        if phase != "P3":
            envelope.setdefault("artifacts", [f"{run_id}.md"])
        return self.apply({"type": "result", "result": envelope, "problems": list(problems),
                           "override": override, "push": {"class": push} if phase == "P3" else None})

    def kinds(self):
        return [c["kind"] for c in self.checkpoints]

    def to_review_pass(self):
        """Implementation, PR and one passing review on head 1."""
        p3, = self.spawned()
        self.result(p3["run_id"], head=sha(1), push="initial")
        p4, = self.spawned()
        self.result(p4["run_id"], head=sha(1))
        return p4


class HappyPathTests(unittest.TestCase):
    def test_handoff_starts_implementation_with_session_name(self):
        sim = Sim()
        p3, = sim.spawned()
        self.assertEqual(p3["phase"], "P3")
        self.assertEqual(p3["agent"], "artifex_worker")
        self.assertEqual(p3["session_name"], "T-1 P3 implementation M1")
        self.assertEqual(p3["result_path"], "results/M1-P3-1.json")

    def test_pr_open_posts_checkpoint_and_starts_review_round_1(self):
        sim = Sim()
        p3, = sim.spawned()
        sim.result(p3["run_id"], head=sha(1), push="initial")
        self.assertIn("pr_opened", sim.kinds())
        p4, = sim.spawned()
        self.assertEqual((p4["phase"], p4["round"], p4["mode"]), ("P4", 1, "initial"))

    def test_pass_with_auto_scenarios_starts_p5_then_ready_for_acceptance(self):
        sim = Sim(auto=("V1",))
        sim.to_review_pass()
        p5, = sim.spawned()
        self.assertEqual(p5["inputs"]["scenarios"], ["V1"])
        sim.result(p5["run_id"], head=sha(1), scenarios={"V1": "pass"})
        self.assertEqual(sim.kinds()[-1], "ready_for_acceptance")
        self.assertEqual(sim.step()[0]["action"], "idle")

    def test_pass_without_verification_handoff_waits_then_starts_p5_when_it_lands(self):
        sim = Sim(verification=False)
        sim.to_review_pass()
        self.assertIn("awaiting_verification_handoff", sim.kinds())
        self.assertEqual(sim.step()[0]["action"], "idle")
        sim.verification(auto=("V1",))
        self.assertEqual(sim.spawned()[0]["phase"], "P5")

    def test_no_auto_but_manual_scenarios_reports_p6_and_waits_for_trigger(self):
        sim = Sim(auto=(), manual=("M1",))
        sim.to_review_pass()
        self.assertEqual(sim.kinds()[-1], "p6_applies")
        self.assertEqual(sim.spawned(), [])
        sim.apply({"type": "trigger_p6"})
        p6, = sim.spawned()
        self.assertEqual((p6["phase"], p6["agent"]), ("P6", None))

    def test_no_scenarios_at_all_goes_straight_to_sign_off(self):
        sim = Sim(auto=(), manual=())
        sim.to_review_pass()
        self.assertEqual(sim.kinds()[-1], "ready_for_acceptance")

    def p3_evidence_sim(self, auto, p3_evidence):
        sim = Sim(verification=False)
        sim.apply({"type": "handoff", "kind": "verification", "path": "diagnosis.md", "sha256": "d" * 64,
                   "fields": {"auto_agent": list(auto), "manual_agent": [], "manual_user": [],
                              "p3_evidence": list(p3_evidence)}})
        return sim

    def test_auto_scenarios_settled_by_p3_skip_p5_and_go_to_sign_off(self):
        sim = self.p3_evidence_sim(auto=("VER-001",), p3_evidence=("VER-001",))
        sim.to_review_pass()
        self.assertEqual(sim.spawned(), [])
        self.assertEqual(sim.kinds()[-1], "ready_for_acceptance")

    def test_p5_runs_only_the_auto_scenarios_p3_does_not_settle(self):
        sim = self.p3_evidence_sim(auto=("VER-001", "VER-002"), p3_evidence=("VER-001",))
        sim.to_review_pass()
        p5, = sim.spawned()
        self.assertEqual(p5["inputs"]["scenarios"], ["VER-002"])
        sim.result(p5["run_id"], head=sha(1), scenarios={"VER-002": "pass"})
        self.assertEqual(sim.kinds()[-1], "ready_for_acceptance")

    def diagnosis(self, sim, auto, p3_evidence, sha256):
        sim.apply({"type": "handoff", "kind": "verification", "path": "diagnosis.md", "sha256": sha256,
                   "fields": {"auto_agent": list(auto), "manual_agent": [], "manual_user": [],
                              "p3_evidence": list(p3_evidence)}})

    def test_a_diagnosis_after_the_review_passed_gets_a_review_round_before_p5_is_skipped(self):
        sim = Sim(verification=False)
        sim.to_review_pass()
        self.diagnosis(sim, auto=("VER-001",), p3_evidence=("VER-001",), sha256="d" * 64)
        self.assertNotIn("ready_for_acceptance", sim.kinds())
        self.assertEqual(sim.kinds()[-1], "evidence_review")
        p4, = sim.spawned()
        self.assertEqual((p4["phase"], p4["mode"]), ("P4", "incremental"))
        self.assertEqual(p4["inputs"]["verification_handoff"], "diagnosis.md@" + "d" * 12)
        sim.result(p4["run_id"], head=sha(1))
        self.assertEqual(sim.spawned(), [])
        self.assertEqual(sim.kinds()[-1], "ready_for_acceptance")

    def test_a_replaced_diagnosis_that_adds_p3_evidence_gets_a_review_round(self):
        sim = Sim(verification=False)
        self.diagnosis(sim, auto=("VER-001",), p3_evidence=(), sha256="d" * 64)
        sim.to_review_pass()
        self.assertEqual(sim.spawned()[0]["phase"], "P5")
        self.diagnosis(sim, auto=("VER-001",), p3_evidence=("VER-001",), sha256="e" * 64)
        self.assertEqual(sim.kinds()[-1], "evidence_review")
        self.assertNotIn("ready_for_acceptance", sim.kinds())

    def test_a_diagnosis_replaced_while_p4_runs_is_reviewed_again(self):
        sim = self.p3_evidence_sim(auto=("VER-001",), p3_evidence=("VER-001",))
        p3, = sim.spawned()
        sim.result(p3["run_id"], head=sha(1), push="initial")
        p4, = sim.spawned()
        self.diagnosis(sim, auto=("VER-001",), p3_evidence=("VER-001",), sha256="e" * 64)
        sim.result(p4["run_id"], head=sha(1))
        self.assertEqual(sim.kinds()[-1], "evidence_review")
        self.assertNotIn("ready_for_acceptance", sim.kinds())

    def test_p3_evidence_must_name_auto_scenarios(self):
        with self.assertRaises(af.FlowError):
            af.validate_verification_fields({"auto_agent": [], "manual_agent": [], "manual_user": ["VER-001"],
                                             "p3_evidence": ["VER-001"]})


class IdleReasonTests(unittest.TestCase):
    def idle(self, sim):
        action, = sim.step()
        self.assertEqual(action["action"], "idle")
        return action["reason"]

    def test_waits_for_verification_handoff(self):
        sim = Sim(verification=False)
        sim.to_review_pass()
        self.assertIn("waiting for the verification handoff", self.idle(sim))

    def test_waits_for_p6_trigger_after_p5_passes(self):
        sim = Sim(auto=("V1",), manual=("V2",))
        sim.to_review_pass()
        p5, = sim.spawned()
        sim.result(p5["run_id"], head=sha(1), scenarios={"V1": "pass"})
        self.assertIn("P6 trigger", self.idle(sim))

    def test_waits_for_sign_off_and_flags_unconfirmed_ci(self):
        sim = Sim(auto=(), manual=())
        sim.to_review_pass()
        self.assertIn("sign-off", self.idle(sim))
        self.assertIn("CI is unknown", self.idle(sim))
        sim.apply({"type": "poll", "kind": "ci", "outcome": "passing", "head": sha(1)})
        self.assertNotIn("CI is", self.idle(sim))

    def test_status_names_the_next_step(self):
        sim = Sim(auto=(), manual=("V2",))
        sim.to_review_pass()
        self.assertIn("Router: running; next: P5 is done or not applicable; waiting for the user's P6 trigger",
                      af.render_status(sim.state))
        sim.apply({"type": "trigger_p6"})
        self.assertIn("next: spawn M1-P6-1", af.render_status(sim.state))


class UmbrellaSessionTests(unittest.TestCase):
    def test_init_session_and_replacements_are_kept_in_order(self):
        state = af.new_state()
        af.apply(state, {"type": "init", "milestone": "M1", "ticket": "T-1", "umbrella_session": "s1"})
        af.apply(state, {"type": "umbrella", "session": "s1"})
        af.apply(state, {"type": "umbrella", "session": "s2"})
        self.assertEqual(state["umbrella_sessions"], ["s1", "s2"])
        self.assertIn("Umbrella session: s2 (2 in total)", af.render_status(state))

    def test_status_says_when_no_session_was_recorded(self):
        self.assertIn("Umbrella session: not recorded", af.render_status(Sim().state))


class ReviewLoopTests(unittest.TestCase):
    def test_changes_requested_reworks_with_findings_then_next_round(self):
        sim = Sim()
        p3, = sim.spawned()
        sim.result(p3["run_id"], head=sha(1), push="initial")
        p4, = sim.spawned()
        sim.result(p4["run_id"], "changes_requested", head=sha(1), artifacts=["review-r1.md"])
        rework, = sim.spawned()
        self.assertEqual(rework["inputs"]["findings"], ["review-r1.md"])
        self.assertIn("review rework", rework["session_name"])
        sim.result(rework["run_id"], head=sha(2))
        p4b, = sim.spawned()
        self.assertEqual(p4b["round"], 2)
        self.assertEqual(p4b["inputs"]["previous_review"], ["review-r1.md"])
        self.assertEqual(p4b["inputs"]["last_reviewed_head"], sha(1))

    def test_third_failed_round_halts_and_no_fourth_starts(self):
        sim = Sim()
        p3, = sim.spawned()
        sim.result(p3["run_id"], head=sha(1), push="initial")
        for n in range(1, 4):
            p4, = sim.spawned()
            sim.result(p4["run_id"], "changes_requested", head=sha(n))
            if n < 3:
                rework, = sim.spawned()
                sim.result(rework["run_id"], head=sha(n + 1))
        self.assertEqual(sim.kinds()[-1], "review_cap")
        self.assertEqual(sim.step()[0]["action"], "halted")

    def test_grant_extends_the_cap_by_one_round(self):
        sim = Sim()
        p3, = sim.spawned()
        sim.result(p3["run_id"], head=sha(1), push="initial")
        for n in range(1, 4):
            p4, = sim.spawned()
            sim.result(p4["run_id"], "changes_requested", head=sha(n))
            if n < 3:
                sim.result(sim.spawned()[0]["run_id"], head=sha(n + 1))
        sim.apply({"type": "resume", "note": "user allows one more", "grants": ["review"],
                   "request": "P3", "origin": "p4", "inputs": ["review-r3.md"]})
        sim.result(sim.spawned()[0]["run_id"], head=sha(4))
        p4, = sim.spawned()
        self.assertEqual(p4["round"], 4)

    def test_ci_fix_before_pass_starts_no_round(self):
        sim = Sim()
        p3, = sim.spawned()
        sim.result(p3["run_id"], head=sha(1), push="initial")
        p4, = sim.spawned()
        sim.apply({"type": "poll", "kind": "ci", "outcome": "failing", "head": sha(1)})
        fix, = sim.spawned()
        self.assertIn("CI fix", fix["session_name"])
        sim.result(fix["run_id"], head=sha(2))
        self.assertEqual(sim.spawned(), [])

    def test_pass_on_older_head_than_a_ci_fix_runs_one_incremental_round(self):
        sim = Sim()
        p3, = sim.spawned()
        sim.result(p3["run_id"], head=sha(1), push="initial")
        p4, = sim.spawned()
        sim.apply({"type": "poll", "kind": "ci", "outcome": "failing", "head": sha(1)})
        sim.result(sim.spawned()[0]["run_id"], head=sha(2))
        sim.result(p4["run_id"], head=sha(1))
        self.assertIn("review_gap", sim.kinds())
        gap, = sim.spawned()
        self.assertEqual(gap["mode"], "incremental")

    def test_incremental_round_that_fails_escalates(self):
        sim = Sim()
        sim.to_review_pass()
        sim.apply({"type": "poll", "kind": "threads", "ids": ["t1:c1"]})
        spawned = sim.spawned()
        p3 = next(a for a in spawned if a["phase"] == "P3")
        sim.result(p3["run_id"], head=sha(2), push="code")
        p4, = sim.spawned()
        sim.result(p4["run_id"], "changes_requested", head=sha(2))
        self.assertEqual(sim.kinds()[-1], "review_cap")

    def test_inconclusive_review_halts_for_the_umbrella(self):
        sim = Sim()
        p3, = sim.spawned()
        sim.result(p3["run_id"], head=sha(1), push="initial")
        p4, = sim.spawned()
        sim.result(p4["run_id"], "inconclusive", head=sha(1), summary="diff truncated")
        self.assertEqual(sim.step()[0]["reasons"][0]["message"], "diff truncated")


class PushAfterPassTests(unittest.TestCase):
    def setUp(self):
        self.sim = Sim()
        self.sim.to_review_pass()
        p5, = self.sim.spawned()
        self.sim.result(p5["run_id"], head=sha(1), scenarios={"V1": "pass"})
        self.sim.apply({"type": "poll", "kind": "threads", "ids": ["t1:c1"]})
        self.p3, = self.sim.spawned()

    def test_docs_only_push_keeps_review_and_p5(self):
        self.sim.result(self.p3["run_id"], head=sha(2), push="docs")
        self.assertEqual(self.sim.step()[0]["action"], "idle")

    def test_rebase_keeps_review_and_p5(self):
        self.sim.result(self.p3["run_id"], head=sha(2), push="rebase")
        self.assertEqual(self.sim.step()[0]["action"], "idle")

    def test_code_push_runs_incremental_review_then_reruns_p5(self):
        self.sim.result(self.p3["run_id"], head=sha(2), push="code")
        self.assertIn("p5_stale", self.sim.kinds())
        p4, = self.sim.spawned()
        self.assertEqual(p4["mode"], "incremental")
        self.sim.result(p4["run_id"], head=sha(2))
        p5, = self.sim.spawned()
        self.assertEqual(p5["inputs"]["head"], sha(2))

    def test_same_thread_version_is_not_dispatched_twice(self):
        self.sim.apply({"type": "poll", "kind": "threads", "ids": ["t1:c1"]})
        self.assertEqual(self.sim.kinds()[-1], "threads_none")
        self.sim.apply({"type": "poll", "kind": "threads", "ids": ["t1:c1", "t1:c2"]})
        self.assertEqual(self.sim.kinds()[-1], "threads_new")


class VerificationLoopTests(unittest.TestCase):
    def fail_p5(self, sim, head):
        p5, = sim.spawned()
        sim.result(p5["run_id"], "changes_requested", head=head, scenarios={"V1": "fail"}, route="P3")

    def test_p5_fail_reworks_then_one_review_round_then_p5_reruns(self):
        sim = Sim()
        sim.to_review_pass()
        self.fail_p5(sim, sha(1))
        rework, = sim.spawned()
        self.assertIn("P5 rework", rework["session_name"])
        sim.result(rework["run_id"], head=sha(2))
        p4, = sim.spawned()
        self.assertEqual(p4["mode"], "p5_rework")
        sim.result(p4["run_id"], head=sha(2))
        self.assertEqual(sim.spawned()[0]["phase"], "P5")

    def test_p5_rework_review_gets_only_one_round(self):
        sim = Sim()
        sim.to_review_pass()
        self.fail_p5(sim, sha(1))
        sim.result(sim.spawned()[0]["run_id"], head=sha(2))
        p4, = sim.spawned()
        sim.result(p4["run_id"], "changes_requested", head=sha(2))
        self.assertEqual(sim.kinds()[-1], "review_cap")

    def test_third_p5_fail_halts_at_the_rework_cap(self):
        sim = Sim()
        sim.to_review_pass()
        head = 1
        for _ in range(2):
            self.fail_p5(sim, sha(head))
            head += 1
            sim.result(sim.spawned()[0]["run_id"], head=sha(head))
            sim.result(sim.spawned()[0]["run_id"], head=sha(head))
        self.fail_p5(sim, sha(head))
        self.assertEqual(sim.kinds()[-1], "p5_rework_cap")

    def test_routes_other_than_p3_halt(self):
        for route, kind in (("P2", "route"), ("P1", "route"), ("D1", "major_finding")):
            sim = Sim()
            sim.to_review_pass()
            p5, = sim.spawned()
            sim.result(p5["run_id"], "changes_requested", head=sha(1), scenarios={"V1": "fail"}, route=route)
            self.assertEqual(sim.kinds()[-1], kind, route)

    def test_p5_test_push_carries_review_forward(self):
        sim = Sim()
        sim.to_review_pass()
        p5, = sim.spawned()
        sim.result(p5["run_id"], head=sha(1), pushed_head=sha(9), scenarios={"V1": "pass"})
        self.assertEqual(sim.state["pr"]["head"], sha(9))
        self.assertEqual(sim.step()[0]["action"], "idle")

    def test_changed_verification_handoff_reruns_p5_with_the_new_scenarios(self):
        sim = Sim()
        sim.to_review_pass()
        p5, = sim.spawned()
        sim.result(p5["run_id"], head=sha(1), scenarios={"V1": "pass"})
        sim.verification(auto=("V1", "V2"), sha256="w" * 64)
        self.assertIn("verification_reset", sim.kinds())
        rerun, = sim.spawned()
        self.assertEqual((rerun["phase"], rerun["inputs"]["scenarios"]), ("P5", ["V1", "V2"]))

    def test_changed_verification_handoff_clears_a_p6_pass(self):
        sim = Sim(auto=(), manual=("M1",))
        sim.to_review_pass()
        sim.apply({"type": "trigger_p6"})
        p6, = sim.spawned()
        sim.result(p6["run_id"], head=sha(1), scenarios={"M1": "pass"})
        sim.verification(auto=(), manual=("M1", "M2"), sha256="w" * 64)
        self.assertIsNone(sim.state["p6"]["passed_head"])
        self.assertIn("P6 trigger", sim.step()[0]["reason"])

    def test_running_p5_on_a_replaced_handoff_does_not_pass_the_new_one(self):
        sim = Sim()
        sim.to_review_pass()
        p5, = sim.spawned()
        sim.verification(auto=("V1",), sha256="w" * 64)
        sim.result(p5["run_id"], head=sha(1), scenarios={"V1": "pass"})
        self.assertIn("p5_obsolete", sim.kinds())
        self.assertIsNone(sim.state["p5"]["passed_head"])
        rerun, = sim.spawned()
        self.assertEqual(rerun["phase"], "P5")
        sim.result(rerun["run_id"], head=sha(1), scenarios={"V1": "pass"})
        self.assertEqual(sim.state["p5"]["passed_head"], sha(1))

    def test_running_p6_on_a_replaced_handoff_waits_for_a_new_trigger(self):
        sim = Sim(auto=(), manual=("M1",))
        sim.to_review_pass()
        sim.apply({"type": "trigger_p6"})
        p6, = sim.spawned()
        sim.verification(auto=(), manual=("M1",), sha256="w" * 64)
        sim.result(p6["run_id"], head=sha(1), scenarios={"M1": "pass"})
        self.assertIn("p6_obsolete", sim.kinds())
        self.assertIsNone(sim.state["p6"]["passed_head"])
        self.assertIn("P6 trigger", sim.step()[0]["reason"])
        sim.apply({"type": "trigger_p6"})
        self.assertEqual(sim.spawned()[0]["phase"], "P6")

    def test_p5_reset_waits_while_p6_is_running(self):
        sim = Sim(auto=("V1",), manual=("M1",))
        sim.to_review_pass()
        p5, = sim.spawned()
        sim.result(p5["run_id"], head=sha(1), scenarios={"V1": "pass"})
        sim.apply({"type": "trigger_p6"})
        p6, = sim.spawned()
        sim.verification(auto=("V1", "V2"), manual=("M1",), sha256="w" * 64)
        wait, = sim.step()
        self.assertEqual((wait["action"], wait["phase"]), ("wait", "P5"))
        self.assertIn("P6", wait["reason"])
        sim.result(p6["run_id"], head=sha(1), scenarios={"M1": "pass"})
        self.assertEqual(sim.spawned()[0]["phase"], "P5")

    def test_rerecording_the_same_verification_handoff_keeps_passes(self):
        sim = Sim()
        sim.to_review_pass()
        p5, = sim.spawned()
        sim.result(p5["run_id"], head=sha(1), scenarios={"V1": "pass"})
        sim.verification()
        self.assertEqual(sim.step()[0]["action"], "idle")

    def test_p3_waits_while_p5_is_active(self):
        sim = Sim()
        sim.to_review_pass()
        sim.spawned()
        sim.apply({"type": "poll", "kind": "ci", "outcome": "failing", "head": sha(1)})
        wait, = sim.step()
        self.assertEqual((wait["action"], wait["phase"]), ("wait", "P3"))


class ExceptionTests(unittest.TestCase):
    def test_needs_decision_halts_with_the_question_and_resume_respawns(self):
        sim = Sim()
        p3, = sim.spawned()
        sim.result(p3["run_id"], "needs_decision", question="Cache or batch?")
        self.assertEqual(sim.step()[0]["reasons"][0]["message"], "Cache or batch?")
        sim.apply({"type": "resume", "note": "user chose batch", "request": "P3", "inputs": ["decision.md"]})
        again, = sim.spawned()
        self.assertEqual(again["inputs"]["findings"], ["decision.md"])
        sim.result(again["run_id"], head=sha(1), push="initial")
        self.assertEqual(sim.spawned()[0]["phase"], "P4")

    def test_review_needing_a_decision_halts_and_the_next_round_is_incremental(self):
        sim = Sim()
        p3, = sim.spawned()
        sim.result(p3["run_id"], head=sha(1), push="initial")
        p4, = sim.spawned()
        sim.result(p4["run_id"], "needs_decision", head=sha(1), question="Amend the spec or revert?")
        halted, = sim.step()
        self.assertEqual([r["kind"] for r in halted["reasons"]], ["needs_decision"])
        sim.apply({"type": "resume", "note": "revert", "request": "P3", "origin": "p4", "inputs": ["review.md"]})
        rework, = sim.spawned()
        self.assertEqual(rework["phase"], "P3")
        sim.result(rework["run_id"], head=sha(2))
        again, = sim.spawned()
        self.assertEqual((again["phase"], again["round"]), ("P4", 2))
        self.assertEqual(again["inputs"]["last_reviewed_head"], sha(1))
        self.assertEqual(again["inputs"]["previous_review"], [f"{p4['run_id']}.md"])

    def test_review_needing_a_decision_at_the_cap_also_reports_the_cap(self):
        sim = Sim()
        p3, = sim.spawned()
        sim.result(p3["run_id"], head=sha(1), push="initial")
        for n in (1, 2):
            p4, = sim.spawned()
            sim.result(p4["run_id"], "changes_requested", head=sha(n))
            rework, = sim.spawned()
            sim.result(rework["run_id"], head=sha(n + 1))
        p4, = sim.spawned()
        sim.result(p4["run_id"], "needs_decision", head=sha(3), question="Keep patching?")
        halted, = sim.step()
        self.assertEqual([r["kind"] for r in halted["reasons"]], ["needs_decision", "review_cap"])

    def test_validation_problems_halt_and_keep_the_run_for_resubmission(self):
        sim = Sim()
        p3, = sim.spawned()
        sim.result(p3["run_id"], head=sha(1), push="initial", problems=["internal codes: SPEC-1"])
        self.assertEqual(sim.kinds()[-1], "result_rejected")
        self.assertIn(p3["run_id"], sim.state["active"])
        with self.assertRaises(af.FlowError):
            sim.apply({"type": "resume", "note": "x"})
        sim.result(p3["run_id"], head=sha(1), push="initial", problems=["internal codes: SPEC-1"],
                   override="false positive")
        self.assertEqual(sim.state["halt"], [])
        self.assertEqual(sim.spawned()[0]["phase"], "P4")

    def test_failed_run_retries_once_then_halts(self):
        sim = Sim()
        p3, = sim.spawned()
        sim.apply({"type": "run_failed", "run_id": p3["run_id"], "reason": "timeout"})
        retry, = sim.spawned()
        self.assertEqual(retry["run_id"], "M1-P3-2")
        sim.apply({"type": "run_failed", "run_id": retry["run_id"], "reason": "timeout"})
        self.assertEqual(sim.kinds()[-1], "run_failed")

    def test_failed_review_run_does_not_consume_a_round(self):
        sim = Sim()
        p3, = sim.spawned()
        sim.result(p3["run_id"], head=sha(1), push="initial")
        p4, = sim.spawned()
        sim.apply({"type": "run_failed", "run_id": p4["run_id"]})
        retry, = sim.spawned()
        self.assertEqual(retry["round"], 1)

    def test_unknown_run_is_refused(self):
        sim = Sim()
        with self.assertRaises(af.FlowError):
            sim.result("M1-P3-9", head=sha(1))

    def test_dependencies_hold_implementation_until_met(self):
        sim = Sim(depends_on=("M0 merged",))
        wait, = sim.step()
        self.assertIn("M0 merged", wait["reason"])
        sim.apply({"type": "dependency_met", "name": "M0 merged"})
        self.assertEqual(sim.spawned()[0]["phase"], "P3")

    def test_sibling_on_same_branch_holds_implementation(self):
        other = Sim()
        other.spawned()
        sim = Sim()
        wait, = sim.step(siblings=[("M0", other.state)])
        self.assertIn("milestone M0", wait["reason"])

    def test_sibling_verification_holds_implementation_on_the_same_checkout(self):
        other = Sim()
        other.to_review_pass()
        other.spawned()
        sim = Sim()
        wait, = sim.step(siblings=[("M0", other.state)])
        self.assertIn("milestone M0 has a P5 verification", wait["reason"])

    def test_sibling_implementation_holds_verification_on_the_same_checkout(self):
        sim = Sim()
        sim.to_review_pass()
        other = Sim()
        other.spawned()
        wait, = sim.step(siblings=[("M0", other.state)])
        self.assertEqual((wait["phase"], wait["action"]), ("P5", "wait"))
        self.assertIn("milestone M0 has an implementation", wait["reason"])

    def test_sibling_on_another_branch_and_checkout_does_not_hold(self):
        other = Sim()
        other.state["handoffs"]["implementation"]["fields"].update(branch="b2", workdir="w2")
        other.spawned()
        sim = Sim()
        self.assertEqual(sim.step(siblings=[("M0", other.state)])[0]["action"], "spawn")

    def test_changed_handoff_blocks_dispatch(self):
        sim = Sim()
        wait, = sim.step(hash_of=lambda path: "changed")
        self.assertIn("record it again", wait["reason"])

    def test_closed_milestone_refuses_events(self):
        sim = Sim()
        sim.apply({"type": "close", "note": "signed off"})
        with self.assertRaises(af.FlowError):
            sim.apply({"type": "poll", "kind": "threads", "ids": []})


class ShapeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.mdir = Path(self.tmp.name)
        (self.mdir / "report.md").write_text("ok", encoding="utf-8")
        self.sim = Sim()
        self.sim.to_review_pass()
        self.run, = self.sim.spawned()
        self.active = self.sim.state["active"][self.run["run_id"]]

    def tearDown(self):
        self.tmp.cleanup()

    def check(self, **env):
        envelope = {"run_id": self.run["run_id"], "phase": "P5", "head": sha(1), "artifacts": ["report.md"], **env}
        return af.check_shape(self.sim.state, self.active, envelope, self.mdir)

    def test_completed_with_a_failing_scenario_is_rejected(self):
        problems = self.check(status="completed", scenarios={"V1": "fail"})
        self.assertTrue(any("derive fail" in p for p in problems), problems)

    def test_missing_scenario_is_rejected(self):
        problems = self.check(status="completed", scenarios={})
        self.assertTrue(any("V1" in p for p in problems), problems)

    def test_fail_without_route_is_rejected(self):
        problems = self.check(status="changes_requested", scenarios={"V1": "fail"})
        self.assertTrue(any("route" in p for p in problems), problems)

    def test_unknown_head_and_missing_artifact_are_rejected(self):
        problems = self.check(status="completed", scenarios={"V1": "pass"}, head=sha(7), artifacts=["nope.md"])
        self.assertTrue(any("not a head" in p for p in problems), problems)
        self.assertTrue(any("nope.md" in p for p in problems), problems)

    def test_valid_pass_has_no_problems(self):
        self.assertEqual(self.check(status="completed", scenarios={"V1": "pass"}), [])

    def test_review_needing_a_decision_checks_the_head_and_artifacts_it_names(self):
        def check(**env):
            envelope = {"run_id": "M1-P4-1", "phase": "P4", "status": "needs_decision", "question": "Which?", **env}
            return af.check_shape(self.sim.state, {"phase": "P4"}, envelope, self.mdir)
        self.assertEqual(check(), [])
        self.assertEqual(check(head=sha(1), artifacts=["report.md"]), [])
        problems = check(head=sha(7), artifacts=["nope.md"])
        self.assertTrue(any("not a head" in p for p in problems), problems)
        self.assertTrue(any("nope.md" in p for p in problems), problems)


class FrontmatterTests(unittest.TestCase):
    def test_scalars_inline_and_block_lists(self):
        text = "---\nbranch: dev/x\nworkdir: D:\\repo\\wt\ndepends_on: none\nauto: [V1, V2]\nmanual:\n  - V3\n---\n# Body"
        data = af.parse_frontmatter(text)
        self.assertEqual(data["branch"], "dev/x")
        self.assertEqual(data["workdir"], "D:\\repo\\wt")
        self.assertEqual(data["depends_on"], [])
        self.assertEqual(data["auto"], ["V1", "V2"])
        self.assertEqual(data["manual"], ["V3"])


class FakeGit:
    """In-memory stand-in for af.Git, so the unit tests launch no git process.

    It models one clone: an object store, local branches, the checked-out
    branch, the remote's branches and the remote-tracking refs that fetch and
    push update. A patch id is derived from each commit's (path, old, new)
    changes, so a rebase that replays the same changes keeps its patch ids.
    test_artifex_git_integration.py checks the real adapter against git.
    """

    def __init__(self):
        self.commits = {}
        self.order = []
        self.branches = {}
        self.origin = {}
        self.tracking = {}
        self.head = "main"
        self.commit("app.py", "a = 1\n", "base")
        self.push("main")
        self.branch("feature")

    # Builder API used by the tests -------------------------------------------

    def _add(self, parents, message, tree, conflict=False):
        sha_ = hashlib.sha1(f"{len(self.order)}:{message}:{parents}".encode()).hexdigest()
        before = self.commits[parents[0]]["tree"] if parents else {}
        changes = {p: (before.get(p), tree.get(p)) for p in set(before) | set(tree) if before.get(p) != tree.get(p)}
        self.commits[sha_] = {"parents": list(parents), "message": message, "tree": tree,
                              "changes": changes, "conflict": conflict}
        self.order.append(sha_)
        self.branches[self.head] = sha_
        return sha_

    def tip(self):
        return self.branches.get(self.head)

    def commit(self, path, text, message):
        tip = self.tip()
        tree = dict(self.commits[tip]["tree"]) if tip else {}
        tree[path] = text
        return self._add([tip] if tip else [], message, tree)

    def checkout(self, name):
        if name not in self.branches:
            raise AssertionError(f"no branch {name}")
        self.head = name

    def branch(self, name, start=None):
        self.branches[name] = self._must(start) if start else self.tip()
        self.head = name

    def push(self, branch, src=None, force=False):
        new = self.branches[src or branch]
        old = self.origin.get(branch)
        if old and not force and not self.is_ancestor(old, new):
            raise AssertionError(f"non-fast-forward push to {branch}")
        self.origin[branch] = self.tracking[branch] = new

    def merge(self, branch, resolution=None):
        """Merge branch into the current one; resolution maps each conflicting path to its resolved text."""
        ours, theirs = self.tip(), self._must(branch)
        base = self.commits[self.merge_base(ours, theirs)]["tree"]
        ours_tree, theirs_tree = self.commits[ours]["tree"], self.commits[theirs]["tree"]
        tree, conflicts = dict(ours_tree), []
        for path in set(base) | set(theirs_tree):
            if theirs_tree.get(path) == base.get(path):
                continue
            if ours_tree.get(path) not in (base.get(path), theirs_tree.get(path)):
                conflicts.append(path)
            tree[path] = theirs_tree.get(path)
        if sorted(conflicts) != sorted(resolution or {}):
            raise AssertionError(f"conflicts {sorted(conflicts)} need a resolution, got {sorted(resolution or {})}")
        tree.update(resolution or {})
        return self._add([ours, theirs], f"Merge branch '{branch}'", tree, conflict=bool(conflicts))

    def rebase(self, onto):
        replay = [c for c in reversed(self._range(onto, self.tip())) if len(self.commits[c]["parents"]) < 2]
        self.branches[self.head] = self._must(onto)
        for old in replay:
            tree = dict(self.commits[self.tip()]["tree"])
            for path, (before, after) in self.commits[old]["changes"].items():
                if tree.get(path) != before:
                    raise AssertionError(f"rebase conflict in {path}")
                tree[path] = after
            self._add([self.tip()], self.commits[old]["message"], tree)
        return self.tip()

    # af.Git interface ---------------------------------------------------------

    def _resolve(self, ref):
        if ref in self.commits:
            return ref
        for prefix, refs in (("refs/heads/", self.branches), ("refs/remotes/origin/", self.tracking),
                             ("origin/", self.tracking), ("", self.branches)):
            if ref.startswith(prefix) and ref[len(prefix):] in refs:
                return refs[ref[len(prefix):]]
        return None

    def _must(self, ref):
        sha_ = self._resolve(ref)
        if sha_ is None:
            raise af.GitError(f"unknown revision {ref}")
        return sha_

    def _reach(self, ref):
        seen, stack = set(), [self._must(ref)]
        while stack:
            c = stack.pop()
            if c not in seen:
                seen.add(c)
                stack.extend(self.commits[c]["parents"])
        return seen

    def _range(self, old, new, exclude=None):
        """old..new (minus exclude), newest first like rev-list."""
        hide = self._reach(old) | (self._reach(exclude) if exclude else set())
        return sorted(self._reach(new) - hide, key=self.order.index, reverse=True)

    def _is_merge(self, c):
        return len(self.commits[c]["parents"]) > 1

    def is_ancestor(self, older, newer) -> bool:
        a, b = self._resolve(older), self._resolve(newer)
        return a is not None and b is not None and a in self._reach(b)

    def commit_exists(self, sha_) -> bool:
        return sha_ in self.commits

    def patch_ids(self, base, tip) -> list:
        return sorted(hashlib.sha1(repr(sorted(self.commits[c]["changes"].items())).encode()).hexdigest()
                      for c in self._range(base, tip) if not self._is_merge(c))

    def paths(self, commit) -> list:
        return [] if self._is_merge(commit) else sorted(self.commits[commit]["changes"])

    def fetch(self, *refs, check=True):
        for ref in refs:
            if ref in self.origin:
                self.tracking[ref] = self.origin[ref]
            elif check:
                raise af.GitError(f"couldn't find remote ref {ref}")

    def rev_parse(self, ref, verify=False) -> str:
        sha_ = self._resolve(ref)
        if sha_ is None and not verify:
            raise af.GitError(f"unknown revision {ref}")
        return sha_ or ""

    def merge_base(self, a, b) -> str:
        common = self._reach(a) & self._reach(b)
        if not common:
            raise af.GitError(f"no merge base for {a} and {b}")
        return max(common, key=self.order.index)

    def merges_between(self, old, new) -> list:
        return [c for c in self._range(old, new) if self._is_merge(c)]

    def remerge_diff(self, merge) -> str:
        return "conflict resolution\n" if self.commits[merge]["conflict"] else ""

    def own_commits(self, old, new, target_ref) -> list:
        return [c for c in self._range(old, new, exclude=target_ref) if not self._is_merge(c)]

    def count_between(self, base, tip) -> int:
        return len(self._range(base, tip))

    def messages(self, base, tip) -> str:
        return "\n\n".join(self.commits[c]["message"] for c in self._range(base, tip))

    def diff(self, base, tip) -> str:
        old, new = self.commits[self._must(base)]["tree"], self.commits[self._must(tip)]["tree"]
        lines = []
        for path in sorted(p for p in set(old) | set(new) if old.get(p) != new.get(p)):
            before, after = (old.get(path) or "").splitlines(), (new.get(path) or "").splitlines()
            lines += [f"--- a/{path}", f"+++ b/{path}"]
            lines += ["-" + line for line in before if line not in after]
            lines += ["+" + line for line in after if line not in before]
        return "\n".join(lines)


class FakeGitTests(unittest.TestCase):
    """The fake's own semantics, where the router tests lean on them."""

    def test_rebase_keeps_patch_ids_and_a_changed_patch_does_not(self):
        repo = FakeGit()
        old = repo.commit("feature.py", "x = 1\n", "feature")
        before = repo.patch_ids("main", old)
        repo.checkout("main")
        repo.commit("other.py", "y = 1\n", "unrelated")
        repo.checkout("feature")
        new = repo.rebase("main")
        self.assertNotEqual(old, new)
        self.assertEqual(repo.patch_ids("main", new), before)
        repo.commit("feature.py", "x = 2\n", "change")
        self.assertNotEqual(repo.patch_ids("main", repo.tip()), before)

    def test_push_updates_origin_and_tracking_and_refuses_non_fast_forward(self):
        repo = FakeGit()
        head = repo.commit("feature.py", "x = 1\n", "feature")
        self.assertEqual(repo.rev_parse("origin/feature", verify=True), "")
        repo.push("feature")
        self.assertEqual(repo.rev_parse("origin/feature"), head)
        repo.branch("other", "main")
        repo.commit("other.py", "y = 1\n", "unrelated")
        with self.assertRaises(AssertionError):
            repo.push("feature", src="other")
        with self.assertRaises(af.GitError):
            repo.fetch("missing")


class GitClassifyTests(unittest.TestCase):
    def setUp(self):
        self.repo = FakeGit()
        self.old = self.repo.commit("feature.py", "x = 1\n", "feature")

    def classify(self, new):
        return af.classify_push(self.repo, self.old, new, "main", af.DEFAULT_DOC_PATTERNS)["class"]

    def test_docs_only(self):
        self.assertEqual(self.classify(self.repo.commit("docs/guide.md", "hi\n", "docs")), "docs")

    def test_code(self):
        self.assertEqual(self.classify(self.repo.commit("feature.py", "x = 2\n", "fix")), "code")

    def test_no_new_commits(self):
        self.assertEqual(self.classify(self.old), "none")

    def test_rebase_with_unchanged_patches(self):
        self.repo.checkout("main")
        self.repo.commit("other.py", "y = 1\n", "unrelated")
        self.repo.checkout("feature")
        self.assertEqual(self.classify(self.repo.rebase("main")), "rebase")

    def test_clean_merge_of_target(self):
        self.repo.checkout("main")
        self.repo.commit("other.py", "y = 1\n", "unrelated")
        self.repo.checkout("feature")
        self.assertEqual(self.classify(self.repo.merge("main")), "merge")

    def test_merge_with_conflict_resolution_is_code(self):
        self.repo.checkout("main")
        self.repo.commit("feature.py", "x = 'main'\n", "conflicting")
        self.repo.checkout("feature")
        merge = self.repo.merge("main", resolution={"feature.py": "x = 'resolved'\n"})
        self.assertEqual(self.classify(merge), "code")

    def test_internal_code_hits_in_message_and_added_lines(self):
        new = self.repo.commit("feature.py", "x = 1  # covers VER-12\n", "implement SPEC-3")
        self.assertEqual(af.internal_code_hits(self.repo, self.old, new, af.DEFAULT_CODE_PATTERNS),
                         ["SPEC-3", "VER-12"])


class CliTests(unittest.TestCase):
    """End to end through main(), for commands that never reach git: the handoff's workdir doesn't exist."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.mdir = root / "initiative" / "milestones" / "M1"
        self.mdir.mkdir(parents=True)
        self.work = root / "work"
        (self.mdir / "implementation-handoff.md").write_text(
            f"---\nbranch: feature\nworkdir: {self.work}\ntarget: main\ndepends_on: none\n---\n# Handoff\n",
            encoding="utf-8")

    def cli(self, *args, expect=0):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = af.main([*args[:1], "--dir", str(self.mdir), "--host", getattr(self, "host", "other"), *args[1:]])
        self.assertEqual(code, expect, err.getvalue())
        return json.loads(out.getvalue()) if expect == 0 and args[0] != "status" else out.getvalue()

    def result_file(self, run_id, **env):
        path = self.mdir / "results" / f"{run_id}.json"
        path.write_text(json.dumps({"run_id": run_id, **env}), encoding="utf-8")
        return str(path)

    def test_init_takes_no_track_and_stores_none(self):
        self.cli("init", "--milestone", "M1", "--ticket", "T-1")
        event = json.loads((self.mdir / "run.jsonl").read_text(encoding="utf-8").splitlines()[0])
        self.assertNotIn("track", event)
        self.assertNotIn("track", af.new_state())

    def test_an_old_log_with_track_folds_and_reports_the_same_status(self):
        self.cli("init", "--milestone", "M1", "--ticket", "T-1")
        plain = self.cli("status")
        lines = (self.mdir / "run.jsonl").read_text(encoding="utf-8").splitlines()
        old = json.loads(lines[0])
        old["track"] = "bug"
        other = self.mdir.parent / "M2"
        other.mkdir()
        (other / "run.jsonl").write_text(json.dumps(old, sort_keys=True) + "\n", encoding="utf-8")
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(af.main(["status", "--dir", str(other)]), 0, err.getvalue())
        self.assertEqual(out.getvalue(), plain)
        self.assertNotIn("track", af.fold(af.read_events(other)))

    def test_modified_handoff_blocks_dispatch_until_recorded_again(self):
        self.cli("init", "--milestone", "M1", "--ticket", "T-1")
        handoff = self.mdir / "implementation-handoff.md"
        self.cli("handoff", "--kind", "implementation", str(handoff), "--dry-run")
        handoff.write_text(handoff.read_text(encoding="utf-8") + "\nchanged\n", encoding="utf-8")
        self.assertEqual(self.cli("next")["actions"][0]["action"], "wait")
        out = self.cli("handoff", "--kind", "implementation", str(handoff))
        self.assertEqual(out["actions"][0]["action"], "spawn")

    def test_umbrella_session_is_logged_with_a_timestamp(self):
        self.cli("init", "--milestone", "M1", "--ticket", "T-1", "--umbrella-session", "s1")
        self.cli("event", "umbrella", "--session", "s2")
        events = af.read_events(self.mdir)
        self.assertEqual(events[0]["umbrella_session"], "s1")
        self.assertEqual((events[1]["type"], events[1]["session"]), ("umbrella", "s2"))
        self.assertTrue(events[1]["ts"])

    def test_errors_exit_2_without_recording(self):
        self.cli("init", "--milestone", "M1", "--ticket", "T-1")
        before = (self.mdir / "run.jsonl").read_text(encoding="utf-8")
        self.cli("event", "resume", "--note", "x", expect=2)
        self.assertEqual((self.mdir / "run.jsonl").read_text(encoding="utf-8"), before)

    def test_placeholder_handoff_waits_for_context_then_spawns_with_it(self):
        (self.mdir / "implementation-handoff.md").write_text(
            "---\nbranch: TBD\nworkdir: <confirmed by the user>\ntarget: main\ndepends_on: none\n---\n",
            encoding="utf-8")
        self.cli("init", "--milestone", "M1", "--ticket", "T-1")
        out = self.cli("handoff", "--kind", "implementation", str(self.mdir / "implementation-handoff.md"))
        self.assertEqual(out["checkpoints"][-1]["open"], ["branch", "workdir"])
        self.assertEqual(out["actions"][0]["action"], "wait")
        out = self.cli("event", "context", "--branch", "feature", "--workdir", str(self.work))
        p3 = out["actions"][0]
        self.assertEqual(p3["action"], "spawn")
        self.assertEqual(p3["inputs"]["handoff_context"], {"branch": "feature", "workdir": str(self.work)})

    def test_dir_is_accepted_before_or_after_the_event_name(self):
        self.cli("init", "--milestone", "M1", "--ticket", "T-1")
        p3 = self.cli("handoff", "--kind", "implementation",
                      str(self.mdir / "implementation-handoff.md"))["actions"][0]
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = af.main(["event", "started", "--run-id", p3["run_id"], "--dir", str(self.mdir)])
        self.assertEqual(code, 0, err.getvalue())
        self.assertEqual(json.loads(out.getvalue())["checkpoints"][-1]["kind"], "started")
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                af.main(["event", "started", "--run-id", p3["run_id"]])

    def test_first_handoff_suggests_compacting_the_umbrella(self):
        self.cli("init", "--milestone", "M1", "--ticket", "T-1")
        handoff = str(self.mdir / "implementation-handoff.md")
        compact = [c for c in self.cli("handoff", "--kind", "implementation", handoff)["checkpoints"]
                   if c["kind"] == "compact_umbrella"]
        self.assertTrue(compact and compact[0]["post"])
        again = self.cli("handoff", "--kind", "implementation", handoff)["checkpoints"]
        self.assertNotIn("compact_umbrella", [c["kind"] for c in again])

    def test_invalid_verification_frontmatter_never_records_a_handoff(self):
        self.cli("init", "--milestone", "M1", "--ticket", "T-1")
        path = self.mdir / "verification-handoff.md"
        before = (self.mdir / "run.jsonl").read_bytes()
        for text in ("# Missing frontmatter", "---\nauto_agnet: [A]\n---\n",
                     "---\nauto_agent: [A]\nmanual_agent: [A]\nmanual_user: []\n---\n"):
            path.write_text(text, encoding="utf-8")
            self.cli("handoff", "--kind", "verification", str(path), expect=2)
            self.assertEqual((self.mdir / "run.jsonl").read_bytes(), before)

    def test_runs_report_lists_agent_ids_and_windows(self):
        self.cli("init", "--milestone", "M1", "--ticket", "T-1", "--umbrella-session", "u1")
        p3 = self.cli("handoff", "--kind", "implementation",
                      str(self.mdir / "implementation-handoff.md"))["actions"][0]
        self.cli("event", "started", "--run-id", p3["run_id"], "--agent", "agent-abc")
        self.cli("event", "umbrella", "--session", "u2")
        report = self.cli("runs")
        run = report["runs"][p3["run_id"]]
        self.assertEqual((run["phase"], run["agent"], run["ended"]), ("P3", "agent-abc", None))
        self.assertTrue(run["dispatched"] and run["started"])
        self.assertEqual([u["session"] for u in report["umbrella"]], ["u1", "u2"])
        self.assertEqual(report["umbrella"][0]["to"], report["umbrella"][1]["from"])
        self.assertEqual(report["runs_without_agent_id"], [])


class CliGitTests(unittest.TestCase):
    """End to end through main(), with FakeGit as the implementation workdir's repository."""

    cli = CliTests.cli
    result_file = CliTests.result_file

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.work = root / "work"
        self.work.mkdir()
        self.repo = FakeGit()

        def open_repo(workdir):
            self.assertEqual(Path(workdir), self.work)
            return self.repo

        self.enterContext(patch.object(af, "Git", open_repo))
        self.mdir = root / "initiative" / "milestones" / "M1"
        self.mdir.mkdir(parents=True)
        (self.mdir / "implementation-handoff.md").write_text(
            f"---\nbranch: feature\nworkdir: {self.work}\ntarget: main\ndepends_on: none\n---\n# Handoff\n",
            encoding="utf-8")

    def test_init_handoff_result_routes_to_review(self):
        self.cli("init", "--milestone", "M1", "--ticket", "T-1")
        out = self.cli("handoff", "--kind", "implementation", str(self.mdir / "implementation-handoff.md"))
        p3 = out["actions"][0]
        self.assertEqual(p3["action"], "spawn")
        self.assertTrue(Path(p3["result_path"]).is_absolute())

        head = self.repo.commit("feature.py", "x = 1\n", "feature")
        self.repo.push("feature")
        out = self.cli("result", self.result_file(p3["run_id"], phase="P3", status="completed", head=head,
                                               pr_url="https://example/pr/1"))
        self.assertEqual([c["kind"] for c in out["checkpoints"]], ["pr_opened"])
        self.assertEqual(out["actions"][0]["phase"], "P4")
        self.assertIn("Active runs: M1-P4-1 (P4, not confirmed started)", self.cli("status"))

    def test_unpushed_head_and_internal_codes_are_rejected(self):
        self.cli("init", "--milestone", "M1", "--ticket", "T-1")
        p3 = self.cli("handoff", "--kind", "implementation",
                      str(self.mdir / "implementation-handoff.md"))["actions"][0]
        self.repo.push("feature")
        head = self.repo.commit("feature.py", "x = 1\n", "implement SPEC-3")
        out = self.cli("result", self.result_file(p3["run_id"], phase="P3", status="completed", head=head,
                                               pr_url="https://example/pr/1"))
        problems = out["checkpoints"][0]["problems"]
        self.assertTrue(any("not the reported" in p for p in problems), problems)
        self.assertTrue(any("SPEC-3" in p for p in problems), problems)
        self.assertEqual(out["actions"][0]["action"], "halted")

    def blocked_p3(self):
        self.cli("init", "--milestone", "M1", "--ticket", "T-1")
        p3 = self.cli("handoff", "--kind", "implementation",
                      str(self.mdir / "implementation-handoff.md"))["actions"][0]
        self.cli("event", "started", "--run-id", p3["run_id"])
        head = self.repo.commit("feature.py", "x = 1\n", "feature")
        self.repo.push("feature")
        out = self.cli("result", self.result_file(p3["run_id"], phase="P3", status="blocked", head=head,
                                               summary="pushed; gh is not authenticated, no PR"))
        self.assertEqual(out["actions"][0]["action"], "halted")
        return p3["run_id"], head

    def test_umbrella_completes_a_blocked_run_and_review_starts(self):
        run_id, head = self.blocked_p3()
        out = self.cli("event", "complete", "--run-id", run_id, "--head", head,
                       "--pr-url", "https://example/pr/1", "--note", "user opened the PR")
        self.assertIn("pr_opened", [c["kind"] for c in out["checkpoints"]])
        self.assertEqual((out["actions"][0]["action"], out["actions"][0]["phase"]), ("spawn", "P4"))
        self.assertEqual(af.read_events(self.mdir)[-2]["push"], {"class": "initial"})

    def test_complete_refuses_a_head_that_is_not_on_the_remote(self):
        run_id, _ = self.blocked_p3()
        local = self.repo.commit("feature.py", "x = 2\n", "not pushed")
        self.cli("event", "complete", "--run-id", run_id, "--head", local,
                 "--pr-url", "https://example/pr/1", "--note", "x", expect=2)
        self.cli("event", "complete", "--run-id", run_id, "--head", local, "--pr-url", "https://example/pr/1",
                 "--note", "x", "--override", "user pushes it next")

    def test_local_target_ahead_of_origin_halts_before_implementation(self):
        self.repo.checkout("main")
        self.repo.commit("local.py", "z = 1\n", "unpushed on the target")
        self.repo.checkout("feature")
        self.cli("init", "--milestone", "M1", "--ticket", "T-1")
        out = self.cli("handoff", "--kind", "implementation", str(self.mdir / "implementation-handoff.md"))
        held = [c for c in out["checkpoints"] if c["kind"] == "target_unpushed"]
        self.assertEqual(held[0]["commits"], 1)
        self.assertEqual(out["actions"][0]["action"], "halted")
        out = self.cli("event", "resume", "--note", "user accepts the extra commit in this PR")
        self.assertEqual((out["actions"][0]["action"], out["actions"][0]["phase"]), ("spawn", "P3"))

    def test_p3_waits_for_delivery_authorization_then_carries_it(self):
        import artifex_state as st
        initiative = self.mdir.parent.parent
        with contextlib.redirect_stdout(io.StringIO()):
            st.main(["--dir", str(initiative), "init", "--mode", "project", "--mode-source", "explicit",
                     "--request", "/artifex project T-1"])
        self.cli("init", "--milestone", "M1", "--ticket", "T-1")
        wait = self.cli("handoff", "--kind", "implementation", str(self.mdir / "implementation-handoff.md"))
        self.assertEqual(wait["actions"][0]["action"], "wait")
        self.assertIn("delivery authorization", wait["actions"][0]["reason"])
        with contextlib.redirect_stdout(io.StringIO()):
            st.main(["--dir", str(initiative), "delivery", "--status", "authorized",
                     "--question", "May sub agents branch, commit, push and open the PR?", "--response", "Yes"])
        p3 = self.cli("next")["actions"][0]
        self.assertEqual(p3["action"], "spawn")
        self.assertEqual(p3["inputs"]["delivery_authorization"]["response"], "Yes")
        head = self.repo.commit("feature.py", "x = 1\n", "feature")
        self.repo.push("feature")
        p4 = self.cli("result", self.result_file(p3["run_id"], phase="P3", status="completed", head=head,
                                              pr_url="https://example/pr/1"))["actions"][0]
        self.assertNotIn("delivery_authorization", p4["inputs"])

    def declined_delivery(self):
        import artifex_state as st
        initiative = self.mdir.parent.parent
        with contextlib.redirect_stdout(io.StringIO()):
            st.main(["--dir", str(initiative), "init", "--mode", "project", "--mode-source", "explicit",
                     "--request", "/artifex project T-1"])
            st.main(["--dir", str(initiative), "delivery", "--status", "declined",
                     "--question", "May sub agents branch, commit, push and open the PR?", "--response", "No"])
        self.cli("init", "--milestone", "M1", "--ticket", "T-1")
        return self.cli("handoff", "--kind", "implementation", str(self.mdir / "implementation-handoff.md"))

    def test_declined_delivery_is_completed_by_hand_and_review_starts(self):
        wait = self.declined_delivery()["actions"][0]
        self.assertEqual(wait["action"], "wait")
        self.assertIn("no --run-id", wait["reason"])
        head = self.repo.commit("feature.py", "x = 1\n", "feature")
        self.repo.push("feature")
        out = self.cli("event", "complete", "--head", head, "--pr-url", "https://example/pr/1",
                       "--note", "user pushed and opened the PR")
        self.assertIn("pr_opened", [c["kind"] for c in out["checkpoints"]])
        self.assertEqual((out["actions"][0]["action"], out["actions"][0]["phase"]), ("spawn", "P4"))
        self.assertEqual(out["actions"][0]["run_id"], "M1-P4-1")
        self.cli("event", "complete", "--head", head, "--note", "again", expect=2)

    def test_declined_delivery_completion_refuses_an_unpushed_head(self):
        self.declined_delivery()
        head = self.repo.commit("feature.py", "x = 1\n", "feature")
        self.cli("event", "complete", "--head", head, "--pr-url", "https://example/pr/1", "--note", "x", expect=2)

    def test_new_categories_route_through_cli_with_explicit_manual_trigger(self):
        old_id, head = self.to_p5()
        path = self.mdir / "verification-handoff.md"
        path.write_text("---\nauto_agent: [A] # automatic\nmanual_agent: [M]\nmanual_user: [U]\n---\n",
                        encoding="utf-8")
        held = self.cli("handoff", "--kind", "verification", str(path))
        self.assertFalse(any(a["action"] == "spawn" for a in held["actions"]))
        new = self.cli("event", "run-failed", "--run-id", old_id, "--reason", "confirmed not running")
        p5, = [a for a in new["actions"] if a["action"] == "spawn"]
        self.assertEqual(p5["inputs"]["scenarios"], ["A"])
        self.assertEqual(p5["inputs"]["verification_handoff"],
                         "verification-handoff.md@" + af.file_sha(path)[:12])
        (self.mdir / "p5.md").write_text("pass\n", encoding="utf-8")
        result = self.cli("result", self.result_file(p5["run_id"], phase="P5", status="completed", head=head,
                                                   scenarios={"A": "pass"}, artifacts=["p5.md"]))
        self.assertFalse(any(a["action"] == "spawn" for a in result["actions"]))
        trigger = self.cli("event", "trigger-p6")
        p6, = [a for a in trigger["actions"] if a["action"] == "spawn"]
        self.assertEqual(p6["inputs"]["scenario_groups"],
                         {"auto_agent": [], "manual_agent": ["M"], "manual_user": ["U"]})

    def to_p5(self):
        """Implementation, a passing review and a P5 spawn on the pushed feature head."""
        self.cli("init", "--milestone", "M1", "--ticket", "T-1")
        p3 = self.cli("handoff", "--kind", "implementation",
                      str(self.mdir / "implementation-handoff.md"))["actions"][0]
        head = self.repo.commit("feature.py", "x = 1\n", "feature")
        self.repo.push("feature")
        p4 = self.cli("result", self.result_file(p3["run_id"], phase="P3", status="completed", head=head,
                                              pr_url="https://example/pr/1"))["actions"][0]
        (self.mdir / "review.md").write_text("ok\n", encoding="utf-8")
        self.cli("result", self.result_file(p4["run_id"], phase="P4", status="completed", head=head,
                                         artifacts=["review.md"]))
        handoff = self.mdir / "verification-handoff.md"
        handoff.write_text("---\nauto: [V1]\nmanual: []\n---\n# Verify\n", encoding="utf-8")
        p5 = self.cli("handoff", "--kind", "verification", str(handoff))["actions"][0]
        self.assertEqual(p5["phase"], "P5")
        return p5["run_id"], head

    def failing_p5(self, run_id, head, pushed):
        (self.mdir / "p5.md").write_text("fail\n", encoding="utf-8")
        return self.cli("result", self.result_file(run_id, phase="P5", status="changes_requested", head=head,
                                                 pushed_head=pushed, scenarios={"V1": "fail"}, route="P3",
                                                 artifacts=["p5.md"]))

    def test_failing_p5_push_is_git_checked(self):
        cases = []
        run_id, head = self.to_p5()
        unpushed = self.repo.commit("test_feature.py", "assert False\n", "failing test")
        cases.append(("unpushed", unpushed, "not the reported"))
        self.repo.branch("other", "main")
        stray = self.repo.commit("other.py", "y = 1\n", "unrelated")
        self.repo.push("feature", src="other", force=True)
        cases.append(("non-descendant", stray, "does not descend"))
        for name, pushed, expected in cases:
            out = self.failing_p5(run_id, head, pushed)
            problems = out["checkpoints"][0].get("problems", [])
            self.assertTrue(any(expected in p for p in problems), (name, problems))
            self.assertEqual(out["actions"][0]["action"], "halted", name)

    def replace_verification(self, auto):
        handoff = self.mdir / "verification-handoff.md"
        handoff.write_text(f"---\nauto: {auto}\nmanual: []\n---\n# Verify\n", encoding="utf-8")
        self.cli("handoff", "--kind", "verification", str(handoff))
        (self.mdir / "p5.md").write_text("pass\n", encoding="utf-8")

    def old_p5_pass_is_rerouted(self, auto, expected):
        run_id, head = self.to_p5()
        self.replace_verification(auto)
        out = self.cli("result", self.result_file(run_id, phase="P5", status="completed", head=head,
                                               scenarios={"V1": "pass"}, artifacts=["p5.md"]))
        self.assertEqual([c["kind"] for c in out["checkpoints"]], ["p5_obsolete"])
        rerun = out["actions"][0]
        self.assertEqual((rerun["action"], rerun["phase"], rerun["inputs"]["scenarios"]), ("spawn", "P5", expected))

    def test_scenario_added_while_p5_runs_reroutes_the_old_result(self):
        self.old_p5_pass_is_rerouted("[V1, V2]", ["V1", "V2"])

    def test_scenario_renamed_while_p5_runs_reroutes_the_old_result(self):
        self.old_p5_pass_is_rerouted("[V1b]", ["V1b"])

    def test_old_run_still_answers_its_own_scenarios(self):
        run_id, head = self.to_p5()
        self.replace_verification("[V1, V2]")
        out = self.cli("result", self.result_file(run_id, phase="P5", status="completed", head=head,
                                               scenarios={}, artifacts=["p5.md"]))
        problems = out["checkpoints"][0]["problems"]
        self.assertIn("no result for scenario(s): V1", problems)

    def test_blocked_p5_with_a_push_but_no_head_is_rejected_not_crashed(self):
        run_id, head = self.to_p5()
        pushed = self.repo.commit("test_feature.py", "assert True\n", "test")
        self.repo.push("feature")
        out = self.cli("result", self.result_file(run_id, phase="P5", status="blocked", pushed_head=pushed,
                                               summary="pushed tests; staging is down"))
        problems = out["checkpoints"][0]["problems"]
        self.assertTrue(any("names the head its tests ran on" in p for p in problems), problems)
        self.assertEqual(out["actions"][0]["action"], "halted")
        out = self.cli("result", self.result_file(run_id, phase="P5", status="blocked", head=head,
                                               pushed_head=pushed, summary="pushed tests; staging is down"))
        self.assertEqual(out["actions"][0]["reasons"][-1]["kind"], "blocked")

    def test_failing_p5_push_with_internal_codes_is_rejected(self):
        run_id, head = self.to_p5()
        pushed = self.repo.commit("test_feature.py", "assert False\n", "test for SPEC-3")
        self.repo.push("feature")
        problems = self.failing_p5(run_id, head, pushed)["checkpoints"][0]["problems"]
        self.assertTrue(any("SPEC-3" in p for p in problems), problems)


class CodexSessionTests(unittest.TestCase):
    cli = CliTests.cli
    result_file = CliTests.result_file
    host = "codex"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "initiative"
        self.mdir = self.root / "milestones" / "M1"
        self.mdir.mkdir(parents=True)
        self.authorization = {"status": "authorized", "session_creation": "authorized",
                              "question": "May I create phase and replacement sessions and coordinate?",
                              "response": "Yes, for this initiative.", "source": "human umbrella turn",
                              "umbrella_route": "umbrella-original", "date": "2026-11-13"}
        self.save_consent(self.authorization)
        self.enterContext(patch.object(af, "target_ahead", return_value=None))
        self.enterContext(patch.object(af, "check_git", return_value=([], {"class": "initial"})))
        self.cli("init", "--milestone", "M1", "--ticket", "T-1", "--umbrella-session", "umbrella-original")
        self.impl = self.mdir / "implementation-handoff.md"
        self.impl.write_text("---\nbranch: b\nworkdir: w\ntarget: main\n---\n", encoding="utf-8")

    def save_consent(self, consent):
        (self.root / "state.json").write_text(json.dumps({"consent": consent, "delivery": {
            "status": "authorized", "question": "May agents push?", "response": "Yes."}}), encoding="utf-8")

    def start(self):
        return self.cli("handoff", "--kind", "implementation", str(self.impl))["actions"][0]

    def exercise_phases(self, expected_action, three_categories=False):
        action = self.start()
        verification = self.mdir / "verification-handoff.md"
        fields = ("---\nauto_agent: [V1]\nmanual_agent: [V2]\nmanual_user: [V3]\n---\n"
                  if three_categories else "---\nauto: [V1]\nmanual: [V2]\n---\n")
        verification.write_text(fields, encoding="utf-8")
        self.cli("handoff", "--kind", "verification", str(verification))
        for phase in ("P3", "P4", "P5", "P6"):
            with self.subTest(phase=phase):
                self.assertEqual((action["action"], action["phase"]), (expected_action, phase))
                if expected_action == "create_session":
                    self.assertEqual(action["tool"], "mcp__codex_app__create_thread")
                    self.assertEqual(action["report_to"]["threadId"], "umbrella-original")
                    self.assertIn("send_message_to_thread", action["prompt"])
                else:
                    self.assertIsNone(action["tool"])
                    self.assertNotIn("report_to", action)
                    self.assertIn("manual relay", action["prompt"])
                    self.assertNotIn("send_message_to_thread", action["prompt"])
                self.assertIn(self.authorization["question"], action["prompt"])
                self.assertIn(self.authorization["response"], action["prompt"])
                self.assertIn(action["result_path"], action["prompt"])
                self.assertIn("no further writes", action["prompt"])
                if phase in ("P5", "P6"):
                    self.assertEqual(action["long_waits"], af.LONG_WAIT_RULE)
                    self.assertIn("Long waits: One stage per run.", action["prompt"])
                else:
                    self.assertNotIn("long_waits", action)
                    self.assertNotIn("Long waits:", action["prompt"])
                self.cli("event", "started", "--run-id", action["run_id"], "--agent", phase + "-thread")
                report = self.mdir / (phase + ".md")
                report.write_text("Evidence", encoding="utf-8")
                env = {"phase": phase, "status": "completed", "head": sha(1)}
                if phase == "P3":
                    env["pr_url"] = "https://example/pr/1"
                else:
                    env["artifacts"] = [report.name]
                if phase in ("P5", "P6"):
                    expected = ["V1"] if phase == "P5" else (["V2", "V3"] if three_categories else ["V2"])
                    self.assertEqual(action["inputs"]["scenarios"], expected)
                    if three_categories:
                        self.assertEqual(action["inputs"]["scenario_groups"],
                                         {"auto_agent": ["V1"] if phase == "P5" else [],
                                          "manual_agent": ["V2"] if phase == "P6" else [],
                                          "manual_user": ["V3"] if phase == "P6" else []})
                    env["scenarios"] = {sid: "pass" for sid in expected}
                path = self.result_file(action["run_id"], **env)
                out = self.cli("result", path)
                if phase == "P5":
                    self.assertFalse(any(a["action"] in ("create_session", "manual_session", "spawn")
                                         for a in out["actions"]))
                    out = self.cli("event", "trigger-p6")
                if phase != "P6":
                    action = out["actions"][0]
        self.assertFalse(af.Session(self.mdir).state["active"])

    def test_every_codex_phase_uses_a_separate_session_and_verbatim_coordination(self):
        self.exercise_phases("create_session")

    def test_three_categories_keep_codex_sessions_and_explicit_p6_trigger(self):
        self.exercise_phases("create_session", three_categories=True)

    def test_three_categories_keep_manual_session_relay_and_explicit_p6_trigger(self):
        self.save_consent(dict(self.authorization, session_creation="declined"))
        self.exercise_phases("manual_session", three_categories=True)

    def test_old_coordination_consent_does_not_grant_session_creation(self):
        for key in ("session_creation", "question", "response"):
            with self.subTest(missing=key):
                consent = dict(self.authorization)
                del consent[key]
                self.save_consent(consent)
                action = self.start()
                self.assertEqual(action["action"], "wait")
                self.assertIn("authorization", action["reason"])
                self.assertEqual(af.Session(self.mdir).state["seq"].get("P3", 0), 0)

    def test_declined_creation_supports_manual_sessions_through_all_phases(self):
        self.save_consent(dict(self.authorization, session_creation="declined"))
        self.exercise_phases("manual_session")

    def test_declined_coordination_uses_manual_result_relay_for_all_phases(self):
        self.save_consent(dict(self.authorization, status="declined"))
        self.exercise_phases("manual_session")

    def test_reprinting_manual_handoff_does_not_dispatch_another_run(self):
        self.save_consent(dict(self.authorization, session_creation="declined"))
        first = self.start()
        repeated = self.cli("next")["actions"][0]
        self.assertEqual(repeated["action"], "manual_session")
        self.assertEqual(repeated["run_id"], first["run_id"])
        self.assertIn("unconfirmed", repeated)
        self.assertEqual(af.Session(self.mdir).state["seq"]["P3"], 1)

    def test_codex_without_initiative_state_reports_the_required_initialization(self):
        (self.root / "state.json").unlink()
        action = self.start()
        self.assertEqual(action["action"], "wait")
        self.assertIn("state.json is required", action["reason"])
        self.assertIn("artifex_state.py init", action["reason"])
        self.assertNotIn("consent --", action["reason"])
        self.assertFalse(af.Session(self.mdir).state["active"])

    def test_resume_updates_report_route_without_creating_a_second_session(self):
        first = self.start()
        repeat = self.cli("next")["actions"][0]
        self.assertEqual(repeat["run_id"], first["run_id"])
        self.assertIn("unconfirmed", repeat)
        resumed = self.cli("event", "umbrella", "--session", "umbrella-new")["actions"][0]
        self.assertEqual(resumed["report_to"]["threadId"], "umbrella-new")
        self.assertEqual(af.Session(self.mdir).state["seq"]["P3"], 1)

    def test_recording_combined_consent_releases_a_held_creation(self):
        self.save_consent({"status": "authorized", "question": "Messages?", "response": "yes"})
        self.assertEqual(self.start()["action"], "wait")
        self.save_consent(self.authorization)
        self.assertEqual(self.cli("next")["actions"][0]["action"], "create_session")

    def test_codex_creation_dry_run_does_not_record_dispatch(self):
        out = self.cli("handoff", "--kind", "implementation", str(self.impl), "--dry-run")
        self.assertEqual(out["actions"][0]["action"], "create_session")
        self.assertFalse(af.Session(self.mdir).state["active"])

    def test_review_findings_create_one_rework_session_on_duplicate_completion(self):
        p3 = self.start()
        path = self.result_file(p3["run_id"], phase="P3", status="completed", head=sha(1),
                                pr_url="https://example/pr/1")
        p4 = self.cli("result", path)["actions"][0]
        (self.mdir / "review.md").write_text("A blocking finding", encoding="utf-8")
        path = self.result_file(p4["run_id"], phase="P4", status="changes_requested", head=sha(1),
                                findings=1, artifacts=["review.md"])
        rework = self.cli("result", path)["actions"][0]
        repeat = self.cli("result", path)["actions"][0]
        self.assertEqual((rework["action"], rework["phase"]), ("create_session", "P3"))
        self.assertEqual(repeat["run_id"], rework["run_id"])
        self.assertEqual(af.Session(self.mdir).state["seq"]["P3"], 2)

    def test_detected_codex_uses_the_same_session_transport_without_override(self):
        first = self.start()
        out = io.StringIO()
        with patch.object(af, "detect_host", return_value={"host": "codex"}), contextlib.redirect_stdout(out):
            self.assertEqual(af.main(["next", "--dir", str(self.mdir)]), 0)
        repeat = json.loads(out.getvalue())["actions"][0]
        self.assertEqual((repeat["action"], repeat["run_id"]), ("create_session", first["run_id"]))

    def test_other_hosts_keep_subagent_dispatch(self):
        self.host = "claude-code"
        self.assertEqual(self.start()["action"], "spawn")


class CompletionReconciliationTests(unittest.TestCase):
    cli = CliTests.cli
    result_file = CliTests.result_file

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.mdir = Path(self.tmp.name) / "M1"
        self.mdir.mkdir()
        (self.mdir / "results").mkdir()
        session = af.Session(self.mdir, must_exist=False)
        session.record({"type": "init", "milestone": "M1", "ticket": "T-1"})
        handoff = self.mdir / "implementation-handoff.md"
        handoff.write_text("---\nbranch: b\nworkdir: w\ntarget: main\n---\n", encoding="utf-8")
        session.record({"type": "handoff", "kind": "implementation", "path": handoff.name,
                        "sha256": af.file_sha(handoff), "fields": {
                            "branch": "b", "workdir": "w", "target": "main", "depends_on": []}})
        self.p3 = session.respond(host="other")["actions"][0]
        self.cli("event", "started", "--run-id", self.p3["run_id"], "--agent", "worker")
        self.path = self.result_file(self.p3["run_id"], phase="P3", status="completed", head=sha(1),
                                     pr_url="https://example/pr/1")
        self.git_check = self.enterContext(patch.object(af, "check_git", return_value=([], {"class": "initial"})))

    def start_review(self):
        p4 = self.cli("result", self.path)["actions"][0]
        self.cli("event", "started", "--run-id", p4["run_id"], "--agent", "reviewer")
        (self.mdir / "review.md").write_text("Fix the missing check.", encoding="utf-8")
        return p4, self.result_file(p4["run_id"], phase="P4", status="changes_requested", head=sha(1),
                                    findings=1, artifacts=["review.md"])

    def test_duplicate_implementation_completion_after_resume_does_not_dispatch_twice(self):
        p4 = self.cli("result", self.path)["actions"][0]
        repeated = self.cli("result", self.path)["actions"][0]
        self.assertEqual(repeated["run_id"], p4["run_id"])
        self.assertIn("unconfirmed", repeated)
        self.cli("event", "started", "--run-id", p4["run_id"], "--agent", "reviewer")
        self.cli("event", "umbrella", "--session", "replacement")
        replay = self.cli("result", self.path)
        self.assertEqual(replay["checkpoints"], [])
        self.assertFalse(any(a["action"] == "spawn" for a in replay["actions"]))
        self.assertEqual(sum(e["type"] == "result" for e in af.read_events(self.mdir)), 1)

    def test_duplicate_review_findings_do_not_dispatch_rework_twice(self):
        _, review = self.start_review()
        result = self.cli("result", review)
        self.assertEqual(result["checkpoints"][0]["kind"], "changes_requested")
        rework = result["actions"][0]
        repeated = self.cli("result", review)["actions"][0]
        self.assertEqual(repeated["run_id"], rework["run_id"])
        self.assertIn("unconfirmed", repeated)
        self.cli("event", "started", "--run-id", rework["run_id"], "--agent", "reworker")
        replay = self.cli("result", review)
        self.assertEqual(replay["checkpoints"], [])
        self.assertFalse(any(a["action"] == "spawn" for a in replay["actions"]))
        events = af.read_events(self.mdir)
        self.assertEqual(sum(e["type"] == "result" for e in events), 2)
        self.assertEqual(sum(e["type"] == "dispatched" for e in events), 3)

    def test_changed_result_for_closed_run_is_refused_without_recording(self):
        p4, review = self.start_review()
        self.cli("result", review)
        changed = self.result_file(p4["run_id"], phase="P4", status="completed", head=sha(1), artifacts=["review.md"])
        before = af.read_events(self.mdir)
        self.cli("result", changed, expect=2)
        self.assertEqual(af.read_events(self.mdir), before)

    def test_override_accepted_result_can_be_replayed_without_revalidation(self):
        self.git_check.return_value = (["remote unavailable"], {"class": "initial"})
        first = self.cli("result", self.path, "--override", "User accepted the remote check failure")
        self.assertEqual(first["actions"][0]["phase"], "P4")
        before = af.read_events(self.mdir)
        self.git_check.reset_mock()
        replay = self.cli("result", self.path)
        self.assertEqual(replay["checkpoints"], [])
        self.assertEqual(replay["actions"][0]["run_id"], first["actions"][0]["run_id"])
        self.assertEqual(af.read_events(self.mdir), before)
        self.git_check.assert_not_called()

    def test_rejected_result_cannot_be_replayed_after_run_failed(self):
        self.git_check.return_value = (["remote unavailable"], None)
        self.assertEqual(self.cli("result", self.path)["actions"][0]["action"], "halted")
        self.cli("event", "run-failed", "--run-id", self.p3["run_id"], "--reason", "agent ended")
        before = af.read_events(self.mdir)
        self.cli("result", self.path, expect=2)
        self.assertEqual(af.read_events(self.mdir), before)


class DispatchConfirmationTests(unittest.TestCase):
    def reviewing(self):
        sim = Sim()
        p3, = sim.spawned()
        sim.result(p3["run_id"], head=sha(1), push="initial")
        p4, = sim.spawned()
        return sim, p4

    def test_phase_specific_waits_do_not_monitor_unrelated_runs(self):
        for blocker in ("dependency", "delivery", "handoff"):
            with self.subTest(blocker=blocker):
                sim, _ = self.reviewing()
                sim.apply({"type": "poll", "kind": "ci", "outcome": "failing", "head": sha(1)})
                delivery, hash_of = None, None
                if blocker == "dependency":
                    fields = dict(sim.state["handoffs"]["implementation"]["fields"], depends_on=["M0 merged"])
                    sim.apply({"type": "handoff", "kind": "implementation", "path": "implementation-handoff.md",
                               "sha256": "j" * 64, "fields": fields})
                elif blocker == "delivery":
                    delivery = {"status": "declined"}
                else:
                    hash_of = lambda path: "changed"
                action, = af.next_actions(sim.state, hash_of=hash_of, delivery=delivery)
                self.assertEqual((action["action"], action["phase"]), ("wait", "P3"))
                self.assertNotIn("await_runs", action)

    def test_running_wait_does_not_request_native_polling(self):
        sim, p4 = self.reviewing()
        sim.apply({"type": "poll", "kind": "ci", "outcome": "failing", "head": sha(1)})
        p3, = sim.spawned()
        sim.apply({"type": "started", "run_id": p3["run_id"], "agent": "ci-worker"})
        action, = sim.step()
        self.assertEqual(action["phase"], None)
        self.assertNotIn("await_runs", action)

    def test_halt_preserves_a_live_reviewer_without_dispatching_more_work(self):
        sim, p4 = self.reviewing()
        sim.apply({"type": "poll", "kind": "ci", "outcome": "failing", "head": sha(1)})
        p3, = sim.spawned()
        sim.result(p3["run_id"], "blocked", summary="Push denied")
        self.assertEqual(list(sim.state["active"]), [p4["run_id"]])
        action, = sim.step()
        self.assertEqual(action["action"], "halted")
        self.assertNotIn("await_runs", action)
        self.assertIn(p4["run_id"], af.render_status(sim.state))

    def test_unconfirmed_spawn_is_printed_again_with_the_same_run_id(self):
        sim = Sim()
        first, = sim.step(start=False)
        again, = sim.step(start=False)
        self.assertEqual(again["run_id"], first["run_id"])
        self.assertIn("unconfirmed", again)
        self.assertNotIn("unconfirmed", first)
        self.assertEqual(sim.state["seq"]["P3"], 1)
        sim.apply({"type": "started", "run_id": first["run_id"]})
        self.assertEqual(sim.step()[0]["action"], "wait")

    def test_reprinted_review_keeps_its_round(self):
        sim = Sim()
        p3, = sim.spawned()
        sim.result(p3["run_id"], head=sha(1), push="initial")
        p4, = sim.step(start=False)
        again, = sim.step(start=False)
        self.assertEqual((again["round"], sim.state["review"]["rounds"]), (1, 1))

    def test_spawn_that_never_happened_is_retried_through_run_failed(self):
        sim = Sim()
        p3, = sim.step(start=False)
        sim.apply({"type": "run_failed", "run_id": p3["run_id"], "reason": "spawn never happened"})
        retry, = sim.spawned()
        self.assertEqual(retry["run_id"], "M1-P3-2")


class HandoffContextTests(unittest.TestCase):
    def sim(self, **fields):
        sim = Sim(verification=False)
        sim.state = af.new_state()
        sim.apply({"type": "init", "milestone": "M1", "ticket": "T-1"})
        base = {"branch": "b", "workdir": "w", "target": "main", "depends_on": []}
        sim.apply({"type": "handoff", "kind": "implementation", "path": "implementation-handoff.md",
                   "sha256": "i" * 64, "fields": {**base, **fields}})
        return sim

    def test_placeholders_hold_implementation(self):
        sim = self.sim(workdir="TBD", branch="<branch>")
        self.assertEqual(af.open_fields(sim.state), ["branch", "workdir"])
        wait, = sim.step()
        self.assertIn("event context", wait["reason"])

    def test_context_survives_a_rerecorded_handoff(self):
        sim = self.sim(workdir="TBD")
        sim.apply({"type": "context", "fields": {"workdir": "D:/repo"}})
        sim.apply({"type": "handoff", "kind": "implementation", "path": "implementation-handoff.md",
                   "sha256": "j" * 64, "fields": {"branch": "b", "workdir": "TBD", "target": "main"}})
        self.assertEqual(af.impl_fields(sim.state)["workdir"], "D:/repo")

    def test_context_is_refused_once_implementation_runs(self):
        sim = self.sim(workdir="TBD")
        sim.apply({"type": "context", "fields": {"workdir": "D:/repo"}})
        sim.spawned()
        with self.assertRaises(af.FlowError):
            sim.apply({"type": "context", "fields": {"branch": "other"}})


class UmbrellaCompleteTests(unittest.TestCase):
    def complete(self, sim, run_id, head, **extra):
        env = {"run_id": run_id, "phase": "P3", "status": "completed", "head": head,
               "pr_url": "https://example/pr/1"}
        return sim.apply({"type": "complete", "result": env, "problems": [], "push": {"class": "initial"},
                          **extra})

    def test_blocked_p3_completed_by_umbrella_starts_review(self):
        sim = Sim()
        p3, = sim.spawned()
        sim.result(p3["run_id"], status="blocked", summary="no gh auth")
        self.complete(sim, p3["run_id"], sha(1))
        self.assertEqual(sim.state["halt"], [])
        self.assertIn("pr_opened", sim.kinds())
        self.assertEqual(sim.spawned()[0]["phase"], "P4")

    def test_needs_decision_rework_completed_without_an_agent_keeps_its_origin(self):
        sim = Sim()
        sim.to_review_pass()
        sim.apply({"type": "poll", "kind": "threads", "ids": ["t1:c1"]})
        p3, = sim.spawned()
        sim.result(p3["run_id"], status="needs_decision", question="Reply only?")
        self.assertEqual(sim.state["halt"][0]["origins"], ["threads"])

    def test_only_halted_implementation_runs_can_be_completed(self):
        sim = Sim()
        p3, = sim.spawned()
        with self.assertRaises(af.FlowError):
            self.complete(sim, p3["run_id"], sha(1))
        sim.result(p3["run_id"], head=sha(1), push="initial")
        p4, = sim.spawned()
        sim.result(p4["run_id"], status="blocked")
        with self.assertRaises(af.FlowError):
            self.complete(sim, p4["run_id"], sha(1))

    def test_queued_implementation_done_by_the_user_starts_review(self):
        sim = Sim()
        self.complete(sim, "M1-P3-1", sha(1), queued=True)
        self.assertIn("pr_opened", sim.kinds())
        self.assertNotIn("P3", sim.state["requests"])
        p4, = sim.spawned()
        self.assertEqual(p4["phase"], "P4")
        sim.result(p4["run_id"], "changes_requested", head=sha(1))
        self.complete(sim, "M1-P3-2", sha(2), queued=True, push={"class": "code"})
        self.assertEqual(sim.spawned()[0]["round"], 2)

    def test_manually_completed_thread_version_is_not_queued_again(self):
        sim = Sim()
        sim.to_review_pass()
        sim.apply({"type": "poll", "kind": "threads", "ids": ["t1:c1"]})
        self.complete(sim, "M1-P3-2", sha(1), queued=True, push={"class": "none"})
        sim.apply({"type": "poll", "kind": "threads", "ids": ["t1:c1"]})
        self.assertEqual(sim.kinds()[-1], "threads_none")
        self.assertNotIn("P3", sim.state["requests"])

    def test_queued_completion_needs_a_queued_p3_and_no_running_one(self):
        sim = Sim()
        sim.spawned()
        with self.assertRaises(af.FlowError):
            self.complete(sim, "M1-P3-2", sha(1), queued=True)

    def test_problems_refuse_unless_overridden(self):
        sim = Sim()
        p3, = sim.spawned()
        sim.result(p3["run_id"], status="blocked")
        with self.assertRaises(af.FlowError):
            self.complete(sim, p3["run_id"], sha(1), problems=["origin/b is at 000, not the reported"])
        self.complete(sim, p3["run_id"], sha(1), problems=["x"], override="user accepts")
        self.assertIn("override", sim.kinds())


class NoCiTests(unittest.TestCase):
    def test_no_ci_is_posted_once_and_survives_pushes(self):
        sim = Sim(auto=())
        p3, = sim.spawned()
        sim.result(p3["run_id"], head=sha(1), push="initial")
        cps = sim.apply({"type": "poll", "kind": "ci", "outcome": "none", "head": sha(1)})
        self.assertTrue(cps[0]["post"])
        self.assertFalse(sim.apply({"type": "poll", "kind": "ci", "outcome": "none"})[0]["post"])
        p4, = sim.spawned()
        sim.result(p4["run_id"], head=sha(1))
        reason = sim.step()[0]["reason"]
        self.assertNotIn("keep polling", reason)
        af.record_push(sim.state, sha(2), {"class": "docs"})
        self.assertEqual(sim.state["ci"], "none")


class EvidenceDirTests(unittest.TestCase):
    def test_verification_spawns_name_an_evidence_folder(self):
        sim = Sim()
        sim.to_review_pass()
        p5, = sim.spawned()
        self.assertEqual(p5["evidence_dir"], f"evidence/{p5['run_id']}")


class StageEndTests(unittest.TestCase):
    """A worker ends its run at a long hold; the umbrella starts a fresh one with existing events."""

    def stage_end(self, sim, run):
        sim.result(run["run_id"], "blocked", summary=f"stage end: dump copy; ledger evidence/{run['run_id']}/ledger.md")
        self.assertEqual(sim.kinds()[-1], "blocked")
        self.assertEqual(sim.step()[0]["action"], "halted")
        sim.apply({"type": "resume", "note": "dump copy finished"})

    def test_p5_stage_end_resumes_as_a_new_run(self):
        sim = Sim()
        sim.to_review_pass()
        first, = sim.spawned()
        self.assertEqual(first["long_waits"], af.LONG_WAIT_RULE)
        self.stage_end(sim, first)
        second, = sim.spawned()
        self.assertEqual(second["phase"], "P5")
        self.assertNotEqual(second["run_id"], first["run_id"])
        self.assertEqual(second["inputs"]["scenarios"], first["inputs"]["scenarios"])

    def test_p6_stage_end_needs_the_trigger_recorded_again(self):
        sim = Sim(auto=(), manual=("V2",))
        sim.to_review_pass()
        sim.apply({"type": "trigger_p6"})
        first, = sim.spawned()
        self.stage_end(sim, first)
        self.assertEqual(sim.spawned(), [])
        sim.apply({"type": "trigger_p6"})
        second, = sim.spawned()
        self.assertEqual((second["phase"], second["inputs"]["scenarios"]), ("P6", first["inputs"]["scenarios"]))

    def test_p3_and_p4_spawns_carry_no_long_wait_rule(self):
        sim = Sim()
        p3, = sim.spawned()
        self.assertNotIn("long_waits", p3)
        sim.result(p3["run_id"], head=sha(1), push="initial")
        p4, = sim.spawned()
        self.assertNotIn("long_waits", p4)


class RunCategoryTests(unittest.TestCase):
    def categorized(self, **groups):
        sim = Sim(verification=False)
        sim.apply({"type": "handoff", "kind": "verification", "path": "verification-handoff.md",
                   "sha256": "v" * 64, "fields": groups})
        return sim

    def test_auto_starts_after_review_but_manual_categories_wait_for_trigger(self):
        sim = self.categorized(auto_agent=["A"], manual_agent=["M"], manual_user=["U"])
        sim.to_review_pass()
        p5, = sim.spawned()
        self.assertEqual(p5["inputs"]["scenarios"], ["A"])
        self.assertEqual(p5["inputs"]["scenario_groups"]["auto_agent"], ["A"])
        sim.result(p5["run_id"], head=sha(1), scenarios={"A": "pass"})
        self.assertEqual(sim.spawned(), [])
        sim.apply({"type": "trigger_p6"})
        p6, = sim.spawned()
        self.assertEqual(p6["inputs"]["scenarios"], ["M", "U"])
        self.assertEqual(p6["inputs"]["scenario_groups"],
                         {"auto_agent": [], "manual_agent": ["M"], "manual_user": ["U"]})
        run = sim.state["active"][p6["run_id"]]
        self.assertTrue(af._check_scenarios(sim.state, run, "completed", {"scenarios": {"M": "pass"}}))
        self.assertEqual(af._check_scenarios(sim.state, run, "completed",
                                           {"scenarios": {"M": "pass", "U": "pass"}}), [])

    def test_each_manual_category_alone_waits_for_explicit_trigger(self):
        for category in ("manual_agent", "manual_user"):
            with self.subTest(category=category):
                sim = self.categorized(**{category: ["V"]})
                sim.to_review_pass()
                self.assertEqual(sim.spawned(), [])
                sim.apply({"type": "trigger_p6"})
                p6, = sim.spawned()
                self.assertEqual(p6["inputs"]["scenario_groups"][category], ["V"])

    def test_dispatch_preserves_categories_while_old_run_finishes(self):
        sim = self.categorized(manual_agent=["M"], manual_user=["U"])
        sim.to_review_pass()
        sim.apply({"type": "trigger_p6"})
        p6, = sim.spawned()
        run = sim.state["active"][p6["run_id"]]
        sim.apply({"type": "handoff", "kind": "verification", "path": "verification-handoff.md",
                   "sha256": "w" * 64, "fields": {"manual_user": ["M", "U"]}})
        self.assertEqual(run["scenario_groups"]["manual_agent"], ["M"])
        sim.result(p6["run_id"], head=sha(1), scenarios={"M": "pass", "U": "pass"})
        self.assertIn("p6_obsolete", sim.kinds())
        self.assertIsNone(sim.state["p6"]["passed_head"])

    def test_duplicate_or_ambiguous_assignments_are_rejected(self):
        for groups in ({"auto_agent": ["V"], "manual_user": ["V"]},
                       {"manual_agent": ["V", "V"]},
                       {"manual": ["L"], "manual_user": ["V"]},
                       {"auto": ["L"], "auto_agent": ["V"]}):
            with self.subTest(groups=groups), self.assertRaises(af.FlowError):
                af.validate_verification_fields({"auto_agent": [], "manual_agent": [], "manual_user": [], **groups})

    def test_frontmatter_and_legacy_categories(self):
        fields = af.parse_frontmatter("---\nauto_agent: [A]\nmanual_agent: M\nmanual_user: [U]\n---\n")
        self.assertEqual(af.phase_scenarios(fields, "P5"), ["A"])
        self.assertEqual(af.phase_scenarios(fields, "P6"), ["M", "U"])
        self.assertEqual(af.scenario_groups({"auto": ["A"], "manual": ["U"]}),
                         {"auto_agent": ["A"], "manual_agent": [], "manual_user": ["U"]})


class VerificationRoutingRegressionTests(unittest.TestCase):
    def test_replacing_contract_revokes_pending_manual_trigger(self):
        sim = Sim(auto=(), manual=("M",))
        sim.apply({"type": "trigger_p6"})
        sim.verification(auto=(), manual=("U",), sha256="w" * 64)
        sim.to_review_pass()
        self.assertEqual(sim.spawned(), [])
        sim.apply({"type": "trigger_p6"})
        self.assertEqual(sim.spawned()[0]["inputs"]["scenarios"], ["U"])

    def test_retry_of_obsolete_p6_does_not_start_revised_contract(self):
        sim = Sim(auto=(), manual=("M",))
        sim.to_review_pass()
        sim.apply({"type": "trigger_p6"})
        p6, = sim.spawned()
        sim.verification(auto=(), manual=("U",), sha256="w" * 64)
        sim.apply({"type": "run_failed", "run_id": p6["run_id"], "reason": "agent stopped"})
        self.assertEqual(sim.spawned(), [])
        self.assertFalse(sim.state["p6"]["triggered"])

    def test_unconfirmed_verification_is_not_reissued_with_a_new_handoff(self):
        for phase in ("P5", "P6"):
            with self.subTest(phase=phase):
                sim = Sim(auto=("A",) if phase == "P5" else (), manual=("M",))
                sim.to_review_pass()
                if phase == "P6":
                    sim.apply({"type": "trigger_p6"})
                original, = [a for a in sim.step(start=False) if a["action"] == "spawn"]
                sim.verification(auto=("B",) if phase == "P5" else (), manual=("U",), sha256="w" * 64)
                self.assertFalse(any(a["action"] == "spawn" for a in af.next_actions(sim.state)))
                sim.apply({"type": "run_failed", "run_id": original["run_id"], "reason": "confirmed never started"})
                spawns = sim.spawned()
                self.assertEqual([a["phase"] for a in spawns], ["P5"] if phase == "P5" else [])

    def test_documented_frontmatter_comments_are_not_scenario_ids(self):
        fields = af.parse_frontmatter('---\nauto_agent: [A] # automatic\nmanual_agent: [] # empty\nmanual_user: ["U#1"] # user\n---\n')
        self.assertEqual(af.phase_scenarios(fields, "P5"), ["A"])
        self.assertEqual(af.phase_scenarios(fields, "P6"), ["U#1"])

    def test_incomplete_or_misspelled_verification_fields_are_refused(self):
        for fields in ({}, {"auto_agnet": ["A"]}, {"auto_agent": ["A"]},
                       {"auto_agent": [], "manual_agent": [], "manual_user": ["<scenario ids>"]},
                       {"auto_agent": [], "manual_agent": [], "manual_user": [], "manual_agnet": ["M"]}):
            with self.subTest(fields=fields), self.assertRaises(af.FlowError):
                af.validate_verification_fields(fields)

    def test_legacy_sparse_handoff_log_still_replays(self):
        sim = Sim(verification=False)
        sim.apply({"type": "handoff", "kind": "verification", "path": "old.md", "sha256": "v" * 64,
                   "fields": {"auto": []}})
        self.assertEqual(sim.state["handoffs"]["verification"]["fields"], {"auto": []})


class LegacyReplayTests(unittest.TestCase):
    def events(self):
        return [
            {"type": "init", "milestone": "M2", "ticket": "T-1"},
            {"type": "handoff", "kind": "implementation", "path": "implementation.md", "sha256": "i" * 64,
             "fields": {"branch": "b", "workdir": "w", "target": "main", "depends_on": []}},
            {"type": "handoff", "kind": "verification", "path": "verification.md", "sha256": "v" * 64,
             "fields": {"auto": ["V"], "manual": ["V"]}},
            {"type": "dispatched", "phase": "P3", "run_id": "M2-P3-1"},
            {"type": "result", "result": {"run_id": "M2-P3-1", "phase": "P3", "status": "completed",
                                          "head": sha(1), "pr_url": "https://example/pr/1"},
             "push": {"class": "initial"}},
            {"type": "dispatched", "phase": "P4", "run_id": "M2-P4-1", "head": sha(1), "round": 1},
            {"type": "result", "result": {"run_id": "M2-P4-1", "phase": "P4", "status": "completed",
                                          "head": sha(1), "artifacts": ["review.md"]}},
            {"type": "dispatched", "phase": "P5", "run_id": "M2-P5-1", "head": sha(1)},
            {"type": "result", "result": {"run_id": "M2-P5-1", "phase": "P5", "status": "completed",
                                          "head": sha(1), "scenarios": {"V": "pass"}}},
            {"type": "trigger_p6"},
            {"type": "dispatched", "phase": "P6", "run_id": "M2-P6-1", "head": sha(1)},
        ]

    def test_legacy_duplicate_ids_replay_and_preserve_both_phase_assignments(self):
        events = self.events()
        p5 = af.fold(events[:8])["active"]["M2-P5-1"]
        self.assertEqual(p5["scenarios"], ["V"])
        p6 = af.fold(events)["active"]["M2-P6-1"]
        self.assertEqual(p6["scenarios"], ["V"])
        self.assertEqual(p6["scenario_groups"]["manual_user"], ["V"])

    def test_legacy_duplicate_id_is_only_assigned_to_the_spawned_phase(self):
        for phase, events in (("P5", self.events()[:8]), ("P6", self.events())):
            with self.subTest(phase=phase):
                state = af.fold(events)
                run_id = f"M2-{phase}-1"
                action = af.spawn_action(state, phase, run_id, state["active"][run_id])
                self.assertEqual(action["inputs"]["scenario_groups"],
                                 {"auto_agent": ["V"] if phase == "P5" else [], "manual_agent": [],
                                  "manual_user": ["V"] if phase == "P6" else []})

    def test_legacy_duplicates_do_not_break_sibling_loading_or_cli_repair(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            current, sibling = root / "M1", root / "M2"
            current.mkdir()
            sibling.mkdir()
            (sibling / "run.jsonl").write_text(
                "".join(json.dumps(ev) + "\n" for ev in self.events()), encoding="utf-8")
            self.assertEqual(af.load_siblings(current)[0][0], "M2")
            handoff = sibling / "verification.md"
            handoff.write_text("---\nauto_agent: [A]\nmanual_agent: []\nmanual_user: [U]\n---\n",
                               encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                code = af.main(["handoff", "--dir", str(sibling), "--kind", "verification", str(handoff),
                                "--dry-run"])
            self.assertEqual(code, 0)
            self.assertEqual(af.Session(sibling).state["handoffs"]["verification"]["sha256"], af.file_sha(handoff))

    def test_new_ingress_still_rejects_legacy_duplicates_and_mixed_field_shapes(self):
        for fields in ({"auto": ["V"], "manual": ["V"]},
                       {"auto_agent": [], "manual_agent": [], "manual_user": [], "auto": ["V"]},
                       {"auto_agent": [], "manual_agent": [], "manual_user": [], "manual": []}):
            with self.subTest(fields=fields), self.assertRaises(af.FlowError):
                af.validate_verification_fields(fields)

    def test_quoted_frontmatter_preserves_space_hash_in_paths(self):
        fields = af.parse_frontmatter('---\nworkdir: "D:\\Work #2\\repo" # checkout\nbranch: "feature #2"\ntarget: main\n---\n')
        self.assertEqual(fields["workdir"], r"D:\Work #2\repo")
        self.assertEqual(fields["branch"], "feature #2")


if __name__ == "__main__":
    unittest.main()
