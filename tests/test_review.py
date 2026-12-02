import contextlib
import fcntl
import io
import json
import os
from pathlib import Path
import runpy
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


class ReviewTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="flow kit ")
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.cfg = self.home / "config"
        self.state = self.home / "state"
        self.inbox = self.home / "inbox.md"
        self.env = dict(os.environ, HOME=str(self.home), FLOWKIT_CONFIG_DIR=str(self.cfg),
                        FLOWKIT_STATE_DIR=str(self.state), FLOWKIT_INBOX=str(self.inbox),
                        FLOWKIT_BRAIN=str(self.home), FLOWKIT_DRY_RUN="0", FLOWKIT_IGNORE_STDIN="0")
        self.commands = self.home / "commands"
        self.commands.mkdir()
        self.env["PATH"] = str(self.commands) + os.pathsep + os.environ["PATH"]
        patcher = patch.dict(os.environ, self.env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def call(self, name, *args, stdin="", **env):
        return subprocess.run([sys.executable, str(ROOT / "bin" / name), *args],
                              cwd=self.home, env=dict(self.env, **env), input=stdin,
                              capture_output=True, text=True, timeout=10)

    def stub(self, name, source):
        path = self.commands / name
        path.write_text("#!/bin/sh\n" + source + "\n")
        path.chmod(0o700)
        return str(path)

    def git(self, *args, cwd=None):
        subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", *args],
                       cwd=cwd or self.home, check=True, capture_output=True)

    def flow_config(self, **values):
        self.cfg.mkdir()
        (self.cfg / "flow.json").write_text(json.dumps(dict(raycast_focus=False, **values)))

    def guard(self, command, **env):
        payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": command}})
        return subprocess.run([sys.executable, str(ROOT / "plugin/hooks/guard_bash.py")],
                              env=dict(self.env, **env), input=payload, text=True,
                              capture_output=True, timeout=10)

    def test_guard_ignores_push_in_git_pathspec(self):
        p = self.guard("git log -- push +notes")
        self.assertEqual((p.returncode, p.stdout), (0, ""))

    def test_guard_reports_invalid_custom_regex(self):
        rules = self.home / "rules.json"
        rules.write_text(json.dumps([{"pattern": "["}]))
        p = self.guard("git status", FLOWKIT_GUARD_RULES=str(rules))
        self.assertEqual(p.returncode, 0, p.stderr)
        decision = json.loads(p.stdout)["hookSpecificOutput"]
        self.assertEqual(decision["permissionDecision"], "ask")
        self.assertIn("invalid custom guard pattern", decision["permissionDecisionReason"])

    def test_selection_without_copy_restores_clipboard(self):
        clip = self.home / "clip"
        clip.write_text("previous")
        path = shlex.quote(str(clip))
        self.stub("pbpaste", "cat " + path)
        self.stub("pbcopy", "cat > " + path)
        self.stub("osascript", "printf '%s' 'selected $(literal)' > " + path)
        claude = self.stub("claude", "cat")
        p = self.call("ask", "fix", "--selection", "--no-copy", FLOWKIT_CLAUDE_BIN=claude)
        self.assertEqual((p.returncode, p.stdout.strip()), (0, "selected $(literal)"))
        self.assertEqual(clip.read_text(), "previous")

    def test_missing_selection_keeps_clipboard_out_of_prompt(self):
        clip = self.home / "clip"
        clip.write_text("previous")
        path = shlex.quote(str(clip))
        self.stub("pbpaste", "cat " + path)
        self.stub("pbcopy", "cat > " + path)
        self.stub("osascript", ":")
        p = self.call("ask", "fix", "--selection", FLOWKIT_CLAUDE_BIN=self.stub("claude", "cat"))
        self.assertEqual((p.returncode, p.stdout), (1, ""))
        self.assertIn("no text selection", p.stderr)
        self.assertEqual(clip.read_text(), "previous")

    def test_commit_uses_staged_diff_with_empty_stdin(self):
        self.git("init", "-q")
        (self.home / "file with spaces.txt").write_text("staged line\n")
        self.git("add", ".")
        claude = self.stub("claude", "cat")
        self.stub("pbpaste", "printf '%s' 'old clipboard'")
        p = self.call("ask", "commit", "--no-copy", FLOWKIT_CLAUDE_BIN=claude)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("+staged line", p.stdout)

    def test_empty_staged_diff_does_not_use_clipboard(self):
        self.git("init", "-q")
        self.stub("pbpaste", "printf '%s' 'old clipboard'")
        p = self.call("ask", "commit", "--no-copy", FLOWKIT_CLAUDE_BIN=self.stub("claude", "cat"))
        self.assertEqual((p.returncode, p.stdout), (1, ""))
        self.assertIn("no staged diff", p.stderr)

    def test_commit_reports_git_failure(self):
        self.stub("git", "printf 'fixture error' >&2; exit 1")
        self.stub("pbpaste", "printf 'old clipboard'")
        p = self.call("ask", "commit", FLOWKIT_IGNORE_STDIN="1",
                      FLOWKIT_CLAUDE_BIN=self.stub("claude", "cat"))
        self.assertEqual((p.returncode, p.stdout), (1, ""))
        self.assertIn("fixture error", p.stderr)

    def test_capture_done_does_not_lose_an_append(self):
        capture = runpy.run_path(str(ROOT / "bin/capture"))
        main = capture["main"]
        open_items = capture["open_items"]
        self.inbox.write_text("# Inbox\n\n- [ ] first\n")
        deferred = False

        def interleave(lines):
            nonlocal deferred
            with self.inbox.open("a") as writer:
                try:
                    fcntl.flock(writer, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    deferred = True
                else:
                    writer.write("- [ ] second\n")
            return open_items(lines)

        with patch.dict(main.__globals__, {"open_items": interleave}), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main(["--done", "1"]), 0)
        if deferred:
            p = self.call("capture", "second", FLOWKIT_NOW="2026-09-21 14:03")
            self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("- [x] first\n", self.inbox.read_text())
        self.assertIn("second\n", self.inbox.read_text())

    def test_capture_relative_inbox_path(self):
        p = self.call("capture", "first", FLOWKIT_INBOX="local inbox.md")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("first\n", (self.home / "local inbox.md").read_text())

    def test_capture_rejects_zero_index(self):
        self.inbox.write_text("- [ ] first\n")
        p = self.call("capture", "--done", "0", "second")
        self.assertEqual(p.returncode, 1)
        self.assertIn("no open item 0", p.stderr)
        self.assertEqual(self.inbox.read_text(), "- [ ] first\n")

    def test_flow_real_timer_finishes(self):
        self.flow_config(end_sound="")
        self.stub("osascript", ":")
        p = self.call("flow", "start", "0.02", "fixture")
        self.assertEqual(p.returncode, 0, p.stderr)
        deadline = time.monotonic() + 3
        while (self.state / "session.json").exists() and time.monotonic() < deadline:
            time.sleep(0.025)
        self.assertFalse((self.state / "session.json").exists(), "timer left the session active")
        entry = json.loads((self.state / "flow-log.jsonl").read_text())
        self.assertEqual((entry["goal"], entry["completed"]), ("fixture", True))

    def test_flow_rejects_invalid_durations(self):
        self.flow_config()
        for value in ("nan", "inf"):
            with self.subTest(value=value):
                p = self.call("flow", "start", value, FLOWKIT_DRY_RUN="1")
                self.assertEqual(p.returncode, 2, p.stderr)
        self.assertEqual(self.call("flow", "start", "20", FLOWKIT_DRY_RUN="1").returncode, 0)
        before = (self.state / "session.json").read_bytes()
        p = self.call("flow", "extend", "-30", FLOWKIT_DRY_RUN="1")
        self.assertEqual(p.returncode, 2, p.stderr)
        self.assertEqual((self.state / "session.json").read_bytes(), before)

    def test_unowned_flow_callback_keeps_session(self):
        self.flow_config(end_sound="")
        self.stub("osascript", ":")
        self.assertEqual(self.call("flow", "start", FLOWKIT_DRY_RUN="1").returncode, 0)
        p = self.call("flow", "_end")
        self.assertTrue((self.state / "session.json").exists(), p.stderr)
        self.assertEqual(p.returncode, 1)

    def worktree(self):
        dev = self.home / "dev"
        dev.mkdir()
        repo, wt = dev / "main repo", dev / "linked tree"
        self.git("init", "-q", "-b", "main", str(repo))
        (repo / ".gitignore").write_text("notes.local\n")
        self.git("add", ".gitignore", cwd=repo)
        self.git("commit", "-qm", "init", cwd=repo)
        self.git("worktree", "add", "-qb", "linked", str(wt), cwd=repo)
        return dev, repo, wt

    def scan_worktree(self, dev, wt):
        p = self.call("lean", "--json", "--no-system", "--dev", str(dev))
        self.assertEqual(p.returncode, 0, p.stderr)
        return next(row for row in json.loads(p.stdout) if row["id"] == "worktree:" + str(wt))

    def test_lean_keeps_ignored_files_in_worktree(self):
        dev, repo, wt = self.worktree()
        (wt / "notes.local").write_text("keep this")
        item = self.scan_worktree(dev, wt)
        self.assertEqual((item["recommend"], item["risk"]), (False, "review"))
        self.assertEqual(shlex.split(item["action"]), ["git", "-C", str(repo), "worktree", "remove", str(wt)])

    def test_lean_requires_successful_worktree_status(self):
        dev, _, wt = self.worktree()
        git = shlex.quote(shutil.which("git"))
        self.stub("git", 'if [ "$3" = status ]; then exit 1; fi\nexec ' + git + ' "$@"')
        item = self.scan_worktree(dev, wt)
        self.assertEqual((item["recommend"], item["reason"]), (False, "could not check worktree status"))

    def test_jarvis_captures_with_same_timestamp_and_slug(self):
        jarvis = runpy.run_path(str(ROOT / "bin/jarvis"))
        capture = jarvis["capture"]
        with patch.object(capture.__globals__["datetime"], "datetime") as dt:
            dt.now.return_value.strftime.return_value = "2026-12-01-123000"
            a = Path(capture("one two three four five six Monday"))
            b = Path(capture("one two three four five six Tuesday"))
        self.assertNotEqual(a, b)
        self.assertIn("Monday", a.read_text())
        self.assertIn("Tuesday", b.read_text())

    def test_jarvis_matches_complete_question_prefixes(self):
        is_question = runpy.run_path(str(ROOT / "bin/jarvis"))["is_question"]
        self.assertFalse(is_question("Checkpoint for tomorrow"))
        self.assertTrue(is_question("Claude, tell me the time"))
