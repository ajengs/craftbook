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

    def aggregate(self):
        return subprocess.run(
            [sys.executable, str(SCRIPT), str(self.root), "--json-out", str(self.json_output),
             "--md-out", str(self.markdown_output)],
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
        for label in ("Finding", "Impact", "Ask", "Done when"):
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

    def test_enablement_note_renders_without_changing_class(self):
        self.write("logic", [
            {"title": "Failure log truncates recovery IDs", "severity": "medium",
             "action_class": "non-blocking", "ask": "Log every ID.", "ask_type": "Code",
             "cost_to_address": "low", "enablement_note": "Fix before V2 is switched on."},
            {"title": "Old-round enablement item", "severity": "low",
             "action_class": "before-enablement", "ask": "x", "ask_type": "Docs",
             "cost_to_address": "low"},
        ])
        run = self.aggregate()
        self.assertEqual(run.returncode, 0, run.stderr)
        report = self.report()
        self.assertEqual(report["action_counts"], {"blocks-merge": 0, "verification": 0,
                                                   "non-blocking": 2})
        self.assertEqual(report["enablement_ids"], ["M1"])
        self.assertIn("'Failure log truncates recovery IDs' is due before enablement with no "
                      "done_when", run.stderr)
        markdown = self.markdown_output.read_text(encoding="utf-8")
        self.assertIn("**Before enablement:** Fix before V2 is switched on.", markdown)
        self.assertNotIn("production enablement", markdown)
