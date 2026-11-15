# Settings and the admin token

Some settings can be changed in the web app, under **Administration > Settings**, without a
restart: the product name, the four brand colors, the assistant's name and gender, and the
language of the answers the gateway writes itself. This page explains who may change them, where
the admin token of a single-user installation lives, and how to lock the settings.

## Where a value comes from

Each setting has three sources. The first one that has a value wins:

1. a value saved in the web app (stored in the gateway's database, `data/threads.db` by default);
2. `polder.yaml`: the `branding` section, the `assistant` section, and the top-level `language`;
3. the built-in default (product name "Polder AI", assistant "Berta").

Saving a field in the web app overrides the file for that field only. The gateway uses a saved
value from the next request on. The fusion service reads its own language at startup, so a
changed language reaches fusion's prompt after you restart fusion.

## Who is an admin

**With sign-in on** (`identity.keycloak.enabled: true`), members of `identity.keycloak.adminGroup`
are admins, as for roles and permissions. The admin token does not exist in this mode.

**Single-user mode** (sign-in off, the quickstart) is meant for a single-user machine: it has
no accounts, so the gateway creates an admin token at its first start. Anyone who can read that
token can become the admin, and the admin manages these settings and also roles and permissions
(the access administration). Signing in works with a one-time link:

1. Start the platform. On a loopback address the gateway logs where the token lives, never the
   token itself:

    ```text
    admin token: /path/to/polder/data/admin-token; run `python3 tools/admin-url.py` for a sign-in link
    ```

2. From the project root, print a sign-in link:

    ```bash
    python3 tools/admin-url.py
    ```

    It prints `http://127.0.0.1:3000/admin/claim?code=…` (the port of `api.port`; `https://`
    when the gateway serves TLS or `identity.requireHttps` is on) and nothing else. The code in
    the link is derived from the token, not the token itself; it works **once** and only for
    **five minutes**. Without a token (the gateway has not started yet, or keeps its database in
    memory) the tool explains why and exits with status 1. It needs only Python's standard
    library.

3. Open that link in the browser you use for Polder. The gateway sets an admin cookie and sends
   you to the start page: `/` on the gateway itself when it serves the web app (the default), or
   the development server on `web.port` when you run `ng serve`. The gear icon in the header now
   opens the administration. A used or expired link says so: run the tool again for a new one.

The admin cookie is valid for 12 hours (`settings.adminSessionMaxAgeMs`). **Sign out of
administration** on the Settings page ends the admin session in every browser at once (the
gateway remembers this across restarts) and clears the cookie in yours.

The token never appears in a URL or a log. The request log also censors claim codes and any
`token` or `code` parameter, and a redirect never repeats one: with `identity.requireHttps` on,
a sign-in link opened over plain `http://` gets an error instead of a redirect. Single-user mode
never listens on another address than loopback: the gateway refuses to start that way.

## Where the token lives

The gateway (`apps/api/src/admin/admin-token.ts`) and `tools/admin-url.py` both follow this
table; it is the one documented place for the rule.

| Situation | Token location |
|---|---|
| `POLDER_ADMIN_TOKEN` is set | That variable (at least 32 characters, each a letter, a digit, `_` or `-`); no file is written |
| `POLDER_DATA_DIR` is set | The file `admin-token` in that directory |
| Otherwise | The file `admin-token` next to the threads database (`threads.databasePath`, or `POLDER_THREADS_DATABASE_PATH`): `data/admin-token` by default |
| The threads database is `:memory:` and neither variable is set | Memory only: no file, no sign-in link; set one of the variables |

Relative paths resolve like the gateway resolves them: `POLDER_DATA_DIR` against the working
directory, the database path against the project root.

The gateway creates the file with permissions `0600` (only your user can read it) in a directory
it creates with `0700`. It opens an existing file without following a symlink, refuses a file
that belongs to another user, and tightens a file that others can read to `0600`, each with a
warning in the log. On Windows it removes inherited permissions from the new file (and from its
folder, when it creates that) and grants only you full control, with `icacls <path>
/inheritance:r /grant:r <DOMAIN>\<user>:F`; if that fails it logs a warning and the file keeps
the permissions of its folder. `data/` is ignored by Git, and so is any file named `admin-token`.

Anyone who can read this file can change the settings and the roles and permissions, so treat
it like a password: do not copy it, or a sign-in link, into tickets, chats, or screenshots.

## Rotate the token

1. Stop the gateway.
2. Delete the token file (`data/admin-token`, or the one in `POLDER_DATA_DIR`).
3. Start the gateway. It creates a new token; `python3 tools/admin-url.py` prints a new link.

Every admin cookie issued under the old token stops working at once. With `POLDER_ADMIN_TOKEN`,
set a new value and restart instead.

## Lock the settings

When the configuration is managed outside the web app, for example from a deployment tool, set:

```yaml
settings:
  locked: true
```

The settings page then shows the values read-only with a note, and the gateway refuses every
change (HTTP 409 `locked`). Values saved earlier stay in effect; to drop them, unlock, reset the
fields, and lock again.

## Requests the gateway refuses

The settings API (`GET` and `PUT /api/settings`), the access administration
(`/api/access-admin/…`), the sign-in link, and the sign-out only accept requests whose `Host`
header is `127.0.0.1`, `localhost`, or `[::1]` with the gateway's port, and whose `Origin`, when
the browser sends one, is the gateway itself. Only while the gateway does not serve the web app
itself (development with `run-all --dev`, where the `ng serve` dev server runs on another port)
are the origins of `api.corsOrigins` accepted too. A write must send JSON (else HTTP 415).
With sign-in on and `api.publicUrl` set, the public address is accepted too. This stops other
websites from changing your settings through your browser, including through DNS rebinding.
Every change is recorded in the gateway's audit log with who made it and the old and new values.
