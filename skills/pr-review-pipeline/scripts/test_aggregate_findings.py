import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).with_name("aggregate_findings.py")


class AggregateFindingsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.json_output = self.root / "report.json"
        self.markdown_output = self.root / "findings.md"

    def write(self, name, findings):
        (self.root / f"{name}.json").write_text(
            json.dumps({"reviewer": name, "findings": findings}), encoding="utf-8"
        )

    def aggregate(self, *extra):
        return subprocess.run(
            [sys.executable, str(SCRIPT), str(self.root), "--json-out", str(self.json_output),
             "--md-out", str(self.markdown_output), *extra],
            capture_output=True, text=True, check=False,
        )

    def report(self):
        return json.loads(self.json_output.read_text(encoding="utf-8"))

    def test_duplicate_keeps_highest_severity_and_strictest_action_in_either_order(self):
        common = {"file": "service.py", "line": 12, "title": "Result is lost"}
        blocker = dict(common, severity="medium", action_class=" BLOCKS-MERGE ")
        higher_severity = dict(common, severity="high", action_class="before-enablement")
        for first, second in ((blocker, higher_severity), (higher_severity, blocker)):
            with self.subTest(first=first["severity"]):
                self.write("logic", [first])
                self.write("tests", [second])
                run = self.aggregate()
                self.assertEqual(run.returncode, 0, run.stderr)
                report = self.report()
                finding, = report["findings"]
                self.assertEqual(finding["severity"], "high")
                self.assertEqual(finding["action_class"], "blocks-merge")
                self.assertEqual(finding["reviewers"], ["logic", "tests"])
                self.assertEqual(report["action_counts"]["blocks-merge"], 1)
                self.assertIn("conflicting action classes", run.stderr)
                self.assertIn("blocking merge", report["outcome_line"])

    def test_all_unusable_inputs_fail_without_writing_reports(self):
        (self.root / "logic.json").write_text("reviewer prose", encoding="utf-8")
        (self.root / "tests.json").write_text("[]", encoding="utf-8")
        (self.root / "config.json").write_text("{}", encoding="utf-8")
        run = self.aggregate()
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("No usable reviewer JSON", run.stderr)
        self.assertFalse(self.json_output.exists())
        self.assertFalse(self.markdown_output.exists())

    def test_partial_coverage_preserves_usable_findings_and_qualifies_outcome(self):
        self.write("logic", [{"title": "Clean up import", "severity": "low", "action_class": "cleanup"}])
        self.write("tests", [{"line": []}])
        run = self.aggregate()
        self.assertEqual(run.returncode, 0, run.stderr)
        report = self.report()
        self.assertEqual(report["reviewers"], ["logic"])
        self.assertEqual(list(report["skipped_reviewers"]), ["tests.json"])
        self.assertEqual(report["action_counts"]["non-blocking"], 1)
        self.assertIn("Review incomplete", report["outcome_line"])
        self.assertNotIn("nothing blocking merge", report["outcome_line"])
        markdown = self.markdown_output.read_text(encoding="utf-8")
        self.assertIn("Missing reviewer coverage", markdown)
        self.assertIn("tests.json", markdown)

    def test_incomplete_empty_review_carries_coverage_gap(self):
        self.write("logic", [])
        (self.root / "tests.json").write_text("reviewer prose", encoding="utf-8")
        run = self.aggregate()
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("no findings in usable reviewer outputs", self.report()["outcome_line"])

    def test_valid_empty_review_is_complete_on_rerun(self):
        (self.root / "logic.json").write_text(
            '\n```json\n{"findings": []}\n```\n', encoding="utf-8"
        )
        for _ in range(2):
            run = self.aggregate()
            self.assertEqual(run.returncode, 0, run.stderr)
            report = self.report()
            self.assertEqual(report["outcome_line"], "No findings.")
            self.assertEqual(report["reviewers"], ["logic"])
            self.assertEqual(report["skipped_reviewers"], {})

    def test_renders_finding_in_review_format(self):
        self.write("logic", [{
            "title": "Transfer can lose a late request", "severity": "high",
            "action_class": "blocks-merge", "file": "src\\Queue\\Transfer.cs", "line": 248,
            "finding": "The delete removes the producer's row.",
            "impact": "That edit isn't indexed until the record changes again, every minute.",
            "ask": "Bump the pending row's DateAdded.", "ask_type": "Code",
            "also_checked": "The migration copy has it too; the flush doesn't.",
            "done_when": "A race test shows the request still queued.", "cost_to_address": "LOW",
            "risk": {f: "x" for f in ("conditions", "likelihood", "consequence",
                                      "propagation", "recovery", "fix_cost")},
        }])
        run = self.aggregate()
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertNotIn("WARNING", run.stderr)
        markdown = self.markdown_output.read_text(encoding="utf-8")
        self.assertIn("### [H1] Transfer can lose a late request", markdown)
        self.assertIn("**Anchor:** `src/Queue/Transfer.cs`, line 248", markdown)
        self.assertIn("**Severity:** High | **Blocks merge:** Yes | **Ask type:** Code "
                      "| **Cost to address:** Low", markdown)
        for label in ("Finding", "Impact", "Ask", "Also checked", "Done when"):
            self.assertIn(f"**{label}:**", markdown)
        self.assertIn("| H1 | Transfer can lose a late request | High | Yes | Code |", markdown)

    def test_old_field_names_are_read_as_new_ones(self):
        self.write("logic", [{"title": "Old shape", "severity": "low", "action_class": "cleanup",
                              "description": "What is wrong.", "blast_radius": "What breaks.",
                              "suggestion": "Fix it."}])
        run = self.aggregate()
        self.assertEqual(run.returncode, 0, run.stderr)
        finding, = self.report()["findings"]
        self.assertEqual((finding["finding"], finding["impact"], finding["ask"]),
                         ("What is wrong.", "What breaks.", "Fix it."))
        self.assertNotIn("description", finding)

    def test_conditional_blocker_and_assessment_warnings(self):
        self.write("logic", [
            {"title": "Validation rejects old configs", "severity": "medium",
             "action_class": "blocks-merge", "merge_condition": "if deployed overrides fail",
             "ask": "Check overrides.", "ask_type": "Check / code if affected",
             "cost_to_address": "medium"},
            {"title": "Stray condition", "severity": "low", "action_class": "cleanup",
             "merge_condition": "never", "ask": "x", "ask_type": "Docs", "cost_to_address": "huge"},
        ])
        run = self.aggregate()
        self.assertEqual(run.returncode, 0, run.stderr)
        markdown = self.markdown_output.read_text(encoding="utf-8")
        self.assertIn("**Blocks merge:** Conditional (if deployed overrides fail)", markdown)
        self.assertIn("has no risk conditions", run.stderr)
        self.assertIn("no done_when", run.stderr)
        self.assertIn("a conditional merge blocker must be classed blocks-merge", run.stderr)
        self.assertIn("cost_to_address 'huge'", run.stderr)

    def finding(self, title, action, **extra):
        return {"title": title, "severity": "medium", "action_class": action, **extra}

    def posts(self, *findings, round_number):
        self.write("logic", list(findings))
        # Outside the input folder, or a second run would read it as a reviewer.
        with tempfile.TemporaryDirectory() as out:
            path = Path(out) / "posts.json"
            run = self.aggregate("--posts-out", str(path), "--round", str(round_number))
            self.assertEqual(run.returncode, 0, run.stderr)
            return json.loads(path.read_text(encoding="utf-8"))

    def test_decision_holds_the_merge_without_counting_as_a_blocker(self):
        post, = self.posts(self.finding("Spec says otherwise", "needs-decision",
                                        choice_evidence="Commit abc, 10 Dec; spec approved 16 Dec."),
                           round_number=1)
        self.assertTrue(post["blocks_merge"])
        report = self.report()
        self.assertEqual(report["action_counts"]["blocks-merge"], 0)
        self.assertEqual(report["outcome_line"], "**1** needing a decision")
        markdown = self.markdown_output.read_text(encoding="utf-8")
        self.assertIn("**Blocks merge:** Until decided", markdown)
        self.assertIn("**Proof it was chosen:** Commit abc", markdown)

    def test_missing_proof_and_missing_search_are_reported(self):
        self.write("logic", [self.finding("No proof", "needs-decision"),
                             self.finding("Not searched", "blocks-merge")])
        run = self.aggregate()
        self.assertIn("'No proof' is needs-decision with no choice_evidence", run.stderr)
        self.assertIn("'Not searched' has no also_checked", run.stderr)

    def test_reports_when_earlier_fixes_caused_most_blockers(self):
        fix = self.finding("A", "blocks-merge", origin="from-fix")
        cases = [
            ([fix, dict(fix, title="B"), self.finding("C", "blocks-merge", origin="new")], 2, True),
            ([fix, self.finding("C", "blocks-merge", origin="new")], 2, False),
            ([fix], 2, False),
            ([fix, dict(fix, title="B", action_class="non-blocking")], 2, False),
            ([fix, dict(fix, title="B")], 1, False),
        ]
        for findings, round_number, expected in cases:
            with self.subTest(findings=len(findings), round=round_number):
                self.write("logic", findings)
                run = self.aggregate("--round", str(round_number))
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertEqual(self.report()["blockers_mostly_from_fixes"], expected)
                self.assertEqual("Earlier fixes caused" in self.markdown_output.read_text(encoding="utf-8"),
                                 expected)

    def test_origin_is_required_from_round_two(self):
        self.write("logic", [self.finding("A", "non-blocking")])
        self.assertNotIn("has origin", self.aggregate().stderr)
        self.assertIn("'A' has origin 'missing'", self.aggregate("--round", "2").stderr)

    def test_later_rounds_post_non_blocking_findings_as_one_comment(self):
        findings = [self.finding("Blocker", "blocks-merge", file="a.py", line=1),
                    self.finding("Gap", "verification", file="b.py", line=2),
                    self.finding("Nit", "non-blocking", file="c.py", line=3)]
        self.assertEqual(len(self.posts(*findings, round_number=1)), 3)
        blocker, rest = self.posts(*findings, round_number=2)
        self.assertEqual((blocker["file"], blocker["blocks_merge"]), ("a.py", True))
        self.assertEqual((rest["file"], rest["blocks_merge"]), (None, False))
        for text in ("Gap", "`b.py`, line 2", "Nit", "`c.py`, line 3"):
            self.assertIn(text, rest["body"])

    def test_retired_classes_read_as_non_blocking(self):
        self.write("logic", [
            {"title": "Old enablement item", "severity": "medium",
             "action_class": "before-enablement", "ask": "x", "ask_type": "Docs",
             "cost_to_address": "low"},
            {"title": "Old cleanup item", "severity": "low", "action_class": "cleanup",
             "ask": "x", "ask_type": "Docs", "cost_to_address": "low"},
        ])
        run = self.aggregate()
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(self.report()["action_counts"],
                         {"blocks-merge": 0, "needs-decision": 0, "verification": 0, "non-blocking": 2})
        markdown = self.markdown_output.read_text(encoding="utf-8")
        self.assertNotIn("Before enablement", markdown)
