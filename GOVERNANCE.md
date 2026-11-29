# Governance

Polder is a young project with a lightweight governance model. We will formalize it further as
the contributor base grows.

## Roles

- **Contributors**: anyone who opens an issue, discussion, or pull request.
- **Maintainers**: contributors with write access who review and merge pull requests, triage
  issues, and cut releases. They are listed in the `@polder-ai/maintainers` team and in
  [`.github/CODEOWNERS`](.github/CODEOWNERS).
- **Area owners**: maintainers responsible for one area (for example, `agents/`, `profiles/`, or
  `apps/web/`), recorded in `CODEOWNERS`.

## Decision making

We follow the polder model: we seek consensus.

1. Most decisions happen in pull requests and issues. A maintainer's approval plus green CI is
   enough to merge.
2. Significant technical decisions (new public contracts, dependencies, breaking changes) are
   recorded as an [architecture decision record](docs/adr/) and stay open for comments for at
   least 5 days.
3. If consensus cannot be reached, the maintainers decide by simple majority. The project lead
   breaks ties.

## Becoming a maintainer

Contributors who have made sustained, high-quality contributions and reviews may be nominated by
an existing maintainer. The other maintainers confirm by consensus. Inactive maintainers (no
activity for 6 months) move to emeritus status and can return at any time.

## Project lead

The founding maintainer serves as project lead until the maintainers adopt a different model.

## Contact

| Purpose | Contact |
|---|---|
| Code of Conduct reports (confidential) | [conduct@polder-ai.org](mailto:conduct@polder-ai.org), an alias that reaches every maintainer |
| Security vulnerabilities | Private advisory, see [SECURITY.md](SECURITY.md) |
| Everything else | [GitHub Discussions](https://github.com/polder-ai/polder/discussions) |

Code of Conduct reports are read only by maintainers who are not involved in the reported
incident.

