import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import watch_pr  # noqa: E402

AGGREGATE = Path(__file__).with_name("aggregate_findings.py")


def snapshot(threads, state="open", author="dev"):
    return {"state": state, "author": author, "head": "abc", "threads": threads}


def comment(cid, author, body="text"):
    return {"id": str(cid), "author": author, "body": body}


class DetectTests(unittest.TestCase):
    def setUp(self):
        self.state = {"author": "dev", "round": 1, "blocker_threads": [
            {"finding": "H1", "thread_id": "10", "seen_comment_ids": ["1"], "status": "active"}]}

    def test_no_update_is_quiet(self):
        snap = snapshot({"10": {"status": "active", "comments": [comment(1, "me")]}})
        self.assertIsNone(watch_pr.detect(self.state, snap))

    def test_reviewer_reply_is_not_an_author_update(self):
        snap = snapshot({"10": {"status": "active",
                                "comments": [comment(1, "me"), comment(2, "me")]}})
        self.assertIsNone(watch_pr.detect(self.state, snap))

    def test_author_reply_is_reported(self):
        snap = snapshot({"10": {"status": "active",
                                "comments": [comment(1, "me"), comment(2, "dev", "fixed")]}})
        result = watch_pr.detect(self.state, snap)
        self.assertEqual(result["reason"], "author_update")
        thread, = result["threads"]
        self.assertEqual((thread["finding"], thread["new_comments"][0]["body"]), ("H1", "fixed"))

    def test_status_change_is_reported(self):
        snap = snapshot({"10": {"status": "fixed", "comments": [comment(1, "me")]}})
        thread, = watch_pr.detect(self.state, snap)["threads"]
        self.assertEqual((thread["status"], thread["was"]), ("fixed", "active"))

    def test_closed_pr_and_missing_thread(self):
        self.assertEqual(watch_pr.detect(self.state, snapshot({}, state="merged"))["reason"],
                         "pr_closed")
        thread, = watch_pr.detect(self.state, snapshot({}))["threads"]
        self.assertEqual(thread["status"], "missing")

    def test_sync_marks_everything_seen(self):
        snap = snapshot({"10": {"status": "fixed",
                                "comments": [comment(1, "me"), comment(2, "dev")]}})
        state = watch_pr.sync({"blocker_threads": [{"thread_id": "10"}]}, snap)
        self.assertEqual(state["author"], "dev")
        self.assertIsNone(watch_pr.detect(state, snap))


class PollTests(unittest.TestCase):
    def test_polls_quietly_until_actionable(self):
        state = {"author": "dev", "blocker_threads": [{"thread_id": "10", "seen_comment_ids": ["1"]}]}
        quiet = snapshot({"10": {"status": None, "comments": [comment(1, "me")]}})
        update = snapshot({"10": {"status": None, "comments": [comment(1, "me"), comment(2, "dev")]}})
        snaps = iter([quiet, quiet, update])
        sleeps = []
        result, code = watch_pr.poll(state, lambda s: next(snaps), 3600, 10**9,
                                     sleep=sleeps.append, now=lambda: 0)
        self.assertEqual((result["reason"], code, len(sleeps)), ("author_update", 0, 3))

    def test_repeated_fetch_failures_end_the_watch(self):
        def fail(_):
            raise RuntimeError("offline")
        result, code = watch_pr.poll({"blocker_threads": []}, fail, 0, 10**9,
                                     sleep=lambda _: None, now=lambda: 0)
        self.assertEqual((result["reason"], code), ("fetch_failed", 2))

    def test_gives_up_after_max_wait(self):
        clock = iter(range(0, 100, 10))
        result, code = watch_pr.poll({"blocker_threads": []}, lambda s: snapshot({}), 0, 25,
                                     sleep=lambda _: None, now=lambda: next(clock))
        self.assertEqual((result["reason"], code), ("no_activity", 0))


class NormalizeTests(unittest.TestCase):
    def test_github_review_thread_and_issue_comments(self):
        state = {"blocker_threads": [{"thread_id": "5"}, {"thread_id": "100", "kind": "issue"}]}
        pr = {"state": "open", "merged": False, "user": {"login": "dev"}, "head": {"sha": "h"}}
        review = [{"id": 5, "user": {"login": "me"}, "body": "finding"},
                  {"id": 6, "in_reply_to_id": 5, "user": {"login": "dev"}, "body": "done"},
                  {"id": 7, "in_reply_to_id": 99, "user": {"login": "dev"}, "body": "other"}]
        issue = [{"id": 90, "user": {"login": "dev"}}, {"id": 100, "user": {"login": "me"}},
                 {"id": 101, "user": {"login": "dev"}, "body": "ok"}]
        snap = watch_pr.normalize_github(pr, review, issue, state)
        self.assertEqual([c["id"] for c in snap["threads"]["5"]["comments"]], ["5", "6"])
        self.assertEqual([c["id"] for c in snap["threads"]["100"]["comments"]], ["100", "101"])
        self.assertEqual((snap["state"], snap["author"]), ("open", "dev"))

    def test_azure_threads_skip_deleted_comments(self):
        pr = {"status": "completed", "createdBy": {"id": "u1"},
              "lastMergeSourceCommit": {"commitId": "h"}}
        payload = {"value": [{"id": 3, "status": "active", "comments": [
            {"id": 1, "author": {"id": "me"}, "content": "x"},
            {"id": 2, "author": {"id": "u1"}, "isDeleted": True}]}]}
        snap = watch_pr.normalize_azure(pr, payload)
        self.assertEqual(snap["state"], "merged")
        self.assertEqual([c["id"] for c in snap["threads"]["3"]["comments"]], ["1"])

    def test_paginated_output_is_concatenated(self):
        self.assertEqual(watch_pr.json_stream('[{"id":1}]\n[{"id":2}]'), [{"id": 1}, {"id": 2}])


class PostsOutTests(unittest.TestCase):
    def test_posts_drop_the_anchor_and_flag_blockers(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            (root / "logic.json").write_text(json.dumps({"reviewer": "logic", "findings": [
                {"title": "Lost request", "severity": "high", "action_class": "blocks-merge",
                 "file": "src\\a.cs", "line": 3, "finding": "f", "impact": "i", "ask": "a",
                 "ask_type": "Code", "cost_to_address": "low", "done_when": "d"},
                {"title": "Comment wrong", "severity": "low", "action_class": "non-blocking",
                 "file": "src/b.cs", "line": 9, "finding": "f", "ask": "a", "ask_type": "Docs",
                 "cost_to_address": "low"}]}), encoding="utf-8")
            posts_path = root / "out" / "posts.json"
            posts_path.parent.mkdir()
            run = subprocess.run([sys.executable, str(AGGREGATE), str(root), "--posts-out",
                                  str(posts_path), "--md-out", str(root / "out" / "f.md")],
                                 capture_output=True, text=True, check=False)
            self.assertEqual(run.returncode, 0, run.stderr)
            posts = json.loads(posts_path.read_text(encoding="utf-8"))
        self.assertEqual([(p["id"], p["file"], p["line"], p["blocks_merge"]) for p in posts],
                         [("H1", "src/a.cs", 3, True), ("L1", "src/b.cs", 9, False)])
        self.assertTrue(posts[0]["body"].startswith("### [H1] Lost request\n\n**Severity:** High"))
        self.assertNotIn("Anchor", posts[0]["body"])
