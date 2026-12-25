# Security and privacy: what the logs hold

Polder keeps your documents and your questions on your own computer, and its logs hold no
document text. This page says what the gateway does log about the people who sign in, where those
logs are, and how long they stay. It is the decision of [#465](https://github.com/polder-ai/polder/issues/465):
the gateway keeps logging the signed-in user name, because it helps an audit of who signed in.
For the rest of the security model, see the [architecture overview](architecture/overview.md#security-model-today).

## When a user name is logged

Only when sign-in through an identity provider is on. In single-user mode, where nobody signs in,
the gateway logs no user names.

The user name is the `preferred_username` claim of the identity provider. When the provider sends
none, the log shows the user id (the `sub` claim) in its place.

| Moment | Level | What the line holds |
|---|---|---|
| A user signs in | info | The user name, and why the user was let in (for example through the required group) |
| A sign-in is refused because the user is not in the required group, or in the admin group or the group of an active role | warn | The user name, and the name of the required group |
| A sign-in cannot be checked because the access policy cannot be read | error | The user name, and the error message |
| A request arrives with a session that was not authorized at sign-in, or a session whose user lacks the required group while roles and permissions are off | warn | The user id and the user name (a `?` when the session has none), and the name of the required group |

Some lines hold the user id but not the user name:

- A session that predates a change of the access rules, so the user must sign in again (info).
- A request refused because the user lacks a group that its route needs (warn). The line also holds
  the request method and the address that was asked for. For a request without a session, it says
  `anonymous` instead of the user id.

Other failed sign-ins, such as a lost or mismatched sign-in state or a failed exchange with the
identity provider, are logged with a reason and without a user name. A refused admin request in
single-user mode is logged with the method and address only.

The logs never hold a question, an answer, a file name, or document text.

## Where the logs are

The gateway writes its log lines to its output. When you start Polder with `polder start`, the
supervisor copies the output of every service into one log file per day:
`<data>/logs/run-all/run-all-YYYY-MM-DD.log`, where `<data>` is the data directory (see
[What lives where](what-lives-where.md)). `polder logs` shows the newest of these files, and
`polder logs --follow` keeps showing new lines. Without a log directory the supervisor writes to
the console only.

The gateway can also write its own rotated file, `<data>/logs/api/api.log`. That is off by
default: you switch it on with `observability.logRotation.enabled` in your copy of
`polder.example.yaml`.

## How long they are kept

- The supervisor's daily files: a file is removed when its date is more than `retention_days`
  ago. The shipped value is 10, which is today and the 9 days before it. `0` keeps every file. A
  file that reaches `max_file_mb` (200 by default) continues in a numbered part. Both values are
  under `logging` in `tools/run-all.yaml`.
- The gateway's own file, when you switch it on: a new file starts when the current one reaches
  `maxSize` (20M) or after `interval` (1 day), whichever comes first, and the gateway keeps
  `maxFiles` (14) files. Older ones are removed. The values are under
  `observability.logRotation` in `polder.example.yaml`.

Nothing sends these logs anywhere. If you want a user name out of them sooner, delete the files:
Polder does not need old log files to run. A [diagnostics report](operations/reporting-a-problem.md)
holds log lines too, so read what it contains before you share it.
