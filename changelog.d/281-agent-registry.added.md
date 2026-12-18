- A fourth agent now works end to end: put its folder with an `agent.yaml` manifest under
  `agents/` and add an `agents.<id>` block to `polder.yaml`, and the gateway queries it, roles can
  grant it, and the web app shows its progress and sources. Its name in the app comes from the
  manifest's `display_name`, and `POLDER_AGENTS_<ID>_*` environment variables override its
  settings (#281).
- A third-party agent needs `agents.<id>.enabled: true`: a block without it, such as one only an
  environment override creates, leaves the agent off (#281).
