"""Full-mode evaluators, run against an in-process mock GitHub API.

    python -m unittest -v test_release_refresh
"""
import contextlib
import hashlib
import io
import json
import os
import pathlib
import re
import tempfile
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

import release_refresh as rr

MAIN, CONFIG = "example-org/app-service", "example-org/app-service-config"
SETTINGS = {"repos": [MAIN, CONFIG], "branch": "release-branch", "tag": "RELEASE_1_0"}
rr.REPOS, rr.BRANCH, rr.TAG = (MAIN, CONFIG), SETTINGS["branch"], SETTINGS["tag"]
TOKEN = "ghp_PLANTED_FAKE_TOKEN_123"
OLD = {MAIN: "a" * 40, CONFIG: "b" * 40}
NEW = {MAIN: "c" * 40, CONFIG: "d" * 40}
DEFAULT_BRANCH_SHA = "e" * 40


class MockGitHub:
    def __init__(self):
        self.calls, self.fail, self.on_call = [], {}, None
        self.publications = []
        self.download_auth = []
        self.truncate = None
        self.scopes = "repo, workflow"
        self.next_id = 1000
        self.repos = {}
        for n, repo in enumerate(rr.REPOS, 1):
            data = f"binary-{n}".encode()
            self.repos[repo] = {
                "push": True, "rulesets": [], "notes": {},
                "refs": {f"heads/{rr.BRANCH}": ("commit", NEW[repo]),
                         "heads/main": ("commit", DEFAULT_BRANCH_SHA),
                         f"tags/{rr.TAG}": ("commit", OLD[repo]),
                         "tags/OTHER": ("commit", OLD[repo])},
                "releases": {
                    n: self.release(n, rr.TAG, f"Release {n}", f"Notes {n}\r\nÜ line", True,
                                    [self.asset(n * 10, "app.zip", data, "Main app")]),
                    n + 50: self.release(n + 50, "OTHER", "Other", "keep", False, [])},
                "latest": n + 50}
        mock_self = self

        class Handler(BaseHTTPRequestHandler):
            def handle_any(self):
                mock_self.handle(self)
            do_GET = do_POST = do_PATCH = do_DELETE = handle_any

            def log_message(self, *args):
                pass

        # Second port = "another host" for asset downloads.
        self.servers = [ThreadingHTTPServer(("127.0.0.1", 0), Handler) for _ in range(2)]
        for server in self.servers:
            threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
        self.url, self.cdn = [f"http://127.0.0.1:{s.server_port}" for s in self.servers]

    def close(self):
        for server in self.servers:
            server.shutdown()
            server.server_close()

    @staticmethod
    def asset(aid, name, data, label=""):
        return {"id": aid, "name": name, "label": label, "content_type": "application/zip",
                "size": len(data), "digest": "sha256:" + hashlib.sha256(data).hexdigest(),
                "state": "uploaded", "updated_at": "2026-12-01", "data": data}

    @staticmethod
    def release(rid, tag, name, body, prerelease, assets):
        return {"id": rid, "tag_name": tag, "name": name, "body": body, "draft": False,
                "prerelease": prerelease, "immutable": False, "assets": assets}

    @property
    def writes(self):
        return [c for c in self.calls if c[0] != "GET"]

    def view(self, repo, rel):
        out = {k: v for k, v in rel.items() if k != "assets"}
        out["html_url"] = f"https://github.example/{repo}/releases/{rel['id']}"
        out["upload_url"] = f"{self.url}/up/{repo}/{rel['id']}/assets{{?name,label}}"
        return out

    def handle(self, h):
        body = h.rfile.read(int(h.headers.get("Content-Length") or 0))
        url = urllib.parse.urlsplit(h.path)
        if url.path.startswith("/cdn/"):
            self.download_auth.append(h.headers.get("Authorization"))
            aid = int(url.path.split("/")[-1])
            data = next(a["data"] for r in self.repos.values() for rel in r["releases"].values()
                        for a in rel["assets"] if a["id"] == aid)
            return self.send(h, 200, data)
        self.calls.append((h.command, url.path))
        if self.on_call:
            self.on_call(h.command, url.path)
        if self.truncate and re.search(self.truncate, url.path):
            h.send_response(200)
            h.send_header("Content-Length", "999")
            h.end_headers()
            h.wfile.write(b"[")
            h.close_connection = True
            return None
        for (method, pattern), status in self.fail.items():
            if h.command == method and re.search(pattern, url.path):
                return self.send(h, status, {"message": f"forced failure {TOKEN}"})
        status, result, headers = self.route(h.command, url, body, h.headers)
        self.send(h, status, result, headers)

    @staticmethod
    def send(h, status, result, headers=None):
        data = result if isinstance(result, bytes) else (
            b"" if result is None else json.dumps(result).encode())
        h.send_response(status)
        for key, value in (headers or {}).items():
            h.send_header(key, value)
        h.send_header("Content-Length", str(len(data)))
        h.end_headers()
        h.wfile.write(data)

    def route(self, method, url, body, headers):
        missing = (404, {"message": "Not Found"}, None)
        upload = url.path.startswith("/up/")
        m = re.fullmatch(r"/(?:repos|up)/([^/]+/[^/]+)(?:/(.*))?", url.path)
        repo, rest = m.group(1), m.group(2) or ""
        if repo not in self.repos:
            return missing
        r = self.repos[repo]
        query = dict(urllib.parse.parse_qsl(url.query))
        if upload:
            rel = r["releases"][int(rest.split("/")[0])]
            self.next_id += 1
            asset = self.asset(self.next_id, query["name"], body, query.get("label", ""))
            asset["content_type"] = headers["Content-Type"]
            rel["assets"].append(asset)
            return 201, {"id": asset["id"]}, None
        data = json.loads(body) if body else {}
        if rest == "":
            extra = {"X-OAuth-Scopes": self.scopes} if self.scopes is not None else {}
            return 200, {"full_name": r.get("full_name", repo), "private": True, "permissions": {"push": r["push"]}}, extra
        if rest == "rulesets":
            return 200, [{k: s[k] for k in ("id", "target", "enforcement")}
                         for s in r["rulesets"]], None
        if rest.startswith("rulesets/"):
            return 200, next(s for s in r["rulesets"] if s["id"] == int(rest[9:])), None
        if method == "GET" and rest.startswith("git/ref/"):
            if rest[8:] not in r["refs"]:
                return missing
            kind, sha = r["refs"][rest[8:]]
            return 200, {"object": {"type": kind, "sha": sha}}, None
        if method == "DELETE" and rest.startswith("git/refs/"):
            del r["refs"][rest[9:]]
            for rel in r["releases"].values():  # GitHub turns the release into a draft
                if f"tags/{rel['tag_name']}" == rest[9:]:
                    rel["draft"] = True
            return 204, None, None
        if method == "PATCH" and rest.startswith("git/refs/"):
            name = rest[9:]
            if name not in r["refs"] or not data.get("force"):
                return missing
            r["refs"][name] = ("tag" if data["sha"] in r["notes"] else "commit", data["sha"])
            return 200, {}, None
        if rest == "git/refs":
            name = data["ref"][5:]
            if name in r["refs"]:
                return 422, {"message": "Reference already exists"}, None
            r["refs"][name] = ("tag" if data["sha"] in r["notes"] else "commit", data["sha"])
            return 201, {}, None
        if rest == "git/tags":
            sha = "f" * 40
            r["notes"][sha] = {"sha": sha, "message": data["message"],
                               "object": {"type": "commit", "sha": data["object"]}}
            return 201, r["notes"][sha], None
        if rest.startswith("git/tags/"):
            return 200, r["notes"][rest[9:]], None
        if rest == "releases" and method == "GET":
            return 200, [self.view(repo, x) for x in r["releases"].values()], None
        if rest == "releases":
            self.next_id += 1
            rel = self.release(self.next_id, data["tag_name"], data["name"], data["body"],
                               data["prerelease"], [])
            rel["draft"] = data["draft"]
            r["releases"][rel["id"]] = rel
            if not rel["draft"]:
                self.publications.append((repo, rel["tag_name"]))
            if data.get("make_latest") == "true":
                r["latest"] = rel["id"]
            return 201, self.view(repo, rel), None
        if rest == "releases/latest":
            rel = r["releases"].get(r["latest"])
            return (200, self.view(repo, rel), None) if rel else missing
        if rest.startswith("releases/tags/"):
            for rel in r["releases"].values():
                if rel["tag_name"] == rest[14:] and not rel["draft"]:
                    return 200, self.view(repo, rel), None
            return missing
        if rest.startswith("releases/assets/"):
            return 302, None, {"Location": f"{self.cdn}/cdn/{rest[16:]}"}
        rid = int(rest.split("/")[1])
        if rest.endswith("/assets"):
            return 200, [{k: v for k, v in a.items() if k != "data"}
                         for a in r["releases"][rid]["assets"]], None
        if method == "DELETE":
            del r["releases"][rid]
            return 204, None, None
        if method == "PATCH":
            if r["releases"][rid]["draft"] and not data["draft"]:
                self.publications.append((repo, r["releases"][rid]["tag_name"]))
            r["releases"][rid].update(draft=data["draft"], prerelease=data["prerelease"])
            if data["make_latest"] == "true":
                r["latest"] = rid
            return 200, self.view(repo, r["releases"][rid]), None
        raise AssertionError(f"unhandled {method} {url.path}")


class Case(unittest.TestCase):
    def setUp(self):
        self.gh = MockGitHub()
        self.addCleanup(self.gh.close)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = pathlib.Path(tmp.name)
        self.config = self.dir / "config.json"
        self.config.write_text(json.dumps(SETTINGS), encoding="utf-8")
        patch = mock.patch.object(rr, "READBACK_WAIT", 0)
        patch.start()
        self.addCleanup(patch.stop)

    def run_cli(self, *args):
        out = io.StringIO()
        argv = [*args, "--api-url", self.gh.url, "--plan", str(self.dir / "plan.json"),
                "--config", str(self.config),
                "--backup-dir", str(self.dir / "backups")]
        with mock.patch.dict(os.environ, {"GH_TOKEN": TOKEN}), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            try:
                code = rr.main(argv)
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue()

    def refresh(self, *args):
        code, out = self.run_cli(*args)
        self.assertEqual(code, 0, out)
        self.gh.calls.clear()
        return self.run_cli(*args, "--apply")

    def live(self, repo):
        return [r for r in self.gh.repos[repo]["releases"].values() if r["tag_name"] == rr.TAG]

    def assert_blocked(self, text, *args):
        code, out = self.run_cli(*args)
        self.assertEqual(code, 1, out)
        self.assertIn(text, out)
        code, _ = self.run_cli(*args, "--apply")
        self.assertEqual(code, 1)
        self.assertEqual(self.gh.writes, [])


class E01_Scope(Case):
    def test_default_is_both(self):
        _, out = self.run_cli()
        self.assertIn(MAIN + "\n", out)
        self.assertIn(CONFIG + "\n", out)

    def test_either_can_be_selected(self):
        for repo, other in ((MAIN, CONFIG), (CONFIG, MAIN)):
            self.gh.calls.clear()
            code, _ = self.refresh("--repo", repo)
            self.assertEqual(code, 0)
            self.assertFalse([c for c in self.gh.calls if re.search(f"/{other}(/|$)", c[1])])

    def test_missing_or_bad_config_stops(self):
        for text in (None, "{", "{}", json.dumps({**SETTINGS, "repos": []}),
                     json.dumps({**SETTINGS, "repos": ["no-owner"]}),
                     json.dumps({**SETTINGS, "repos": ["a/same", "b/same"]}),
                     json.dumps({**SETTINGS, "tag": "../x"})):
            with self.subTest(text):
                self.config.unlink(missing_ok=True)
                if text is not None:
                    self.config.write_text(text, encoding="utf-8")
                code, out = self.run_cli()
                self.assertEqual((code, self.gh.calls), (1, []), out)

    def test_renamed_repo_stops(self):
        self.gh.repos[CONFIG]["full_name"] = "example-org/renamed"
        self.assert_blocked("now resolves to example-org/renamed")

    def test_other_repo_rejected(self):
        code, _ = self.run_cli("--repo", "example-org/something-else")
        self.assertEqual((code, self.gh.calls), (2, []))


class E02_PinnedSha(Case):
    def test_each_repo_gets_its_own_branch_sha(self):
        code, out = self.refresh()
        self.assertEqual(code, 0, out)
        for repo in rr.REPOS:
            self.assertEqual(self.gh.repos[repo]["refs"][f"tags/{rr.TAG}"], ("commit", NEW[repo]))

    def test_missing_branch_stops_instead_of_using_default(self):
        del self.gh.repos[CONFIG]["refs"][f"heads/{rr.BRANCH}"]
        self.assert_blocked("MISSING: branch")


class E03_Preview(Case):
    def test_preview_never_writes_and_shows_fields(self):
        code, out = self.run_cli()
        self.assertEqual((code, self.gh.writes), (0, []))
        for repo in rr.REPOS:
            for text in (repo, OLD[repo], NEW[repo]):
                self.assertIn(text, out)
        self.assertIn("planned actions", out)

    def test_apply_needs_a_preview(self):
        code, out = self.run_cli("--apply")
        self.assertEqual((code, self.gh.writes), (1, []))
        self.assertIn("Run a preview first", out)


class E04_Credentials(Case):
    def test_token_never_leaks(self):
        outputs = [self.run_cli("--repo", CONFIG)[1], self.run_cli("--repo", CONFIG, "--apply")[1]]
        self.gh.fail[("DELETE", "/releases/1$")] = 500
        outputs += [self.run_cli()[1], self.run_cli("--apply")[1]]
        self.assertIn("forced failure ***", outputs[-1])
        for text in outputs:
            self.assertNotIn(TOKEN, text)
        for path in self.dir.rglob("*"):
            if path.is_file():
                self.assertNotIn(TOKEN.encode(), path.read_bytes(), path)
        self.assertNotRegex(pathlib.Path(rr.__file__).read_text(encoding="utf-8"),
                            r"gh[pousr]_\w{10,}|github_pat_\w+")

    def test_token_inside_release_notes_stops(self):
        self.gh.repos[MAIN]["releases"][1]["body"] = f"oops {TOKEN}"
        self.assert_blocked("contains your token")
        self.assertEqual([p for p in self.dir.rglob("*") if p.is_file() and p != self.config], [])

    def test_token_inside_second_binary_asset_stops_before_persistence(self):
        data = b"\xff\x00" + TOKEN.encode() + b"\x00\x80"
        self.live(CONFIG)[0]["assets"].append(self.gh.asset(21, "secret.zip", data))
        code, out = self.refresh()
        self.assertEqual((code, self.gh.writes), (1, []))
        self.assertIn("secret.zip", out)
        self.assertIn("contains your token", out)
        self.assertNotIn(TOKEN, out)
        self.assertFalse(list(self.dir.rglob("secret.zip")))
        for path in self.dir.rglob("*"):
            if path.is_file():
                self.assertNotIn(TOKEN.encode(), path.read_bytes(), path)

    def test_similar_binary_data_preserved(self):
        data = b"\xff\x00" + TOKEN[:-1].encode() + b"\x00\x80"
        self.live(MAIN)[0]["assets"] = [self.gh.asset(10, "app.zip", data)]
        code, out = self.refresh("--repo", MAIN)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.live(MAIN)[0]["assets"][0]["data"], data)

    def test_token_not_sent_to_download_host(self):
        self.refresh()
        self.assertEqual(self.gh.download_auth, [None, None])


class E05_CheckAllFirst(Case):
    """The second repo is the blocked one, so the first must stay untouched."""

    def ruleset(self, **changes):
        base = {"id": 7, "name": "protect", "target": "tag", "enforcement": "active",
                "conditions": {"ref_name": {"include": ["refs/tags/**/*"], "exclude": []}},
                "rules": [{"type": "deletion"}], "current_user_can_bypass": "never"}
        self.gh.repos[CONFIG]["rulesets"] = [{**base, **changes}]

    def test_insufficient_permission(self):
        self.gh.repos[CONFIG]["push"] = False
        self.assert_blocked("do not have write permission")

    def test_uncertain_permission(self):
        self.gh.scopes = None
        self.assert_blocked("uncertain")

    def test_token_without_scope(self):
        self.gh.scopes = "read:org"
        self.assert_blocked("lacks the 'repo' scope")

    def test_immutable_release(self):
        self.gh.repos[CONFIG]["releases"][2]["immutable"] = True
        self.assert_blocked("immutable")

    def test_tag_rules(self):
        self.ruleset()
        self.assert_blocked("tag ruleset 'protect'")

    def test_unreadable_tag_rules(self):
        self.gh.fail[("GET", "/rulesets$")] = 403
        self.assert_blocked("could not be checked")

    def test_unrelated_tag_rules_are_ignored(self):
        self.ruleset(conditions={"ref_name": {"include": ["refs/tags/v*"], "exclude": []}})
        self.assertEqual(self.refresh()[0], 0)

    def test_unpreservable_asset(self):
        self.gh.repos[CONFIG]["releases"][2]["assets"][0]["state"] = "starter"
        self.assert_blocked("cannot be preserved")

    def test_download_error_says_nothing_changed(self):
        self.assertEqual(self.run_cli()[0], 0)
        self.gh.fail[("GET", "/releases/assets/20")] = 500
        code, out = self.run_cli("--apply")
        self.assertEqual((code, self.gh.writes), (1, []))
        self.assertIn("Nothing was changed", out)

    def test_corrupt_download(self):
        self.gh.repos[CONFIG]["releases"][2]["assets"][0]["data"] = b"damaged!"
        code, out = self.refresh()
        self.assertEqual((code, self.gh.writes), (1, []))
        self.assertIn("does not match", out)

    def test_missing_release_or_tag_stops_and_says_which(self):
        del self.gh.repos[CONFIG]["releases"][2]
        self.assert_blocked(f"MISSING: published release {rr.TAG}")
        del self.gh.repos[CONFIG]["refs"][f"tags/{rr.TAG}"]
        self.assert_blocked(f"MISSING: tag {rr.TAG}")


class E06_Backup(Case):
    def test_backup_complete_before_first_delete(self):
        seen = []

        def snapshot(method, path):
            if method == "DELETE" and not seen:
                seen.extend(p for p in self.dir.glob("backups/*/*") if p.is_dir())
                for n, repo in enumerate(rr.REPOS, 1):
                    folder = next(p for p in seen if p.name == repo.split("/")[1])
                    state = json.loads((folder / "state.json").read_text(encoding="utf-8"))
                    rel = state["release"]
                    checks.append((state["tag"]["ref_sha"], rel["title"], rel["prerelease"],
                                   (folder / "notes.md").read_bytes().decode(),
                                   (folder / "assets/app.zip").read_bytes()))
        checks = []
        self.gh.on_call = snapshot
        self.assertEqual(self.refresh()[0], 0)
        self.assertEqual(checks, [
            (OLD[repo], f"Release {n}", True, f"Notes {n}\r\nÜ line", f"binary-{n}".encode())
            for n, repo in enumerate(rr.REPOS, 1)])


class E07_ChangedSincePreview(Case):
    def test_any_change_stops(self):
        changes = {
            "branch": lambda r: r["refs"].update({f"heads/{rr.BRANCH}": ("commit", "9" * 40)}),
            "tag": lambda r: r["refs"].update({f"tags/{rr.TAG}": ("commit", "8" * 40)}),
            "notes": lambda r: r["releases"][2].update(body="edited"),
            "asset": lambda r: r["releases"][2]["assets"][0].update(updated_at="later"),
        }
        for name, change in changes.items():
            with self.subTest(name):
                self.assertEqual(self.run_cli()[0], 0)
                change(self.gh.repos[CONFIG])
                code, out = self.run_cli("--apply")
                self.assertEqual((code, self.gh.writes), (1, []))
                self.assertIn("changed since the preview", out)

    def test_change_during_backup_stops(self):
        def change(method, path):
            if "/releases/assets/20" in path:
                self.gh.repos[MAIN]["refs"][f"heads/{rr.BRANCH}"] = ("commit", "9" * 40)
        self.gh.on_call = change
        code, _ = self.refresh()
        self.assertEqual((code, self.gh.writes), (1, []))

    def assert_config_blocks_all(self, trigger, change):
        # The last backup is where a per-repository check alone misses drift.
        def during_backup(method, path):
            if method == "GET" and path == trigger:
                change()
        self.gh.on_call = during_backup
        code, out = self.refresh()
        self.assertIn(("GET", trigger), self.gh.calls)
        self.assertEqual((code, self.gh.writes), (1, []), out)
        self.assertIn(CONFIG, out.split("STOPPED:")[-1])
        self.assertIn("preview", out.split("STOPPED:")[-1].lower())
        self.assertNotIn(": REFRESHED", out)
        self.assertNotIn(": SKIPPED", out)
        self.assertEqual([self.live(r)[0]["id"] for r in (MAIN, CONFIG)], [1, 2])
        [report_path] = self.dir.glob("backups/*/report.json")
        report = json.loads(report_path.read_text(encoding="utf-8"))
        for repo in (MAIN, CONFIG):
            self.assertEqual(report[repo]["status"], "not started")
            self.assertEqual(report[repo]["completed"], [])
            self.assertTrue(report[repo]["recovery"])
        return out

    def advance_config(self):
        self.gh.repos[CONFIG]["refs"][f"heads/{rr.BRANCH}"] = ("commit", "9" * 40)

    def test_second_branch_changes_during_last_backup(self):
        self.assert_config_blocks_all(f"/repos/{CONFIG}/releases/assets/20", self.advance_config)

    def test_skipped_repo_changes_during_backup(self):
        self.gh.repos[CONFIG]["refs"][f"tags/{rr.TAG}"] = ("commit", NEW[CONFIG])
        self.assert_config_blocks_all(f"/repos/{MAIN}/releases/assets/10", self.advance_config)

    def test_second_branch_unreadable_after_backup(self):
        def block():
            self.gh.fail[("GET", f"/{CONFIG}/git/ref/heads/{rr.BRANCH}$")] = 503
        out = self.assert_config_blocks_all(f"/repos/{CONFIG}/releases/assets/20", block)
        self.assertIn("503", out)
        self.assertNotIn(TOKEN, out)

    def test_malformed_second_repo_response_after_backup(self):
        route = self.gh.route

        def malformed(method, url, body, headers):
            if method == "GET" and url.path == f"/repos/{CONFIG}":
                return 200, [], None
            return route(method, url, body, headers)

        def break_response():
            self.gh.route = malformed
        self.assert_config_blocks_all(f"/repos/{CONFIG}/releases/assets/20", break_response)

    def test_late_change_still_blocks_second_delete(self):
        def change(method, path):
            if method == "PATCH" and path.startswith(f"/repos/{MAIN}/releases/"):
                self.advance_config()
        self.gh.on_call = change
        code, out = self.refresh()
        self.assertEqual(code, 1, out)
        self.assertIn(f"{MAIN}: REFRESHED", out)
        self.assertIn(f"{CONFIG}: FAILED", out)
        self.assertFalse([p for _, p in self.gh.writes if f"/{CONFIG}/" in p])
        self.assertEqual(self.live(CONFIG)[0]["id"], 2)
        self.assertEqual(self.gh.repos[CONFIG]["refs"][f"tags/{rr.TAG}"], ("commit", OLD[CONFIG]))


class E08_Recreate(Case):
    def change_uploaded_asset(self, change):
        def before_publish(method, path):
            if method == "PATCH" and path.startswith(f"/repos/{MAIN}/releases/"):
                change(self.live(MAIN)[0]["assets"][-1])
        self.gh.on_call = before_publish

    def assert_verification_fails(self, reason="read-back check failed"):
        code, out = self.refresh()
        self.assertEqual(code, 1, out)
        self.assertIn(reason, out)
        self.assertIn(f"{MAIN}: FAILED", out)
        self.assertIn(f"{CONFIG}: NOT STARTED", out)
        self.assertNotIn(": REFRESHED", out)
        self.assertNotIn(TOKEN, out)
        self.assertFalse([p for _, p in self.gh.writes if f"/{CONFIG}/" in p])
        [report_path] = self.dir.glob("backups/*/report.json")
        report = json.loads(report_path.read_text(encoding="utf-8"))
        self.assertEqual(report[MAIN]["status"], "failed")
        self.assertIn("published release", report[MAIN]["completed"])
        self.assertNotIn("verified on GitHub", report[MAIN]["completed"])
        self.assertTrue(report[MAIN]["recovery"])
        return out

    def test_same_size_corruption_without_new_digest(self):
        self.change_uploaded_asset(lambda a: a.update(data=b"changed!", digest=None))
        self.assert_verification_fails()
        self.assertEqual(self.live(MAIN)[0]["assets"][0]["data"], b"changed!")

    def test_original_without_digest_still_checks_new_digest(self):
        del self.live(MAIN)[0]["assets"][0]["digest"]
        changed = b"changed!"
        digest = "sha256:" + hashlib.sha256(changed).hexdigest()
        self.change_uploaded_asset(lambda a: a.update(data=changed, digest=digest))
        self.assert_verification_fails()

    def test_intact_asset_with_neither_digest(self):
        self.live(MAIN)[0]["assets"][0]["digest"] = None
        self.change_uploaded_asset(lambda a: a.pop("digest"))
        code, out = self.refresh("--repo", MAIN)
        self.assertEqual(code, 0, out)
        [asset] = self.live(MAIN)[0]["assets"]
        self.assertEqual(asset["data"], b"binary-1")
        self.assertIn(("GET", f"/repos/{MAIN}/releases/assets/{asset['id']}"), self.gh.calls)
        self.assertEqual(self.gh.download_auth, [None, None])

    def test_unreadable_recreated_asset_cannot_pass_without_digest(self):
        def block(asset):
            asset["digest"] = None
            self.gh.fail[("GET", f"/releases/assets/{asset['id']}$")] = 503
        self.change_uploaded_asset(block)
        self.assert_verification_fails("503")

    def test_corruption_in_second_asset_with_neither_digest(self):
        extra = self.gh.asset(11, "second.zip", b"original")
        extra["digest"] = None
        self.live(MAIN)[0]["assets"].append(extra)
        self.change_uploaded_asset(lambda a: a.update(data=b"changed!", digest=None))
        out = self.assert_verification_fails()
        self.assertIn("asset 'second.zip'", out)
        self.assertEqual([a["data"] for a in self.live(MAIN)[0]["assets"]],
                         [b"binary-1", b"changed!"])

    def test_deleted_recreated_and_preserved(self):
        other = {r: json.dumps(self.gh.repos[r]["releases"][n + 50], default=str)
                 for n, r in enumerate(rr.REPOS, 1)}
        code, out = self.refresh()
        self.assertEqual(code, 0, out)
        for n, repo in enumerate(rr.REPOS, 1):
            self.assertIn(("DELETE", f"/repos/{repo}/git/refs/tags/{rr.TAG}"), self.gh.writes)
            self.assertIn(("DELETE", f"/repos/{repo}/releases/{n}"), self.gh.writes)
            [rel] = self.live(repo)
            self.assertNotEqual(rel["id"], n)
            self.assertEqual((rel["name"], rel["body"], rel["draft"], rel["prerelease"]),
                             (f"Release {n}", f"Notes {n}\r\nÜ line", False, True))
            [asset] = rel["assets"]
            self.assertEqual((asset["name"], asset["label"], asset["data"]),
                             ("app.zip", "Main app", f"binary-{n}".encode()))
            state = self.gh.repos[repo]
            self.assertEqual(other[repo], json.dumps(state["releases"][n + 50], default=str))
            self.assertEqual(state["refs"]["tags/OTHER"], ("commit", OLD[repo]))
            self.assertEqual(state["latest"], n + 50)

    def test_annotated_latest_release_without_assets(self):
        repo = self.gh.repos[MAIN]
        repo["notes"]["7" * 40] = {"message": "tag msg",
                                   "object": {"type": "commit", "sha": OLD[MAIN]}}
        repo["refs"][f"tags/{rr.TAG}"] = ("tag", "7" * 40)
        repo["releases"][1].update(assets=[], prerelease=False)
        repo["latest"] = 1
        code, out = self.refresh("--repo", MAIN)
        self.assertEqual(code, 0, out)
        kind, sha = repo["refs"][f"tags/{rr.TAG}"]
        self.assertEqual((kind, repo["notes"][sha]["message"], repo["notes"][sha]["object"]["sha"]),
                         ("tag", "tag msg", NEW[MAIN]))
        self.assertEqual(repo["latest"], self.live(MAIN)[0]["id"])


class E09_Skip(Case):
    def test_second_run_writes_nothing(self):
        self.assertEqual(self.refresh()[0], 0)
        code, out = self.refresh()
        self.assertEqual((code, self.gh.writes), (0, []))
        self.assertEqual(out.count(": SKIPPED"), 2)

    def test_only_outdated_repo_is_refreshed(self):
        self.gh.repos[MAIN]["refs"][f"tags/{rr.TAG}"] = ("commit", NEW[MAIN])
        self.assertEqual(self.refresh()[0], 0)
        self.assertTrue(self.gh.writes)
        self.assertTrue(all(CONFIG in path for _, path in self.gh.writes))


class E10_ReadBack(Case):
    def test_blank_url_after_publication_fails(self):
        view = self.gh.view

        def blank(repo, rel):
            result = view(repo, rel)
            if rel["id"] > 1000:
                result["html_url"] = "  "
            return result
        self.gh.view = blank
        code, out = self.refresh()
        self.assertEqual(code, 1, out)
        self.assertIn("release URL", out)
        self.assertIn(f"{MAIN}: FAILED", out)
        self.assertIn(f"{CONFIG}: NOT STARTED", out)
        self.assertNotIn(": REFRESHED", out)
        self.assertFalse([p for _, p in self.gh.writes if f"/{CONFIG}/" in p])

    def test_absent_url_after_publication_keeps_recovery_report(self):
        view = self.gh.view

        def without_url(repo, rel):
            result = view(repo, rel)
            if rel["id"] > 1000:
                del result["html_url"]
            return result
        self.gh.view = without_url
        code, out = self.refresh("--repo", MAIN)
        self.assertEqual(code, 1, out)
        self.assertIn("release URL", out)
        [path] = self.dir.glob("backups/*/report.json")
        result = json.loads(path.read_text(encoding="utf-8"))[MAIN]
        self.assertEqual(result["status"], "failed")
        self.assertTrue(result["recovery"])
        self.assertNotIn("verified on GitHub", result["completed"])

    def test_current_release_without_url_cannot_report_success(self):
        self.gh.repos[CONFIG]["refs"][f"tags/{rr.TAG}"] = ("commit", NEW[CONFIG])
        view = self.gh.view

        def missing(repo, rel):
            result = view(repo, rel)
            if repo == CONFIG:
                result["html_url"] = None
            return result
        self.gh.view = missing
        self.assert_blocked("release URL")

    def test_mixed_results_pair_each_sha_with_its_returned_url(self):
        self.gh.repos[CONFIG]["refs"][f"tags/{rr.TAG}"] = ("commit", NEW[CONFIG])
        view = self.gh.view

        def enterprise(repo, rel):
            result = view(repo, rel)
            result["html_url"] = f"https://git.example:8443/{repo}/releases/{rel['id']}"
            return result
        self.gh.view = enterprise
        code, out = self.refresh()
        self.assertEqual(code, 0, out)
        [path] = self.dir.glob("backups/*/report.json")
        report = json.loads(path.read_text(encoding="utf-8"))
        for repo, status in [(MAIN, "refreshed"), (CONFIG, "skipped")]:
            url = enterprise(repo, self.live(repo)[0])["html_url"]
            self.assertIn(f"{repo}: {status.upper()}\n  SHA: {NEW[repo]}\n  URL: {url}\n", out)
            self.assertEqual((report[repo]["status"], report[repo]["sha"], report[repo]["url"]),
                             (status, NEW[repo], url))
        self.assertFalse([p for _, p in self.gh.writes if f"/{CONFIG}/" in p])

    def test_reports_live_sha_and_url(self):
        _, out = self.refresh()
        for repo in rr.REPOS:
            self.assertIn(f"SHA: {NEW[repo]}", out)
            self.assertIn(f"URL: https://github.example/{repo}/releases/{self.live(repo)[0]['id']}",
                          out)

    def test_altered_asset_is_caught(self):
        def tamper(method, path):
            if method == "PATCH":
                asset = self.live(MAIN)[-1]["assets"][0]
                asset["digest"] = "sha256:" + "0" * 64
        self.gh.on_call = tamper
        code, out = self.refresh()
        self.assertEqual(code, 1)
        self.assertIn("read-back check failed", out)

    def test_wrong_result_is_caught(self):
        def tamper(method, path):
            if method == "PATCH":
                self.gh.repos[MAIN]["refs"][f"tags/{rr.TAG}"] = ("commit", DEFAULT_BRANCH_SHA)
        self.gh.on_call = tamper
        code, out = self.refresh()
        self.assertEqual(code, 1)
        self.assertIn("read-back check failed", out)


class E11_Failure(Case):
    def failed(self, method, pattern, status=500):
        self.gh.fail[(method, pattern)] = status
        code, out = self.refresh()
        self.assertEqual(code, 1, out)
        self.assertIn(f"{MAIN}: FAILED", out)
        self.assertIn(f"{CONFIG}: NOT STARTED", out)
        self.assertFalse([c for c in self.gh.writes if f"/{CONFIG}/" in c[1]])
        return out

    def test_tag_delete_refused_leaves_everything(self):
        out = self.failed("DELETE", "/git/refs/", 403)
        self.assertIn("completed: nothing", out)
        self.assertIn("still in place", out)

    def test_release_delete_fails(self):
        out = self.failed("DELETE", "/releases/")
        self.assertIn("completed: deleted tag\n", out)
        self.assertIn("Create the tag:", out)
        self.assertIn("survives as a draft", out)

    def test_upload_fails(self):
        out = self.failed("POST", "^/up/")
        self.assertIn("created draft release", out)
        self.assertIn("Remove the incomplete draft:", out)
        self.assertIn("gh release create", out)
        self.assertIn("app.zip", out)

    def test_ctrl_c_mid_run_still_reports(self):
        real = rr.GitHub.request

        def interrupted(gh, method, path, *args, **kwargs):
            if method == "POST" and path.endswith("/git/refs"):
                raise KeyboardInterrupt
            return real(gh, method, path, *args, **kwargs)
        self.assertEqual(self.run_cli()[0], 0)
        with mock.patch.object(rr.GitHub, "request", interrupted):
            code, out = self.run_cli("--apply")
        self.assertEqual(code, 1)
        self.assertIn("completed: deleted tag, deleted release\n", out)
        self.assertIn("Create the tag:", out)

    def test_ctrl_c_between_repos_reports_finished_one(self):
        real = rr.Harness.refresh

        def second_interrupted(harness, state):
            if state["repo"] == CONFIG:
                raise KeyboardInterrupt
            real(harness, state)
        self.assertEqual(self.run_cli()[0], 0)
        with mock.patch.object(rr.Harness, "refresh", second_interrupted):
            code, out = self.run_cli("--apply")
        self.assertEqual(code, 1)
        self.assertIn(f"{MAIN}: REFRESHED", out)
        self.assertNotIn("before any change", out)

    def test_dropped_connection_still_reports(self):
        def drop(method, path):
            if method == "POST" and path.endswith("/git/refs"):
                self.gh.truncate = "."
        self.gh.on_call = drop
        code, out = self.refresh()
        self.assertEqual(code, 1)
        self.assertIn("completed: deleted tag, deleted release\n", out)
        self.assertIn("could not be read", out)

    def test_recovery_ignores_someone_elses_draft(self):
        draft = self.gh.release(77, rr.TAG, "Teammate draft", "", False, [])
        draft["draft"] = True
        self.gh.repos[MAIN]["releases"][77] = draft
        out = self.failed("POST", "^/up/")
        self.assertIn("another draft", out)
        self.assertNotIn(f"DELETE repos/{MAIN}/releases/77", out)
        self.assertIn(77, self.gh.repos[MAIN]["releases"])

    def test_recovery_names_enterprise_host(self):
        self.assertIn("GH_HOST", self.failed("DELETE", "/releases/"))

    def test_second_repo_fails(self):
        self.gh.fail[("POST", f"/{CONFIG}/git/refs$")] = 500
        code, out = self.refresh()
        self.assertEqual(code, 1)
        self.assertIn(f"{MAIN}: REFRESHED", out)
        self.assertIn(f"{CONFIG}: FAILED", out)
        self.assertIn("completed: deleted tag, deleted release\n", out)


class E12_FullMode(Case):
    def report(self):
        [path] = self.dir.glob("backups/*/report.json")
        return json.loads(path.read_text())

    def test_explicit_full_uses_rest_only_and_publishes(self):
        self.live(CONFIG)[0]["assets"] = []
        with mock.patch.object(rr.subprocess, "run", side_effect=AssertionError("unexpected CLI")):
            code, out = self.run_cli("--full")
            self.assertEqual(code, 0, out)
            self.assertEqual(self.gh.publications, [])
            self.assertEqual(self.gh.writes, [])
            code, out = self.run_cli("--full", "--apply")
            self.assertEqual(code, 0, out)
            self.assertEqual(self.gh.publications, [(MAIN, rr.TAG), (CONFIG, rr.TAG)])

    def test_cross_mode_plan_stops_before_rest(self):
        (self.dir / "plan.json").write_text(json.dumps({"mode": "tags-only"}))
        code, out = self.run_cli("--full", "--apply")
        self.assertEqual((code, self.gh.calls), (1, []), out)

    def test_rollback_restores_both_original_objects_in_reverse_order(self):
        original = "7" * 40
        main = self.gh.repos[MAIN]
        main["refs"][f"tags/{rr.TAG}"] = ("tag", original)
        main["notes"][original] = {"message": "annotation",
                                   "object": {"type": "commit", "sha": OLD[MAIN]}}
        # Deleting the second tag succeeds and turns its release into a draft.
        self.gh.fail[("DELETE", "/releases/2$")] = 500
        code, out = self.refresh("--full", "--rollback-on-failure")
        self.assertEqual(code, 1, out)
        self.assertNotIn(TOKEN, out)
        self.assertIn(f"Rolling back {CONFIG}\nRolling back {MAIN}\n", out)
        self.assertEqual(main["refs"][f"tags/{rr.TAG}"], ("tag", original))
        self.assertEqual(self.gh.repos[CONFIG]["refs"][f"tags/{rr.TAG}"], ("commit", OLD[CONFIG]))
        self.assertEqual(self.live(CONFIG)[0]["id"], 2)
        for n, repo in enumerate(rr.REPOS, 1):
            [rel] = self.live(repo)
            self.assertFalse(rel["draft"])
            self.assertEqual(rel["assets"][0]["data"], f"binary-{n}".encode())
            result = self.report()[repo]
            self.assertEqual(result["status"], "rolled back", out)
            self.assertEqual(result["sha"], OLD[repo])
            self.assertEqual(result["url"], self.gh.view(repo, rel)["html_url"])
        self.assertIn("error", self.report()[CONFIG])

    def test_restore_after_release_and_tag_deletion(self):
        route = self.gh.route

        def fail_once(method, url, body, headers):
            if method == "POST" and url.path.endswith("/git/refs"):
                self.gh.route = route
                return 503, {"message": "ref creation failed"}, None
            return route(method, url, body, headers)

        self.gh.route = fail_once
        code, out = self.refresh("--rollback")
        self.assertEqual(code, 1, out)
        self.assertEqual(self.report()[MAIN]["status"], "rolled back", out)
        self.assertEqual(self.report()[CONFIG]["status"], "not started")
        self.assertEqual(self.gh.repos[MAIN]["refs"][f"tags/{rr.TAG}"], ("commit", OLD[MAIN]))
        [rel] = self.live(MAIN)
        self.assertEqual((rel["body"], rel["assets"][0]["data"]), ("Notes 1\r\nÜ line", b"binary-1"))
        self.assertFalse(rel["draft"])

    def test_rollback_resumes_own_partial_draft_leaves_other_drafts_alone(self):
        draft = self.gh.release(77, rr.TAG, "Someone else's draft", "", False, [])
        draft["draft"] = True
        self.gh.repos[MAIN]["releases"][77] = draft
        self.live(MAIN)[0]["assets"].append(self.gh.asset(11, "second.zip", b"second"))
        route = self.gh.route

        def fail_once(method, url, body, headers):
            if method == "POST" and "name=second.zip" in url.query:
                self.gh.route = route
                return 500, {"message": "upload failed"}, None
            return route(method, url, body, headers)

        self.gh.route = fail_once
        code, out = self.refresh("--rollback")
        self.assertEqual(code, 1, out)
        self.assertEqual(self.report()[MAIN]["status"], "rolled back", out)
        [published] = [r for r in self.live(MAIN) if not r["draft"]]
        self.assertEqual([a["data"] for a in published["assets"]], [b"binary-1", b"second"])
        self.assertTrue(self.gh.repos[MAIN]["releases"][77]["draft"])
        self.assertFalse(any("/releases/77" in path for _, path in self.gh.writes))

    def test_rollback_failure_does_not_prevent_restoring_earlier_repository(self):
        self.gh.fail[("POST", f"/{CONFIG}/git/refs$")] = 500
        code, out = self.refresh("--rollback")
        self.assertEqual(code, 1, out)
        self.assertNotIn(TOKEN, out)
        report = self.report()
        self.assertEqual(report[MAIN]["status"], "rolled back", out)
        self.assertEqual(report[CONFIG]["status"], "rollback failed")
        self.assertIn("500", report[CONFIG]["rollback_error"])
        self.assertTrue(report[CONFIG]["recovery"])
        self.assertNotIn(TOKEN, json.dumps(report))

    def test_rollback_refuses_concurrent_tag_change(self):
        self.gh.fail[("DELETE", f"/{CONFIG}/git/refs/")] = 403

        def race(method, path):
            if method == "DELETE" and CONFIG in path:
                self.gh.repos[MAIN]["refs"][f"tags/{rr.TAG}"] = ("commit", DEFAULT_BRANCH_SHA)
        self.gh.on_call = race
        code, out = self.refresh("--rollback")
        self.assertEqual(code, 1, out)
        self.assertEqual(self.report()[MAIN]["status"], "rollback failed", out)
        self.assertIn("unexpected tag", out)
        self.assertEqual(self.gh.repos[MAIN]["refs"][f"tags/{rr.TAG}"],
                         ("commit", DEFAULT_BRANCH_SHA))
        self.assertFalse(any(method == "PATCH" and "/git/refs/" in path
                             for method, path in self.gh.writes))

    def test_rollback_does_not_republish_a_concurrently_unpublished_release(self):
        def unpublish(method, path):
            if method == "DELETE" and CONFIG in path:
                self.live(MAIN)[0]["draft"] = True
        self.gh.on_call = unpublish
        self.gh.fail[("DELETE", f"/{CONFIG}/git/refs/")] = 403
        code, out = self.refresh("--rollback")
        self.assertEqual(code, 1, out)
        self.assertIn("publication state changed", out)
        self.assertTrue(self.live(MAIN)[0]["draft"])
        self.assertEqual(self.gh.publications, [(MAIN, rr.TAG)])
        self.assertEqual(self.report()[MAIN]["status"], "rollback failed")

    def test_unknown_draft_blocks_rollback(self):
        def race(method, path):
            if method == "DELETE" and CONFIG in path:
                draft = self.gh.release(77, rr.TAG, "New draft", "", False, [])
                draft["draft"] = True
                self.gh.repos[MAIN]["releases"][77] = draft
        self.gh.on_call = race
        self.gh.fail[("DELETE", f"/{CONFIG}/git/refs/")] = 403
        code, out = self.refresh("--rollback")
        self.assertEqual(code, 1, out)
        self.assertIn("unexpected release or draft", out)
        self.assertEqual(self.report()[MAIN]["status"], "rollback failed")
        self.assertEqual(self.gh.repos[MAIN]["refs"][f"tags/{rr.TAG}"], ("commit", NEW[MAIN]))
        self.assertTrue(self.gh.repos[MAIN]["releases"][77]["draft"])


if __name__ == "__main__":
    unittest.main()
