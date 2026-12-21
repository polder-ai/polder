---
name: release
description: >
  Prepare a release, or a patch for an older release line, per the trunk-based model in
  CONTRIBUTING.md: version bump in every package, changelog, and the merge and tag steps. For maintainers. Only runs when invoked as
  /release; never starts on its own.
argument-hint: '[version, e.g. 0.2.0 or 0.1.1 for a patch]'
disable-model-invocation: true
---

# Prepare a release

The process is in `CONTRIBUTING.md`, section "Releases (maintainers)". Read it first. The target
version is `$ARGUMENTS`; if it is empty, ask. Confirm each step that changes a shared branch with
the user before running it. Never push, tag, or merge without an explicit yes for that step.

## 1. Branch

- Normal release: a short-lived `chore/release-X.Y.Z` branch from an up-to-date `main`
  (`git switch main && git pull --ff-only`). There is no release branch.
- Patch for an older release line: only then create `release/X.Y` from the tag of that line
  (`git switch -c release/X.Y vX.Y.0`). The fix must already be on `main`; backport it with
  `git cherry-pick -x <commit>` on a branch off `release/X.Y`, and branch the version bump off
  `release/X.Y` as well.

Check `git status` first; the working tree must be clean.

## 2. Bump versions

Every workspace package carries the version. `pyproject.toml` and `agent.yaml` use the PEP 440
form (`0.2.0a1`); `package.json` uses the SemVer form (`0.2.0-alpha.1`). Find each one:

```bash
git grep -n -E '^version|"version"' -- '*/pyproject.toml' '*/*/pyproject.toml' '*/package.json' '*/*/package.json' 'agents/*/agent.yaml'
```

The list includes `packages/sdk/pyproject.toml` and `packages/launcher/pyproject.toml`; bump both.
Leave the workspace root `pyproject.toml` (`0.0.0`, not published) alone. Then refresh the lock
file with `uv lock` and check that the diff only changes Polder package versions.

## 3. Changelog

- Preview, then assemble, with the SemVer form of the version (`py -3` on Windows):

  ```bash
  python3 tools/changelog.py release X.Y.Z --dry-run
  python3 tools/changelog.py release X.Y.Z
  ```

  The script merges the fragments in `changelog.d/` with any entries already under
  **Unreleased** into `## [X.Y.Z] - YYYY-MM-DD`, leaves an empty **Unreleased** heading above it,
  updates the compare links, and deletes the fragments. If it says that it could not delete some
  of them, delete those by hand; do not run it again.
- Then, in the new `## [X.Y.Z]` section, collapse the branch diary: one initiative is one entry; a
  regression introduced and fixed before the release never reached a user, so drop it; state
  dependency bumps as the net change.
- On a release line without `tools/changelog.py`, follow "Patch an older release line" in
  `CONTRIBUTING.md`.

## 4. Verify and commit

Run `/verify` with every check, including `uv run mkdocs build --strict`.

Then the pre-release citation check (step 5 of "Cut a release" in `CONTRIBUTING.md`). It needs
Polder running from this branch with the sample corpus indexed. When it is not running, ask the
maintainer to start it (`uv run polder start`) or to run the check and paste the result; do not
skip it. With Polder running:

```bash
uv run python tools/eval_citations.py --questions eval/citations/release-questions.yaml \
  --runs 5 --delay 2 --markdown "${TMPDIR:-/tmp}/citations.md"
```

It must exit 0. Put its Overall table and multi-source coherence line in the pull request
description, next to those of the previous release. Write the reports outside the repository;
never commit them.

Stage the version bump files and `git add CHANGELOG.md changelog.d` explicitly. Commit as `chore(release): X.Y.Z`
with `git commit -s`; the pull request title is the same.

## 5. Hand over

Give the maintainer the remaining steps, in order, without running them:

1. Open a pull request titled `chore(release): X.Y.Z` into `main` (or into `release/X.Y` for a
   patch). It is squash-merged.
2. After the merge, update the target branch and check that `git log -1 --format=%s` starts
   with `chore(release): X.Y.Z` (a squash merge appends ` (#N)`). Then tag that commit and push the tag:
   `git tag -a vX.Y.Z -m "Polder X.Y.Z" && git push origin vX.Y.Z`. The tag uses the SemVer form
   (`v0.2.0-alpha.1`).
3. The tag builds a draft GitHub release. Write its notes by hand in US English (en-US) with a
   Dutch (nl-NL) version in a collapsed block, as `CONTRIBUTING.md` describes, and show them to
   the maintainer before anything is published.
4. After the maintainer has published the draft release, post the announcement in GitHub
   Discussions as described in `CONTRIBUTING.md`, section "Cut a release": category
   **Announcements**, title `Polder X.Y.Z is out`, written from the published notes and
   hygiene-checked. Pin it and unpin the previous one. Post only after an explicit yes.
