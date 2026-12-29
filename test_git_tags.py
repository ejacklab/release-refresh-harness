"""Offline integration tests with disposable Git remotes and mock tag-push events."""

import contextlib
import io
import json
import os
import pathlib
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

import release_refresh as rr


@unittest.skipUnless(shutil.which("git"), "Git is required for tags-only tests")
class GitTags(unittest.TestCase):
    repos = ("demo/service", "demo/settings")
    branch = "deploy"
    tag = "v1"
    ref = "refs/tags/v1"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = pathlib.Path(tmp.name)
        self.config = self.root / "config.json"
        self.plan = self.root / "plan.json"
        self.backups = self.root / "backups"
        self.settings = {"repos": self.repos, "branch": self.branch, "tag": self.tag,
                         "git_base_url": self.root.as_uri()}
        self.config.write_text(json.dumps(self.settings))
        env = mock.patch.dict(os.environ, {
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "Test", "GIT_COMMITTER_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.org", "GIT_COMMITTER_EMAIL": "test@example.org"})
        env.start()
        self.addCleanup(env.stop)
        for key in ("GH_TOKEN", "GITHUB_TOKEN", "GIT_DIR", "GIT_WORK_TREE", "GIT_CONFIG_COUNT"):
            os.environ.pop(key, None)
        for name in ("REPOS", "TAG", "BRANCH"):
            self.addCleanup(setattr, rr, name, getattr(rr, name))
        self.old, self.new = {}, {}
        for repo in self.repos:
            self.remote(repo).mkdir(parents=True)
            self.git(repo, "init", "--bare", "-q")
            tree = self.git(repo, "mktree")
            self.old[repo] = self.git(repo, "commit-tree", tree, "-m", "old " + repo)
            self.new[repo] = self.git(repo, "commit-tree", tree, "-p", self.old[repo],
                                      "-m", "new " + repo)
            self.git(repo, "update-ref", f"refs/heads/{self.branch}", self.new[repo])
            self.git(repo, "update-ref", self.ref, self.old[repo])
            self.git(repo, "update-ref", "refs/tags/other", self.old[repo])
            # A stand-in for a deployment listening to tag push events.
            self.hook(repo, "post-receive", 'cat >> events')

    def remote(self, repo):
        return self.root / (repo + ".git")

    def git(self, repo, *args):
        return subprocess.run(["git", *args], cwd=self.remote(repo), input="", text=True,
                              capture_output=True, check=True).stdout.strip()

    def hook(self, repo, name, script):
        path = self.remote(repo) / "hooks" / name
        path.write_text("#!/bin/sh\n" + script + "\n")
        path.chmod(0o755)

    def events(self, repo):
        path = self.remote(repo) / "events"
        return path.read_text().splitlines() if path.exists() else []

    def run_cli(self, *args):
        out = io.StringIO()
        argv = ["--tags-only", "--config", str(self.config), "--plan", str(self.plan),
                "--backup-dir", str(self.backups), *args]
        with mock.patch.object(rr, "GitHub", side_effect=AssertionError("unexpected REST call")), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            try:
                code = rr.main(argv)
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue()

    def preview(self, *args):
        code, out = self.run_cli(*args)
        self.assertEqual(code, 0, out)
        self.assertFalse(any(self.events(repo) for repo in self.repos))
        self.assertFalse(self.backups.exists())
        self.assertEqual(json.loads(self.plan.read_text())["mode"], "tags-only")
        return out

    def report(self):
        [path] = self.backups.glob("*/report.json")
        return json.loads(path.read_text())

    def test_read_only_preview_then_only_the_named_tag_pushes(self):
        out = self.preview()
        for repo in self.repos:
            self.assertIn(self.old[repo], out)
            self.assertIn(self.new[repo], out)
        code, out = self.run_cli("--apply")
        self.assertEqual(code, 0, out)
        for repo in self.repos:
            self.assertEqual(self.events(repo), [f"{self.old[repo]} {self.new[repo]} {self.ref}"])
            self.assertEqual(self.git(repo, "rev-parse", self.ref), self.new[repo])
            self.assertEqual(self.git(repo, "rev-parse", "refs/tags/other"), self.old[repo])
            self.assertEqual(self.report()[repo]["sha"], self.new[repo])
        self.assertEqual(self.run_cli()[0], 0)
        code, out = self.run_cli("--apply")
        self.assertEqual(code, 0, out)
        self.assertEqual(out.count(": SKIPPED"), 2)
        self.assertTrue(all(len(self.events(repo)) == 1 for repo in self.repos))

    def test_selected_annotated_tag_preserves_message(self):
        repo, other = self.repos
        self.git(repo, "tag", "-fa", self.tag, self.old[repo], "-m", "line 1\n\nmessage ü")
        self.preview("--repo", "service")
        code, out = self.run_cli("--repo", repo, "--apply")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.git(repo, "rev-parse", self.ref + "^{}"), self.new[repo])
        self.assertIn("line 1\n\nmessage ü", self.git(repo, "cat-file", "tag", self.ref))
        self.assertEqual(self.events(other), [])

    def test_signed_tag_blocks_all_updates(self):
        repo = self.repos[1]
        self.git(repo, "tag", "-fa", self.tag, self.old[repo], "-m",
                 "message\n-----BEGIN SSH SIGNATURE-----\nmock")
        self.preview()
        code, out = self.run_cli("--apply")
        self.assertEqual(code, 1, out)
        self.assertIn("signed", out)
        self.assertFalse(any(self.events(repo) for repo in self.repos))

    def test_apply_requires_matching_mode_and_selection(self):
        self.assertEqual(self.run_cli("--apply")[0], 1)
        self.assertEqual(self.run_cli("--full")[0], 2)
        self.assertEqual(self.run_cli("--repo", "foreign")[0], 2)
        self.preview()
        self.assertEqual(self.run_cli("--apply", "--repo", "settings")[0], 1)
        plan = json.loads(self.plan.read_text())
        self.plan.write_text(json.dumps({**plan, "mode": "full"}))
        self.assertEqual(self.run_cli("--apply")[0], 1)
        self.assertFalse(any(self.events(repo) for repo in self.repos))

    def test_missing_tag_invalidates_previous_plan(self):
        self.preview()
        self.git(self.repos[1], "update-ref", "-d", self.ref)
        code, out = self.run_cli()
        self.assertEqual(code, 1)
        self.assertIn("MISSING: tag", out)
        self.assertFalse(self.plan.exists())
        self.assertEqual(self.run_cli("--apply")[0], 1)

    def test_branch_drift_stops_before_any_push(self):
        self.preview()
        repo = self.repos[1]
        self.git(repo, "update-ref", "refs/heads/deploy", self.old[repo])
        code, out = self.run_cli("--apply")
        self.assertEqual(code, 1)
        self.assertIn("changed since the preview", out)
        self.assertFalse(any(self.events(repo) for repo in self.repos))

    def test_second_push_preflight_failure_prevents_first_push(self):
        self.preview()
        run_git = rr.git

        def reject(repo, command, *args, **kwargs):
            if repo == self.repos[1] and command == "push" and "--dry-run" in args:
                raise rr.Stop("read-only credentials")
            return run_git(repo, command, *args, **kwargs)

        with mock.patch.object(rr, "git", reject):
            code, out = self.run_cli("--apply", "--rollback")
        self.assertEqual(code, 1, out)
        self.assertIn("read-only credentials", out)
        self.assertFalse(any(self.events(repo) for repo in self.repos))

    def test_failed_readback_rolls_back_the_current_repository(self):
        first, second = self.repos
        self.preview()
        inspect = rr.TagsOnly.inspect

        def unavailable(harness, repo):
            if repo == first and len(self.events(first)) == 1:
                raise rr.Stop("cannot verify the push")
            return inspect(harness, repo)

        with mock.patch.object(rr.TagsOnly, "inspect", unavailable):
            code, out = self.run_cli("--apply", "--rollback")
        self.assertEqual(code, 1, out)
        self.assertIn("cannot verify the push", out)
        self.assertEqual(self.git(first, "rev-parse", self.ref), self.old[first])
        self.assertEqual(self.report()[first]["status"], "rolled back")
        self.assertEqual(self.report()[second]["status"], "not started")
        self.assertEqual(self.events(second), [])

    def test_push_instead_of_cannot_redirect_update_to_fork(self):
        repo = self.repos[0]
        fork = self.root / "fork" / (repo + ".git")
        shutil.copytree(self.remote(repo), fork)
        cfg = self.root / "gitconfig"
        base = self.root.as_uri()
        cfg.write_text(f'[url "{base}/fork/"]\n    pushInsteadOf = {base}/\n')
        os.environ["GIT_CONFIG_GLOBAL"] = str(cfg)
        self.preview("--repo", repo)
        code, out = self.run_cli("--repo", repo, "--apply")
        self.assertEqual(code, 1, out)
        self.assertIn("Git fetch and push URLs differ", out)
        self.assertFalse((fork / "events").exists())
        self.assertEqual(self.events(repo), [])

    def test_credential_url_rejected_without_echoing(self):
        self.settings["git_base_url"] = "https://user:mock_credential_123@example.org"
        self.config.write_text(json.dumps(self.settings))
        code, out = self.run_cli()
        self.assertEqual(code, 1)
        self.assertNotIn("mock_credential_123", out)
        self.assertFalse(self.plan.exists())

    def test_second_push_refused_default_keeps_first(self):
        first, second = self.repos
        self.hook(second, "pre-receive", "exit 1")
        self.preview()
        code, out = self.run_cli("--apply")
        self.assertEqual(code, 1, out)
        self.assertEqual(self.git(first, "rev-parse", self.ref), self.new[first])
        self.assertEqual(self.report()[first]["status"], "refreshed")
        self.assertEqual(self.report()[second]["status"], "failed")
        self.assertEqual(self.events(second), [])

    def test_second_push_refused_rollback_restores_exact_annotation(self):
        first, second = self.repos
        self.git(first, "tag", "-fa", self.tag, self.old[first], "-m", "original")
        original = self.git(first, "rev-parse", self.ref)
        self.hook(second, "pre-receive", "exit 1")
        self.preview()
        code, out = self.run_cli("--apply", "--rollback-on-failure")
        self.assertEqual(code, 1, out)
        self.assertEqual(self.report()[first]["status"], "rolled back", out)
        self.assertEqual(self.git(first, "rev-parse", self.ref), original)
        self.assertEqual(len(self.events(first)), 2)
        self.assertEqual(self.events(second), [])

    def test_concurrent_move_defeats_forward_and_rollback_leases(self):
        first, second = self.repos
        moved = {r: self.git(r, "commit-tree", self.git(r, "mktree"), "-m", "concurrent")
                 for r in self.repos}
        push = rr.TagsOnly.push

        def race(harness, state, *args):
            if state["repo"] == second:
                for repo in self.repos:
                    self.git(repo, "update-ref", self.ref, moved[repo])
            return push(harness, state, *args)

        self.preview()
        with mock.patch.object(rr.TagsOnly, "push", race):
            code, out = self.run_cli("--apply", "--rollback")
        self.assertEqual(code, 1, out)
        self.assertEqual(self.report()[first]["status"], "rollback failed", out)
        self.assertEqual(self.report()[second]["status"], "failed")
        for repo in self.repos:
            self.assertEqual(self.git(repo, "rev-parse", self.ref), moved[repo])
