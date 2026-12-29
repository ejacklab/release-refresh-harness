#!/usr/bin/env python3
"""Preview or refresh configured tags, with or without GitHub releases.

    python release_refresh.py                 # read-only preview, saves a plan file
    python release_refresh.py --apply         # refresh exactly what was previewed
    python release_refresh.py --tags-only     # preview Git tag updates only

Repositories, branch and tag come from release-refresh.json (see the example file).
Only full mode needs GH_TOKEN or GITHUB_TOKEN. Tags-only uses Git authentication.
Python 3.9+, standard library only. Exit codes: 0 ok, 1 stopped/failed, 2 usage.
"""
import argparse
import datetime
import fnmatch
import hashlib
import http.client
import json
import os
import pathlib
import re
import shlex
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

# Set from the config file by load_config(); nothing outside it can be touched.
REPOS = ()
BRANCH = ""
TAG = ""
SHA_RE = re.compile(r"[0-9a-f]{40}")
READBACK_TRIES = 5
READBACK_WAIT = 1.0


class Stop(Exception):
    """A condition that must end the run."""


class ApiError(Stop):
    def __init__(self, method, path, status, detail):
        self.status = status
        super().__init__(f"{method} {path} failed ({status or 'no response'}): {detail}")


# ---------------------------------------------------------------- GitHub API

class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    """Never redirect a write, and never forward the token to another host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if req.get_method() != "GET":
            return None  # surfaces as an HTTP error
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        old_url, new_url = urllib.parse.urlsplit(req.full_url), urllib.parse.urlsplit(newurl)
        if new and (old_url.scheme, old_url.netloc) != (new_url.scheme, new_url.netloc):
            new.remove_header("Authorization")
        return new


class GitHub:
    def __init__(self, api_url, token):
        parts = urllib.parse.urlsplit(api_url)
        if parts.scheme != "https" and parts.hostname not in ("127.0.0.1", "localhost"):
            raise Stop("The API URL must use https.")
        self.api_url = api_url.rstrip("/")
        self._token = token
        self._opener = urllib.request.build_opener(_SafeRedirect)

    def request(self, method, path, data=None, *, raw=None, content_type=None,
                accept="application/vnd.github+json"):
        url = path if path.startswith("http") else self.api_url + path
        headers = {
            "Accept": accept,
            "Authorization": f"Bearer {self._token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "release-refresh-refresh",
        }
        body = raw
        if data is not None:
            body = json.dumps(data).encode()
            content_type = "application/json"
        if content_type:
            headers["Content-Type"] = content_type
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with self._opener.open(req, timeout=120) as resp:
                return resp.read(), resp.headers
        except urllib.error.HTTPError as exc:
            try:
                detail = json.loads(exc.read()).get("message", exc.reason)
            except Exception:
                detail = exc.reason
            raise ApiError(method, path, exc.code, detail) from None
        except (OSError, http.client.HTTPException) as exc:  # network trouble
            raise ApiError(method, path, None, exc) from None

    def json(self, method, path, data=None):
        body, _ = self.request(method, path, data)
        return json.loads(body) if body else None

    def get_or_none(self, path):
        try:
            return self.json("GET", path)
        except ApiError as exc:
            if exc.status == 404:
                return None
            raise

    def pages(self, path):
        items, page = [], 1
        while True:
            sep = "&" if "?" in path else "?"
            batch = self.json("GET", f"{path}{sep}per_page=100&page={page}")
            items += batch
            if len(batch) < 100:
                return items
            page += 1


# ------------------------------------------------------------- Read-only part

def read_tag(gh, repo):
    ref = gh.get_or_none(f"/repos/{repo}/git/ref/tags/{TAG}")
    if ref is None:
        return None
    obj = ref["object"]
    tag = {"ref_sha": obj["sha"], "commit": obj["sha"], "message": None, "signed": False}
    if obj["type"] == "tag":  # annotated tag
        note = gh.json("GET", f"/repos/{repo}/git/tags/{obj['sha']}")
        if note["object"]["type"] != "commit":
            raise Stop(f"{repo}: tag {TAG} does not point to a commit.")
        tag.update(commit=note["object"]["sha"], message=note["message"],
                   signed=bool((note.get("verification") or {}).get("signature")))
    elif obj["type"] != "commit":
        raise Stop(f"{repo}: tag {TAG} does not point to a commit.")
    return tag


def release_url(rel):
    url = rel.get("html_url")
    return url if isinstance(url, str) and url.strip() else None


def read_release(gh, repo):
    rel = gh.get_or_none(f"/repos/{repo}/releases/tags/{TAG}")
    if rel is None:
        return None
    return release_details(gh, repo, rel)


def release_details(gh, repo, rel):
    latest = gh.get_or_none(f"/repos/{repo}/releases/latest")
    assets = gh.pages(f"/repos/{repo}/releases/{rel['id']}/assets")
    return {
        "id": rel["id"],
        "url": release_url(rel),
        "title": rel.get("name") or "",
        "notes": rel.get("body") or "",
        "draft": bool(rel.get("draft")),
        "prerelease": bool(rel.get("prerelease")),
        "latest": bool(latest and latest["id"] == rel["id"]),
        "immutable": bool(rel.get("immutable")),
        "discussion": rel.get("discussion_url"),
        "assets": sorted(({
            "id": a["id"], "name": a["name"], "label": a.get("label") or "",
            "content_type": a.get("content_type") or "application/octet-stream",
            "size": a["size"], "digest": a.get("digest"), "state": a.get("state"),
            "updated_at": a.get("updated_at"),
        } for a in assets), key=lambda a: a["name"]),
    }


def _rule_applies(ruleset):
    """Does the ruleset cover our tag? When a pattern is unclear, assume yes."""
    ref = f"refs/tags/{TAG}"
    cond = (ruleset.get("conditions") or {}).get("ref_name") or {}
    for pattern in cond.get("exclude") or []:
        if pattern == ref or (pattern.startswith("refs/tags/") and pattern.count("/") == 2
                              and not re.search(r"[\[\]{}\\]", pattern)
                              and fnmatch.fnmatchcase(ref, pattern)):
            return False
    include = cond.get("include")
    if not include:
        return True
    return any(p == "~ALL" or re.search(r"[\[\]{}\\]", p) or fnmatch.fnmatchcase(ref, p)
               or fnmatch.fnmatchcase(ref, p.replace("**/", "")) for p in include)


def tag_rule_blockers(gh, repo):
    try:
        found = gh.pages(f"/repos/{repo}/rulesets?includes_parents=true&targets=tag")
        blockers = []
        for item in found:
            if item.get("target", "tag") != "tag" or item.get("enforcement") != "active":
                continue
            full = gh.json("GET", f"/repos/{repo}/rulesets/{item['id']}?includes_parents=true")
            if not _rule_applies(full) or full.get("current_user_can_bypass") == "always":
                continue
            rules = sorted({r["type"] for r in full.get("rules") or []} - {"non_fast_forward"})
            if rules:
                blockers.append(f"tag ruleset '{full.get('name')}' applies: {', '.join(rules)}")
        return blockers
    except ApiError as exc:
        return [f"tag rules could not be checked: {exc}"]


def permission_result(info, scopes_header):
    """The repo's 'permissions' describe the user; only scopes describe the token."""
    if info.get("archived"):
        return ["repository is archived"], []
    if not (info.get("permissions") or {}).get("push"):
        return ["you do not have write permission"], []
    if scopes_header is None:
        return ["write permission is uncertain: GitHub does not report scopes for this token "
                "type. Use a classic token with the 'repo' scope"], []
    scopes = {s.strip() for s in scopes_header.split(",")}
    if "repo" not in scopes and not ("public_repo" in scopes and info.get("private") is False):
        return ["token lacks the 'repo' scope"], []
    if "workflow" not in scopes:
        return [], ["token lacks the 'workflow' scope, which GitHub may require if the "
                    "commit changes workflow files"]
    return [], []


def inspect(gh, repo):
    """Read everything needed to decide what to do. Never writes."""
    body, headers = gh.request("GET", f"/repos/{repo}")
    info = json.loads(body)
    if not isinstance(info, dict):
        raise Stop(f"Invalid repository response from /repos/{repo}")
    blockers, warnings = permission_result(info, headers.get("X-OAuth-Scopes"))
    if info["full_name"].lower() != repo.lower():
        blockers.append(f"repository now resolves to {info['full_name']}, which is out of scope")
    state = {"repo": repo, "target": None, "tag": None, "release": None, "other_drafts": [],
             "blockers": blockers, "warnings": warnings, "action": "blocked"}

    branch = gh.get_or_none(f"/repos/{repo}/git/ref/heads/{BRANCH}")
    if branch is None:
        blockers.append(f"MISSING: branch {BRANCH} does not exist")
    elif not SHA_RE.fullmatch(branch["object"]["sha"]):
        blockers.append("branch did not resolve to a full commit SHA")
    else:
        state["target"] = branch["object"]["sha"]

    tag = state["tag"] = read_tag(gh, repo)
    rel = state["release"] = read_release(gh, repo)
    if tag is None:
        blockers.append(f"MISSING: tag {TAG} does not exist")
    if rel is None:
        blockers.append(f"MISSING: published release {TAG} does not exist")
    if tag and rel and state["target"] == tag["commit"] and not blockers:
        if not rel["url"]:
            blockers.append("GitHub returned no release URL for the current tag")
        else:
            state["action"] = "skip"
        return state

    if rel:
        if rel["immutable"]:
            blockers.append("release is immutable")
        for asset in rel["assets"]:
            if asset["state"] != "uploaded":
                blockers.append(f"asset '{asset['name']}' cannot be preserved "
                                f"(state: {asset['state']})")
        if rel["discussion"]:
            warnings.append("the linked discussion will not be attached to the new release")
    if not blockers:  # listing drafts needs write permission
        state["other_drafts"] = [x["id"] for x in gh.pages(f"/repos/{repo}/releases")
                                 if x["draft"] and x["tag_name"] == TAG]
        if state["other_drafts"]:
            warnings.append(f"another draft uses tag {TAG}; it will be left alone")
    if tag and tag["signed"]:
        warnings.append("the tag signature cannot be carried over to a new commit")
    blockers += tag_rule_blockers(gh, repo)
    if not blockers:
        state["action"] = "refresh"
    return state


# ------------------------------------------------------------------ Harness

class RefreshRun:
    def __init__(self, repos, plan_path, backup_root, token=None, out=None):
        self.repos = repos
        self.plan_path, self.backup_root = pathlib.Path(plan_path), pathlib.Path(backup_root)
        self._token, self._out = token, out
        self.run_dir = None
        self.results = {}
        # Only confirmed writes are eligible for automatic rollback.
        self.changes = {}

    def clean(self, text):
        return str(text).replace(self._token, "***") if self._token else str(text)

    def say(self, text=""):
        print(self.clean(text), file=self._out or sys.stdout)

    def save(self, path, data):
        path.write_text(self.clean(json.dumps(data, indent=2)), encoding="utf-8")

    def show(self, state):
        tag, rel = state["tag"], state["release"]
        self.say(f"\n{state['repo']}")
        if "remote" in state:
            self.say(f"  Git remote         : {state['remote']}")
        self.say(f"  current tag target : {tag['commit'] if tag else 'MISSING'}")
        self.say(f"  proposed SHA       : {state['target'] or 'UNRESOLVED'}")
        if state["action"] == "refresh" and rel is None:
            self.say(f"  planned actions    : back up and move tag {TAG} with a Git lease. "
                     "No release will be published.")
        elif state["action"] == "refresh":
            self.say(f"  planned actions    : back up; delete tag and release {TAG}; recreate "
                     f"both at the proposed SHA; restore {len(rel['assets'])} asset(s)")
        elif state["action"] == "skip":
            self.say("  planned actions    : none, already in the requested state")
        else:
            self.say("  planned actions    : none, BLOCKED")
        for text in state["blockers"]:
            self.say(f"  STOP: {text}")
        for text in state["warnings"]:
            self.say(f"  warning: {text}")

    def check_all(self):
        states = [self.inspect(repo) for repo in self.repos]
        for state in states:
            if self._token and self._token in json.dumps(state):  # a backup would store the credential
                state["blockers"].append("the release or tag text contains your token; "
                                         "remove it and revoke the token")
                state["action"] = "blocked"
        for state in states:
            self.show(state)
        if any(s["blockers"] for s in states):
            raise Stop("Stopped before any change. Fix the STOP items above and preview again.")
        return states

    def plan_data(self, states):
        return {"mode": self.mode, "tag": TAG, "branch": BRANCH, "states": states}

    def preview(self, rollback=False):
        self.plan_path.unlink(missing_ok=True)  # a stale plan must not be applied
        self.say(f"PREVIEW (read-only) --{self.mode}  branch={BRANCH} tag={TAG}")
        states = self.check_all()
        self.save(self.plan_path, self.plan_data(states))
        flags = "--apply --rollback-on-failure" if rollback else "--apply"
        self.say(f"\nPlan saved to {self.plan_path}. Nothing changed remotely. "
                 f"Repeat the same selection with --{self.mode} {flags} to refresh.")

    def apply(self, rollback=False):
        if not self.plan_path.is_file():
            raise Stop(f"No plan at {self.plan_path}. Run a preview first.")
        try:
            plan = json.loads(self.plan_path.read_text(encoding="utf-8"))
        except ValueError:
            raise Stop(f"{self.plan_path} is not a valid plan. Run the preview again.") from None
        if not isinstance(plan, dict) or plan.get("mode") != self.mode:
            raise Stop(f"Expected a --{self.mode} plan. Run the preview again.")
        self.say(f"APPLY --{self.mode}  branch={BRANCH} tag={TAG}")
        if rollback:
            self.say("Rollback enabled. Restoring a tag or release can trigger another deployment.")
        states = self.check_all()
        # Compare in the same redacted form in which the plan was saved.
        if plan != json.loads(self.clean(json.dumps(self.plan_data(states)))):
            raise Stop("The remote state or the repository selection changed since the preview. "
                       "Nothing was changed. Run the preview again.")

        todo = [s for s in states if s["action"] == "refresh"]
        for s in states:
            self.results[s["repo"]] = {
                "status": "pending" if s in todo else "skipped", "completed": [],
                "mode": self.mode, "original_ref_sha": s["tag"]["ref_sha"],
                "sha": s["target"], "url": (s["release"] or {}).get("url"), "recovery": []}
        if todo:
            stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
            self.run_dir = self.backup_root / stamp
            try:
                for s in todo:
                    self.backup(s)
            except (Stop, OSError) as exc:
                raise Stop(f"Backup failed: {exc} Nothing was changed.") from None
            self.say(f"\nBackups saved to {self.run_dir}")
            self.recheck_before_writes(states)
        for s in todo:
            repo = s["repo"]
            try:
                self.say(f"\nRefreshing {repo}")
                if self.inspect(repo) != s:
                    raise Stop("remote state changed just before refresh")
                self.refresh(s)
                self.results[repo]["status"] = "refreshed"
            except (Exception, KeyboardInterrupt) as exc:
                self.failed(s, exc, todo, rollback)
                raise Stop(f"{repo}: {self.results[repo]['error']}") from None
        self.report()

    def failed(self, state, exc, todo, rollback):
        repo = state["repo"]
        result = self.results[repo]
        result.update(status="failed", error=self.clean(f"{type(exc).__name__}: {exc}"))
        for res in self.results.values():
            if res["status"] == "pending":
                res["status"] = "not started"
                res["recovery"] = [f"Nothing changed here. Preview again once {repo} is fixed."]
        if rollback:
            for item in reversed(todo):
                name = item["repo"]
                if name not in self.changes:
                    continue
                res = self.results[name]
                self.say(f"Rolling back {name}")
                try:
                    url = self.restore(item)
                    res.update(status="rolled back", sha=item["tag"]["commit"], url=url)
                except (Exception, KeyboardInterrupt) as failure:
                    res.update(status="rollback failed", rollback_error=self.clean(failure))
                    res["recovery"] = [
                        f"Check {TAG} in {name} against {self.folder(item)} before retrying. "
                        f"Original tag object: {item['tag']['ref_sha']}."]
        if result["status"] == "failed":
            result["recovery"] = self.recovery(state)
        self.report()

    def recheck_before_writes(self, states):
        """Recheck the whole selection, including skips, after the last backup."""
        for state in states:
            repo = state["repo"]
            try:
                if self.inspect(repo) != state:
                    raise Stop("remote state changed during backup")
            except (Stop, AttributeError, KeyError, TypeError, ValueError) as exc:
                message = f"{repo}: {exc}. No writes made. Run the preview again."
                for result in self.results.values():
                    result["status"] = "not started"
                    result["recovery"] = [self.clean(message)]
                self.report()
                raise Stop(message) from None

    def folder(self, state):
        return self.run_dir / state["repo"].split("/")[1]

    def report(self):
        self.say("\nREPORT")
        for repo, res in self.results.items():
            self.say(f"\n{repo}: {res['status'].upper()}")
            if res["status"] in ("refreshed", "skipped", "rolled back"):
                self.say(f"  SHA: {res['sha']}")
                if res["url"]:
                    self.say(f"  URL: {res['url']}")
            if res.get("error"):
                self.say(f"  error: {res['error']} (the failed step may still have taken effect)")
            if "rollback_error" in res:
                self.say(f"  rollback error: {res['rollback_error']}")
            if res["status"] in ("failed", "rollback failed", "rolled back"):
                self.say(f"  completed: {', '.join(res['completed']) or 'nothing'}")
            for number, step in enumerate(res["recovery"], 1):
                self.say(f"  recovery {number}: {step}")
        if self.run_dir:
            self.save(self.run_dir / "report.json", self.results)


class Harness(RefreshRun):
    mode = "full"

    def __init__(self, gh, repos, plan_path, backup_root, token, out=None):
        super().__init__(repos, plan_path, backup_root, token, out)
        self.gh = gh
        self.backup_digests = {}

    def inspect(self, repo):
        return inspect(self.gh, repo)

    def plan_data(self, states):
        return {**super().plan_data(states), "api_url": self.gh.api_url}

    def download_asset(self, repo, asset):
        data, _ = self.gh.request("GET", f"/repos/{repo}/releases/assets/{asset['id']}",
                                  accept="application/octet-stream")
        return data, "sha256:" + hashlib.sha256(data).hexdigest()

    def backup(self, state):
        """Save metadata and verified asset bytes. Runs for every repo before any delete."""
        folder = self.folder(state)
        (folder / "assets").mkdir(parents=True)
        self.save(folder / "state.json", state)
        with open(folder / "notes.md", "w", encoding="utf-8", newline="") as handle:
            handle.write(state["release"]["notes"])
        for index, asset in enumerate(state["release"]["assets"]):
            data, digest = self.download_asset(state["repo"], asset)
            if self._token.encode() in data:
                raise Stop(f"{state['repo']}: asset '{asset['name']}' contains your token. "
                           "Remove it and revoke the token.")
            if len(data) != asset["size"] or (asset["digest"] and digest != asset["digest"]):
                raise Stop(f"{state['repo']}: backup of asset '{asset['name']}' does not match "
                           "GitHub.")
            self.asset_path(state, index).write_bytes(data)
            # Keep the preview state unchanged even when GitHub omitted the digest.
            self.backup_digests[state["repo"], asset["name"]] = digest

    def asset_path(self, state, index):
        # GitHub names are single path components; basename keeps that true locally.
        name = re.split(r"[\\/]", state["release"]["assets"][index]["name"])[-1]
        if name in ("", ".", ".."):
            raise Stop(f"{state['repo']}: unsafe asset name.")
        return self.folder(state) / "assets" / name

    def refresh(self, state):
        repo, sha, old = state["repo"], state["target"], state["release"]
        result = self.results[repo]
        done = result["completed"].append
        base = f"/repos/{repo}"
        # Tag first: if GitHub refuses, the release is still untouched.
        self.gh.json("DELETE", f"{base}/git/refs/tags/{TAG}")
        change = self.changes[repo] = {
            "ref_sha": None, "release_id": old["id"],
            "asset_ids": {a["id"] for a in old["assets"]}}
        done("deleted tag")
        self.gh.json("DELETE", f"{base}/releases/{old['id']}")
        change["release_id"] = None
        change["asset_ids"].clear()
        done("deleted release")

        ref_sha = sha
        if state["tag"]["message"] is not None:
            ref_sha = self.gh.json("POST", f"{base}/git/tags", {
                "tag": TAG, "message": state["tag"]["message"],
                "object": sha, "type": "commit"})["sha"]
        self.gh.json("POST", f"{base}/git/refs", {"ref": f"refs/tags/{TAG}", "sha": ref_sha})
        change["ref_sha"] = ref_sha
        done(f"created tag at {sha}")
        self.publish(state)
        result["url"] = self.read_back(state)
        done("verified on GitHub")

    def publish(self, state, draft=None, uploaded=()):
        """Publish from backup, or finish a known draft during rollback."""
        repo, sha, old = state["repo"], state["target"], state["release"]
        done = self.results[repo]["completed"].append
        change = self.changes[repo]
        path = f"/repos/{repo}/releases"
        publish = {"prerelease": old["prerelease"], "draft": False,
                   "make_latest": "true" if old["latest"] else "false"}
        if draft is None:
            fields = {"tag_name": TAG, "target_commitish": sha,
                      "name": old["title"], "body": old["notes"]}
            # With assets, publish last so nobody sees a release with files missing.
            flags = {"prerelease": old["prerelease"], "draft": True} if old["assets"] else publish
            new = self.gh.json("POST", path, {**fields, **flags})
            change.update(release_id=new["id"], draft=flags["draft"])
            if old["assets"]:
                draft = new
                done("created draft release")
        if draft is not None:
            for index, asset in enumerate(old["assets"]):
                if asset["name"] in uploaded:
                    continue
                upload = draft["upload_url"].split("{")[0]
                query = {"name": asset["name"]}
                if asset["label"]:
                    query["label"] = asset["label"]
                data = self.asset_path(state, index).read_bytes()
                digest = "sha256:" + hashlib.sha256(data).hexdigest()
                if digest != self.backup_digests[repo, asset["name"]]:
                    raise Stop(f"local backup of {asset['name']} has changed")
                response, _ = self.gh.request("POST", f"{upload}?{urllib.parse.urlencode(query)}",
                                              raw=data, content_type=asset["content_type"])
                change["asset_ids"].add(json.loads(response)["id"])
                done(f"uploaded asset {asset['name']}")
            self.gh.json("PATCH", f"{path}/{draft['id']}", {**publish, "target_commitish": sha})
            change["draft"] = False
        done("published release")

    def release_problem(self, state, rel, partial=False):
        """A draft being recovered may be missing some of the original assets."""
        repo, old = state["repo"], state["release"]
        fields = ("title", "notes", "prerelease") if partial else (
            "title", "notes", "prerelease", "draft", "latest")
        expected = {a["name"]: a for a in old["assets"]}
        mismatch = "release metadata or assets differ from the original"
        if any(rel[key] != old[key] for key in fields):
            return mismatch
        for asset in rel["assets"]:
            name = asset["name"]
            original = expected.pop(name, None)
            if not original or any(asset[k] != original[k]
                                   for k in ("label", "content_type", "size", "state")):
                return mismatch
            digest = asset["digest"]
            if not digest:
                _, digest = self.download_asset(repo, asset)
            if digest != self.backup_digests[repo, name]:
                return f"asset '{name}' differs from the backup"
        return mismatch if expected and not partial else ""

    def read_back(self, state):
        repo = state["repo"]
        change = self.changes[repo]
        problem = ""
        for attempt in range(READBACK_TRIES):
            if attempt:
                time.sleep(READBACK_WAIT)
            tag = read_tag(self.gh, repo)
            rel = read_release(self.gh, repo)
            if not tag or not rel:
                problem = "tag or release not visible"
            elif (tag["ref_sha"] != change["ref_sha"] or tag["commit"] != state["target"]
                  or tag["message"] != state["tag"]["message"]):
                problem = f"tag is wrong (points to {tag['commit']})"
            elif rel["id"] != change["release_id"]:
                problem = "unexpected release ID"
            elif not rel["url"]:
                problem = "GitHub returned no release URL"
            else:
                problem = self.release_problem(state, rel)
                if not problem:
                    return rel["url"]
        raise Stop(f"read-back check failed: {problem}")

    def restore(self, state):
        """Reuse an intact release or draft. Never delete releases during rollback."""
        repo = state["repo"]
        base = f"/repos/{repo}"
        change = self.changes[repo]
        releases = [r for r in self.gh.pages(f"{base}/releases")
                    if r["tag_name"] == TAG and not (r["draft"] and r["id"] in state["other_drafts"])]
        expected = [] if change["release_id"] is None else [change["release_id"]]
        if [r["id"] for r in releases] != expected:
            raise Stop("unexpected release or draft, refusing rollback")
        draft, uploaded = None, []
        if releases:
            current = release_details(self.gh, repo, releases[0])
            if current["immutable"]:
                raise Stop("release is immutable")
            # The original release can become a draft as a side effect of tag deletion.
            # For replacements, only accept the publication state we acknowledged.
            if "draft" in change and change["draft"] != current["draft"]:
                raise Stop("publication state changed, refusing rollback")
            if {a["id"] for a in current["assets"]} != change["asset_ids"]:
                raise Stop("release assets changed, refusing rollback")
            problem = self.release_problem(state, current, partial=current["draft"])
            if problem:
                raise Stop(problem)
            if current["draft"]:
                draft = releases[0]
                uploaded = [a["name"] for a in current["assets"]]

        # REST has no force-with-lease. Check the exact ref just before writing.
        tag = read_tag(self.gh, repo)
        if (tag and tag["ref_sha"]) != change["ref_sha"]:
            raise Stop("unexpected tag, refusing rollback")
        original = state["tag"]["ref_sha"]
        if tag:
            self.gh.json("PATCH", f"{base}/git/refs/tags/{TAG}", {"sha": original, "force": True})
        else:
            self.gh.json("POST", f"{base}/git/refs", {"ref": f"refs/tags/{TAG}", "sha": original})
        change["ref_sha"] = original
        self.results[repo]["completed"].append(f"restored tag object {original}")
        restored = {**state, "target": state["tag"]["commit"]}
        if not releases or draft:
            self.publish(restored, draft, uploaded)
        return self.read_back(restored)

    def recovery(self, state):
        """Look at what is really on GitHub now, then say how to finish."""
        repo, old = state["repo"], state["release"]
        q = shlex.quote
        folder = self.folder(state)
        steps = [f"Original details and assets are in {folder}. Use GitHub or the REST API "
                 "to recover. Any gh commands below are optional examples."]
        try:
            tag = read_tag(self.gh, repo)
            rels = [r for r in self.gh.pages(f"/repos/{repo}/releases") if r["tag_name"] == TAG
                    and r["id"] not in state["other_drafts"]]
        except (Stop, KeyError, TypeError, ValueError):
            return steps + [f"GitHub could not be read. Check tag and release {TAG} in {repo} "
                            "by hand before doing anything else."]
        live = [r for r in rels if not r["draft"]]
        original = next((r for r in rels if r["id"] == old["id"]), None)
        if tag and original and not original["draft"]:
            return steps + ["The original tag and release are still in place. Fix the error and "
                            "preview again."]
        if self.gh.api_url != "https://api.github.com":
            steps.append("Point gh at your server first: set the environment variable GH_HOST="
                         f"{urllib.parse.urlsplit(self.gh.api_url).netloc}")
        if tag is None:
            steps.append(f"Create the tag: gh api repos/{repo}/git/refs "
                         f"-f ref=refs/tags/{TAG} -f sha={state['target']}")
            if state["tag"]["message"] is not None:
                steps.append("The original tag was annotated; its message is in state.json.")
        if original:
            steps.append("The original release survives as a draft with its notes and assets. "
                         f"Publish it: gh api -X PATCH repos/{repo}/releases/{old['id']} "
                         "-F draft=false")
        elif live:
            location = release_url(live[0]) or f"tag {TAG} in {repo}"
            steps.append(f"A published release exists: {location}. Compare it with the backup.")
        else:
            for draft in rels:
                steps.append("Remove the incomplete draft: "
                             f"gh api -X DELETE repos/{repo}/releases/{draft['id']}")
            files = "".join(
                " " + q(str(self.asset_path(state, i)) + (f"#{a['label']}" if a["label"] else ""))
                for i, a in enumerate(old["assets"]))
            steps.append(
                f"Create the release: gh release create {TAG} --repo {repo} --verify-tag "
                f"--title {q(old['title'])} --notes-file {q(str(folder / 'notes.md'))} "
                f"--latest={'true' if old['latest'] else 'false'}"
                f"{' --prerelease' if old['prerelease'] else ''}{files}")
        steps.append("Then preview again; finished repositories will be skipped.")
        return steps


# ---------------------------------------------------------------- Git only

def git(repo, *args, cwd=None, data=None):
    """Use Git's authentication. Never copy credential-bearing diagnostics to a report."""
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR",
                "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES"):
        env.pop(key, None)
    try:
        proc = subprocess.run(["git", "-c", "http.followRedirects=false", *args],
                              env=env, cwd=cwd, input=data or b"", capture_output=True,
                              timeout=120)
    except FileNotFoundError:
        raise Stop("Git is required for --tags-only.") from None
    except subprocess.TimeoutExpired:
        raise Stop(f"{repo}: git {args[0]} timed out") from None
    if proc.returncode:
        hint = {"ls-remote": "check the URL and Git read access",
                "fetch": "check Git read access and remote refs",
                "tag": "check Git tagger name and email",
                "push": "check Git write access, tag protection and the expected ref"}
        raise Stop(f"{repo}: git {args[0]} failed ({proc.returncode}); "
                   f"{hint.get(args[0], 'check the local backup and Git configuration')}")
    return proc.stdout


class TagsOnly(RefreshRun):
    mode = "tags-only"

    def __init__(self, base, repos, plan_path, backup_root):
        super().__init__(repos, plan_path, backup_root)
        # Keep credentials and arbitrary Git remote helpers out of plans and argv.
        if not isinstance(base, str) or re.search(r"[\x00-\x20\x7f?#\\]", base):
            raise Stop("Invalid git_base_url.")
        try:
            url = urllib.parse.urlsplit(base)
            valid = ((url.scheme in ("https", "ssh") and url.hostname and
                      (url.username is None or (url.scheme == "ssh" and url.username == "git"))
                      and url.password is None) or
                     (url.scheme == "file" and not url.netloc and url.path.startswith("/")))
        except ValueError:
            valid = False
        if not valid:
            raise Stop("Use an https://, ssh://git@ or file:/// git_base_url without secrets.")
        self.base = base.rstrip("/") if url.scheme != "file" else "file://" + url.path.rstrip("/")
        self.branch_ref, self.tag_ref = f"refs/heads/{BRANCH}", f"refs/tags/{TAG}"
        self.prepared = {}

    def inspect(self, repo):
        remote = f"{self.base}/{repo}.git"
        peeled = self.tag_ref + "^{}"
        lines = git(repo, "ls-remote", remote, self.branch_ref, self.tag_ref, peeled)
        refs = {}
        for line in lines.decode("ascii", errors="replace").splitlines():
            sha, _, ref = line.partition("\t")
            if (ref not in (self.branch_ref, self.tag_ref, peeled) or ref in refs
                    or not SHA_RE.fullmatch(sha)):
                raise Stop(f"{repo}: unexpected git ls-remote response")
            refs[ref] = sha
        target, current = refs.get(self.branch_ref), refs.get(self.tag_ref)
        tag = {"ref_sha": current, "commit": refs.get(peeled, current)} if current else None
        blockers, warnings = [], []
        if not target:
            blockers.append(f"MISSING: branch {BRANCH} does not exist")
        if not tag:
            blockers.append(f"MISSING: tag {TAG} does not exist")
        action = "blocked"
        if not blockers:
            action = "skip" if tag["commit"] == target else "refresh"
        if action == "refresh" and peeled in refs:
            warnings.append("annotated tag: will reuse its message with your Git identity; "
                            "signed and nested tags are refused during backup")
        return {"repo": repo, "remote": remote, "target": target, "tag": tag,
                "release": None, "blockers": blockers, "warnings": warnings, "action": action}

    def backup(self, state):
        repo, tag, target = state["repo"], state["tag"], state["target"]
        folder = self.folder(state)
        folder.mkdir(parents=True)
        self.save(folder / "state.json", state)
        # Isolate the objects and refs from the caller's checkout. Retain both tips
        # for manual recovery even when the old commit has no other remote ref.
        bare = folder / "backup.git"
        git(repo, "init", "--bare", "--quiet", str(bare.resolve()))
        git(repo, "remote", "add", "origin", state["remote"], cwd=bare)
        git(repo, "fetch", "--depth=1", "--no-tags", "--no-recurse-submodules",
            state["remote"], f"{self.branch_ref}:refs/backup/target",
            f"{self.tag_ref}:refs/backup/original", cwd=bare)
        tips = git(repo, "rev-parse", "refs/backup/target^{commit}", "refs/backup/original",
                   "refs/backup/original^{commit}", cwd=bare).decode().splitlines()
        if tips != [target, tag["ref_sha"], tag["commit"]]:
            raise Stop(f"{repo}: refs changed during backup. Preview again.")
        new_ref = target
        if tag["ref_sha"] != tag["commit"]:
            raw = git(repo, "cat-file", "tag", tag["ref_sha"], cwd=bare)
            header, _, message = raw.partition(b"\n\n")
            if (b"type commit" not in header.splitlines() or
                    re.search(rb"(?m)^-----BEGIN (PGP|SSH|SIGNED MESSAGE)", message)):
                raise Stop(f"{repo}: refusing to replace a signed or nested tag")
            git(repo, "tag", "-a", "--no-sign", "--cleanup=verbatim", "-F", "-", TAG, target,
                cwd=bare, data=message)
            new_ref = git(repo, "rev-parse", self.tag_ref, cwd=bare).decode().strip()
        self.prepared[repo] = new_ref
        # Check receive-pack access for all updates before the first real push.
        # Server hooks and protection rules can still reject the actual operation.
        self.push_ref(state, tag["ref_sha"], new_ref, dry_run=True)

    def push_ref(self, state, expected, new_ref, *, dry_run=False):
        repo = state["repo"]
        bare = self.folder(state) / "backup.git"
        # A pushInsteadOf rule can silently select a fork with the same old tag.
        # Compare effective URLs in memory only, as Git may inject credentials.
        inspected = git(repo, "ls-remote", "--get-url", state["remote"])
        if (git(repo, "remote", "get-url", "--all", "origin", cwd=bare) != inspected or
                git(repo, "remote", "get-url", "--push", "--all", "origin", cwd=bare) != inspected):
            raise Stop(f"{repo}: Git fetch and push URLs differ. Check Git URL rewrites.")
        flags = ["--dry-run"] if dry_run else []
        output = git(repo, "push", "--porcelain", "--no-follow-tags", "--recurse-submodules=no",
                     *flags, f"--force-with-lease={self.tag_ref}:{expected}", state["remote"],
                     f"{new_ref}:{self.tag_ref}", cwd=bare)
        # A concurrent writer can make push report success with "up to date".
        if not any(line.startswith(b"+\t") for line in output.splitlines()):
            raise Stop("Git did not confirm a tag replacement. Check the remote tag.")

    def push(self, state, expected, new_ref, commit):
        repo = state["repo"]
        self.push_ref(state, expected, new_ref)
        self.changes[repo] = new_ref
        self.results[repo]["completed"].append(f"pushed {TAG} at {commit}")
        if self.inspect(repo)["tag"] != {"ref_sha": new_ref, "commit": commit}:
            raise Stop("tag read-back check failed")
        self.results[repo]["completed"].append("verified remote tag")

    def refresh(self, state):
        self.push(state, state["tag"]["ref_sha"], self.prepared[state["repo"]], state["target"])

    def restore(self, state):
        original = state["tag"]
        self.push(state, self.changes[state["repo"]], original["ref_sha"], original["commit"])

    def recovery(self, state):
        return [f"Check refs/tags/{TAG} in {state['repo']} before retrying. "
                f"The original object is refs/backup/original in {self.folder(state) / 'backup.git'}."]


def load_config(path):
    global REPOS, BRANCH, TAG
    try:
        data = json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
        repos, branch, tag = data["repos"], data["branch"], data["tag"]
    except OSError:
        raise Stop(f"No config at {path}. Copy release-refresh.example.json and edit it.") from None
    except (ValueError, KeyError, TypeError):
        raise Stop(f"{path} must be JSON with 'repos', 'branch' and 'tag'.") from None
    name = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]*")
    if (not isinstance(repos, list) or not repos
            or not all(isinstance(r, str) and r.count("/") == 1
                       and all(name.fullmatch(p) for p in r.split("/")) for r in repos)
            or len({r.split("/")[1].lower() for r in repos}) != len(repos)):
        raise Stop(f"{path}: 'repos' must list OWNER/NAME entries with different names.")
    if not all(isinstance(v, str) and name.fullmatch(v) for v in (branch, tag)):
        raise Stop(f"{path}: 'branch' and 'tag' must be plain names without slashes.")
    REPOS, BRANCH, TAG = tuple(repos), branch, tag
    return data


def pick_repos(names):
    allowed = {**{r: r for r in REPOS}, **{r.split("/")[1]: r for r in REPOS}}
    unknown = [n for n in names if n not in allowed]
    if unknown:
        raise ValueError(f"not an allowed repository: {', '.join(unknown)}")
    chosen = {allowed[n] for n in names}
    return [r for r in REPOS if not names or r in chosen]


def main(argv=None):
    parser = argparse.ArgumentParser(description="Preview or refresh configured tags and releases.",
                                     allow_abbrev=False)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--tags-only", action="store_true", help="move tags using Git authentication")
    modes.add_argument("--full", action="store_true",
                       help="refresh tags and releases via REST (default)")
    parser.add_argument("--repo", action="append", default=[],
                        help="limit to an allowed repository (repeatable, default: all)")
    parser.add_argument("--apply", action="store_true", help="make the previewed changes")
    parser.add_argument("--rollback-on-failure", "--rollback", action="store_true",
                        help="on apply failure, try to restore confirmed changes in reverse order")
    parser.add_argument("--config", default="release-refresh.json")
    parser.add_argument("--plan", default="release-refresh-plan.json")
    parser.add_argument("--backup-dir", default="release-refresh-backups")
    parser.add_argument("--api-url",
                        default=os.environ.get("GITHUB_API_URL", "https://api.github.com"),
                        help="GitHub Enterprise Server: https://HOST/api/v3")
    args = parser.parse_args(argv)
    try:
        config = load_config(args.config)
        repos = pick_repos(args.repo)
        if args.tags_only:
            harness = TagsOnly(config.get("git_base_url", "https://github.com"),
                               repos, args.plan, args.backup_dir)
        else:
            token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
            if not token:
                raise Stop("set GH_TOKEN or GITHUB_TOKEN first.")
            harness = Harness(GitHub(args.api_url, token), repos, args.plan, args.backup_dir, token)
    except Stop as exc:
        print(f"STOPPED: {exc}", file=sys.stderr)
        return 1
    except ValueError as exc:
        parser.error(str(exc))
    try:
        if args.apply:
            harness.apply(args.rollback_on_failure)
        else:
            harness.preview(args.rollback_on_failure)
        return 0
    except KeyboardInterrupt:
        if any(r["completed"] for r in harness.results.values()):
            harness.report()
            print("\nSTOPPED: interrupted. Preview again to see what is left.", file=sys.stderr)
        else:
            print("\nSTOPPED: interrupted before any change.", file=sys.stderr)
        return 1
    except (Stop, OSError) as exc:
        print(f"\nSTOPPED: {harness.clean(exc)}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
