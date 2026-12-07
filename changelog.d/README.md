# Changelog fragments

A pull request with a user-facing change adds one file here instead of editing
[CHANGELOG.md](../CHANGELOG.md). At release, `tools/changelog.py` moves these files into the
changelog and deletes them (see [Cut a release](../CONTRIBUTING.md#cut-a-release)).

## File name

`<issue>-<slug>.<type>.md`, for example `247-changelog-fragments.changed.md`. Without an issue,
use `<slug>.<type>.md`.

- `<slug>` is the short name of your branch, so two pull requests for one issue get different files.
- `<type>` is one of `added`, `changed`, `deprecated`, `removed`, `fixed`, or `security`. It picks
  the changelog section of the same name.
- Use only lowercase letters, digits, and hyphens before `.<type>.md`: at most 61 characters,
  starting with a letter or digit.

## Content

Write the Markdown exactly as it should appear in `CHANGELOG.md`. The script adds and rewraps
nothing.

- One or more bullets that start with `- `.
- Continuation lines are indented two spaces. Wrap at 100 columns.
- No blank lines between lines, and no headings.
- Add the issue reference, such as `(#247)`, yourself, where it reads best.
- Write relative links from the repository root (`docs/roadmap.md`, not `../docs/roadmap.md`),
  because the text moves to `CHANGELOG.md`.
- Save the file as UTF-8.
- No control characters except tabs, and no text-direction (bidi) overrides.

Say what changed and why, in one to three sentences. Depth belongs in the docs or an ADR.

## Example

`changelog.d/215-documents-folder.fixed.md`:

```markdown
- The setup wizard's documents step no longer shows the raw configuration placeholder as the
  current folder. It shows the folder itself (#215).
```

## Check

```bash
python3 tools/changelog.py check
```

On Windows, use `py -3 tools/changelog.py check`.

## Change something that is not released yet

To fix or extend a change that has not been released, edit its existing fragment instead of adding
one.
