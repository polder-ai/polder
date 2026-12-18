- The gateway now finds agents from their `agent.yaml` manifests and talks to every agent over
  the v1 contract. `agents.<id>.enabled: false` turns an agent off, and the default endpoint comes
  from the manifest's port. `media.allowedSources` drops disabled agents and agents without media
  with a warning. Jira source titles now read "KEY: summary", and links with an unknown scheme,
  or a bare server path, are left out (#281).
