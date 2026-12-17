#!/usr/bin/env python3
"""Watch a PR's blocker threads quietly and exit only when there is something to act on.

Usage:
    python watch_pr.py sync --state <watch.json>
    python watch_pr.py poll --state <watch.json> [--interval 3600] [--max-wait 604800]

sync  fetches the PR once and records every current comment and status on the
      blocker threads as seen (and the PR author, if missing). Run it after each
      posting round, right before poll.
poll  checks every --interval seconds and prints nothing until one of these,
      then prints one JSON line and exits:
        author_update  the PR author replied on, or changed the status of, a blocker thread
        pr_closed      the PR was merged, completed, closed or abandoned
        no_activity    --max-wait passed with no author update
        fetch_failed   three checks in a row failed (exit code 2)

Run poll as a background command: it is silent between checks, so the session
is only woken when its exit carries an actionable result. It never writes the
state file, so rerunning it after a wake is safe.

State file (written by the agent, updated by sync):
{
  "host": "github" | "azure-devops",
  "pr": {"repo": "owner/name", "number": 13}                                  # github
        {"org": "https://dev.azure.com/x", "project": "P", "repo": "R", "id": 1}  # azure-devops
  "author": "<login or identity id, filled by sync>",
  "round": 1, "max_rounds": 3,
  "blocker_threads": [{"finding": "H1", "thread_id": "123", "kind": "review|issue",
                       "seen_comment_ids": [], "status": null}]
}
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

MAX_FETCH_FAILURES = 3
BODY_PREVIEW_CHARS = 500


# ---------------------------------------------------------------- hosts


def run_cli(name: str, args: list[str]) -> str:
    exe = shutil.which(name)  # resolves az.cmd / gh.exe on Windows
    if not exe:
        raise RuntimeError(f"{name} CLI not found on PATH")
    result = subprocess.run([exe, *args], capture_output=True, text=True, encoding="utf-8")
    if result.returncode != 0:
        raise RuntimeError(f"{name} {' '.join(args[:3])} failed: {result.stderr.strip()[:300]}")
    return result.stdout


def json_stream(text: str) -> list:
    """`gh api --paginate` prints one JSON array per page, back to back."""
    decoder, items, pos = json.JSONDecoder(), [], 0
    text = text.strip()
    while pos < len(text):
        value, end = decoder.raw_decode(text, pos)
        items.extend(value if isinstance(value, list) else [value])
        while end < len(text) and text[end].isspace():
            end += 1
        pos = end
    return items


def normalize_github(pr: dict, review_comments: list, issue_comments: list, state: dict) -> dict:
    status = "merged" if pr.get("merged") else ("open" if pr.get("state") == "open" else "closed")
    threads: dict[str, dict] = {}
    for thread in state.get("blocker_threads", []):
        root = str(thread["thread_id"])
        if thread.get("kind") == "issue":
            # A PR-level comment has no reply chain: later issue comments stand in for replies.
            pool = [c for c in issue_comments if int(c["id"]) >= int(root)]
        else:
            pool = [c for c in review_comments
                    if str(c["id"]) == root or str(c.get("in_reply_to_id")) == root]
        if pool or thread.get("kind") == "issue":
            threads[root] = {"status": None, "comments": [
                {"id": str(c["id"]), "author": (c.get("user") or {}).get("login"),
                 "body": c.get("body") or ""} for c in pool]}
    return {"state": status, "author": (pr.get("user") or {}).get("login"),
            "head": (pr.get("head") or {}).get("sha"), "threads": threads}


def fetch_github(state: dict) -> dict:
    repo, number = state["pr"]["repo"], state["pr"]["number"]
    pr = json.loads(run_cli("gh", ["api", f"repos/{repo}/pulls/{number}"]))
    review = json_stream(run_cli("gh", ["api", "--paginate", f"repos/{repo}/pulls/{number}/comments"]))
    issue = []
    if any(t.get("kind") == "issue" for t in state.get("blocker_threads", [])):
        issue = json_stream(run_cli("gh", ["api", "--paginate", f"repos/{repo}/issues/{number}/comments"]))
    return normalize_github(pr, review, issue, state)


def normalize_azure(pr: dict, threads_payload: dict) -> dict:
    status = {"active": "open", "completed": "merged"}.get(pr.get("status"), "closed")
    threads = {
        str(t["id"]): {
            "status": t.get("status"),
            "comments": [{"id": str(c["id"]), "author": (c.get("author") or {}).get("id"),
                          "body": c.get("content") or ""}
                         for c in t.get("comments", []) if not c.get("isDeleted")],
        }
        for t in threads_payload.get("value", [])
    }
    return {"state": status, "author": (pr.get("createdBy") or {}).get("id"),
            "head": (pr.get("lastMergeSourceCommit") or {}).get("commitId"), "threads": threads}


def fetch_azure(state: dict) -> dict:
    p = state["pr"]
    pr = json.loads(run_cli("az", ["repos", "pr", "show", "--id", str(p["id"]), "--org", p["org"],
                                   "-o", "json"]))
    threads = json.loads(run_cli("az", [
        "devops", "invoke", "--org", p["org"], "--area", "git", "--resource", "pullRequestThreads",
        "--route-parameters", f"project={p['project']}", f"repositoryId={p['repo']}",
        f"pullRequestId={p['id']}", "--http-method", "GET", "--api-version", "7.1", "-o", "json"]))
    return normalize_azure(pr, threads)


FETCHERS = {"github": fetch_github, "azure-devops": fetch_azure}


# ---------------------------------------------------------------- decisions


def detect(state: dict, snapshot: dict) -> dict | None:
    """The actionable result for one snapshot, or None when there is nothing to do."""
    if snapshot["state"] != "open":
        return {"reason": "pr_closed", "state": snapshot["state"], "head": snapshot.get("head")}
    author = state.get("author") or snapshot.get("author")
    updates = []
    for thread in state.get("blocker_threads", []):
        current = snapshot["threads"].get(str(thread["thread_id"]))
        if current is None:
            updates.append({"finding": thread.get("finding"), "thread_id": str(thread["thread_id"]),
                            "status": "missing", "was": thread.get("status"), "new_comments": []})
            continue
        seen = {str(i) for i in thread.get("seen_comment_ids", [])}
        new = [{"id": c["id"], "body": c["body"][:BODY_PREVIEW_CHARS]}
               for c in current["comments"] if c["id"] not in seen and c["author"] == author]
        changed = thread.get("status") is not None and current["status"] != thread.get("status")
        if new or changed:
            updates.append({"finding": thread.get("finding"), "thread_id": str(thread["thread_id"]),
                            "status": current["status"], "was": thread.get("status"),
                            "new_comments": new})
    if not updates:
        return None
    return {"reason": "author_update", "round": state.get("round"), "threads": updates,
            "head": snapshot.get("head")}


def sync(state: dict, snapshot: dict) -> dict:
    state["author"] = state.get("author") or snapshot.get("author")
    for thread in state.get("blocker_threads", []):
        current = snapshot["threads"].get(str(thread["thread_id"]))
        if current is not None:
            thread["seen_comment_ids"] = [c["id"] for c in current["comments"]]
            thread["status"] = current["status"]
    return state


def poll(state: dict, fetch, interval: float, max_wait: float,
         sleep=time.sleep, now=time.monotonic) -> tuple[dict, int]:
    started, failures = now(), 0
    while True:
        sleep(interval)
        try:
            result = detect(state, fetch(state))
            failures = 0
        except Exception as exc:  # a flaky network shouldn't end the watch on its own
            failures += 1
            if failures >= MAX_FETCH_FAILURES:
                return {"reason": "fetch_failed", "error": str(exc)}, 2
            continue
        if result:
            return result, 0
        if now() - started >= max_wait:
            return {"reason": "no_activity", "waited_seconds": int(now() - started)}, 0


# ---------------------------------------------------------------- main


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["sync", "poll"])
    parser.add_argument("--state", required=True, help="watch.json path")
    parser.add_argument("--interval", type=float, default=3600, help="seconds between checks")
    parser.add_argument("--max-wait", type=float, default=7 * 24 * 3600,
                        help="seconds with no author update before giving up")
    args = parser.parse_args()

    path = Path(args.state)
    state = json.loads(path.read_text(encoding="utf-8"))
    fetch = FETCHERS.get(state.get("host"))
    if fetch is None:
        print(json.dumps({"reason": "config_error",
                          "error": f"host must be one of {', '.join(FETCHERS)}"}))
        return 2

    if args.command == "sync":
        try:
            state = sync(state, fetch(state))
        except Exception as exc:
            print(json.dumps({"reason": "fetch_failed", "error": str(exc)}))
            return 2
        path.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")
        print(json.dumps({"reason": "synced", "author": state["author"],
                          "threads": len(state.get("blocker_threads", []))}))
        return 0

    result, code = poll(state, fetch, args.interval, args.max_wait)
    print(json.dumps(result, ensure_ascii=False))
    return code


if __name__ == "__main__":
    sys.exit(main())
