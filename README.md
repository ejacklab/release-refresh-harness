# Release refresh harness

Deletes and recreates one named release and tag across paired GitHub repositories,
at the current remote commit of a named branch in each.
Python 3.9+, no packages to install.

## Use

Copy `release-refresh.example.json` to `release-refresh.json` and set your
repositories, branch and tag. Git ignores that file, so your names stay private.

Set `GH_TOKEN` to a classic token with the `repo` scope (or the output of
`gh auth token`). Fine-grained tokens are refused because GitHub does not report
what they may do, so write permission would be uncertain.

    python release_refresh.py            # preview, changes nothing on GitHub
    python release_refresh.py --apply    # refresh exactly what was previewed

Add `--repo app-service` (to both commands) for one repository.
For GitHub Enterprise Server add `--api-url https://HOST/api/v3`.

If the branch, tag or release is missing in any selected repository, the run
stops before changing anything and says which one.

Backups and `report.json` go to `release-refresh-backups/`. The backups contain the
release assets, so treat that folder like the releases themselves.

## Evaluators

    python -m unittest -v test_release_refresh

They use a local mock GitHub API and never contact the real one.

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
