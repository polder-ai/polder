---
name: verify
description: >
  Run the project's checks that apply to the current change and report honestly what passed,
  what failed, and what was not run. Use before reporting any change as done, before a commit or
  pull request, or when the user asks to verify, test, lint, or check hygiene.
---

# Verify a change

`AGENTS.md` lists the checks. This skill picks the ones the change needs, runs them, and reports.

## 1. Classify the change

```bash
git status --short
git diff --stat main...HEAD   # in a fork: upstream/main...HEAD
```

| Touched | Run |
|---|---|
| Any `*.py` (`packages/`, `agents/`, `services/`, `tools/`) | A |
| `apps/`, `packages/shared-types/` | B |
| `profiles/`, or an agent's `config.example.yaml` | A, plus `uv run pytest packages/sdk/tests/test_profile.py -q` |
| `packages/launcher/`, `tools/run-all.py`, `tools/control_channel.py`, `tools/run-all.yaml` | A, plus `uv run pytest packages/launcher tools/tests/test_run_all_control.py tools/tests/test_control_channel.py -q` |
| `docs/`, `mkdocs.yml` | D |
| Anything | C |

## 2. Run the checks

A. Python: `uv run ruff check .`, `uv run ruff format --check .`, `uv run mypy`,
   `uv run pytest -m "not heavy"`. While iterating, scope pytest to the package you changed (for
   example `uv run pytest agents/jira/tests -q`), then run the full suite once at the end.

B. TypeScript: `pnpm -r lint`, `pnpm -r test`, `pnpm -r build`.

C. Public hygiene: `python3 tools/check_public_hygiene.py` (`py -3` on Windows). To fix a finding,
   replace private IP addresses with RFC 5737 addresses (`192.0.2.0/24`, `198.51.100.0/24`,
   `203.0.113.0/24`), email addresses with `example.com` or `*.example.test` addresses, and
   drive-letter paths with relative paths. Add `hygiene: allow` to a line only when the match is
   intended and harmless, and say so in your report. Maintainers can point
   `POLDER_PRIVATE_DENYLIST` at a private term list kept outside the repository; never print,
   copy, or commit its contents.
   Also run `python3 tools/changelog.py check` (`py -3` on Windows). It validates the fragments
   in `changelog.d/` and the **Unreleased** section of `CHANGELOG.md`.

D. Docs: `uv run mkdocs build --strict`. Check that every command, path, and link the changed
   docs mention exists.

Tests must stay offline. A new test should fail without the change it covers; name the defect it
catches.

## 3. Report

```text
verify: <branch>
A python      passed (ruff, format, mypy, pytest: N passed, M skipped)
B typescript  not run (no TypeScript changes)
C hygiene     passed
D docs        not run (no docs changes)
Not verified here: <what needs real hardware, models, or a running stack, and how to check it>
```

- Never report a check as passed when it did not run. "Not run" with a reason is a valid result.
- A failing check means the work is not done: fix it, or report the failure plainly.
- Do not install tools globally to make a check run. Report it as not run instead.
