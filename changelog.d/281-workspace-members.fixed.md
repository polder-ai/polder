- A folder in `agents/` that holds only an `agent.yaml` (a third-party agent installed elsewhere)
  no longer makes every `uv run` command in a checkout fail: the uv workspace lists the built-in
  agents by name instead of taking every `agents/*` folder as a package.
