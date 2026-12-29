# Release refresh harness

Refresh one named tag at the tip of a configured branch in each selected
repository. Each repository resolves its own commit. Python 3.9+ is required.
There are no Python dependencies and neither mode requires the GitHub CLI.

| Mode | Authentication | Effect on apply |
|---|---|---|
| `--tags-only` | Git with existing HTTPS credentials or SSH keys | Move the existing tag with a single guarded push. No GitHub API calls. |
| `--full` (default) | GitHub REST API token | Delete and recreate the tag and published release, restoring metadata and assets. |

**Check your deployment trigger before choosing a mode.** A tag update can
trigger a tag push workflow. It does not publish a release or create a new
tag. A workflow listening for `release.published` or tag creation alone will
miss it. Both modes skip tags already at the target commit, so running
`--full` after a tag-only update will usually skip publication too.

## Preview and apply

Copy `release-refresh.example.json` to the ignored `release-refresh.json`.
Set `repos` to the allowed `OWNER/NAME` entries with distinct repository names.
Set `branch` and `tag` to plain names without slashes. Use `--config PATH`
to choose another file. Add `--repo app-service` to **both** commands to
limit the run. Repeat `--repo` to select several.

### Tags only

```sh
python release_refresh.py --tags-only
python release_refresh.py --tags-only --apply
```

Git must be installed with noninteractive read and push access. The remote
is `<git_base_url>/<OWNER>/<NAME>.git`. The optional base defaults to
`https://github.com`. You can set `ssh://git@github.com`, an HTTPS enterprise
host, or a `file:///absolute/path` for local testing. Keep credentials out of
URLs. Configure authentication through Git. If Git URL rewrites point fetch
and push at different destinations, apply stops before updating tags.

Apply fetches both tips into a separate shallow bare backup for each changed
repository and tests push access with `git push --dry-run`. Server hooks or
tag protection may still reject a push. A lease on the exact tag object
guards each update. The harness checks the resulting ref and peeled commit.
Lightweight tags stay lightweight. Annotated tags keep their message and use
your Git tagger identity. Signed and nested tags that need moving stop the
run during backup, before any remote write.

### Full releases

Set `GH_TOKEN` or `GITHUB_TOKEN` securely to a classic token with the `repo`
scope. Fine-grained tokens do not report the scopes required by the
permission check. For GitHub Enterprise Server pass
`--api-url https://HOST/api/v3`. This option only affects full mode.

```sh
python release_refresh.py --full
python release_refresh.py --full --apply
```

Full mode requires an existing published release. It backs up release
metadata and verifies the asset bytes before deletion. It then checks the
new tag, release URL, metadata, and assets. If GitHub omits an asset digest,
the harness downloads it to compare its SHA-256 with the backup. A failed
download or mismatch stops the run. If a backup asset contains the active
token, the harness stops before saving that asset or changing a repository.

## Safeguards and recovery

Preview is read-only on the remote. It saves `release-refresh-plan.json`.
Apply requires the same mode, destinations, selection, branch, tag and
inspected state. Preview again after upgrading from an older plan. A missing
branch or tag stops either mode. After backups, the harness rechecks the
whole selection including skipped repositories, then each repository just
before updating it. There is no lock across repositories.

By default, a failure stops the run and leaves completed changes in place.
For best-effort rollback, add `--rollback-on-failure` (alias `--rollback`)
to the **apply** command in either mode. This example follows a tags-only preview.

```sh
python release_refresh.py --tags-only --apply --rollback-on-failure
```

Rollback works in reverse order on confirmed writes, including a partially
completed repository. Git uses another lease to restore the exact original
tag object. Full mode checks the tag, release ID, metadata, and assets before
restoring the old tag. It can reuse a release, finish a known draft, or
recreate a deleted release from backup. REST lacks a conditional tag update,
so a change can still race the last check. Release IDs, timestamps, and
external effects such as deployments cannot be restored. Rollback can
itself trigger another deployment.

**A failed run exits nonzero even after successful rollback.** Check the
console and `release-refresh-backups/<run>/report.json` for outcomes and
recovery steps. An interrupted request can take effect without confirmation.
Verify the live state against `state.json` before retrying. Protect the
backups as source code or release assets. Git backups retain
`refs/backup/original` and `refs/backup/target` in `backup.git`.

## Offline tests

```sh
python -m unittest -v
```

The Git tests use disposable local repositories and a receive hook to
record tag pushes. The mock GitHub API records publication when a release
is published directly or a draft becomes public. These tests exercise both
event paths locally. They cannot tell which event a real deployment consumes.

| Evaluator | Requirement | Checks |
|---|---|---|
| E01 | 1 | Only the configured repositories; all by default, either by choice |
| E02 | 2 | Each branch resolved separately and pinned to its full SHA |
| E03 | 3 | Read-only preview by default; writes need `--apply` |
| E04 | 4 | Token never stored, printed or sent to another host |
| E05 | 5 | Every repository checked before any delete; blockers and missing items stop the run |
| E06 | 6 | Complete backup before the first delete |
| E07 | 6 | Stops if anything changed since the preview |
| E08 | 7 | Only the named tag and release recreated; metadata and assets kept |
| E09 | 7 | Up-to-date repositories skipped |
| E10 | 8 | SHA and URL read back from GitHub |
| E11 | 8 | Failure gives nonzero exit, completed actions and recovery steps |
| E12 | Full mode | REST-only operation, publication events and guarded rollback |
| GitTags | Tags only | Local Git pushes, leases, previews, annotations and rollback |
