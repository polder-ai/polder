- The maintenance tools skip an agent whose `agent.yaml` the gateway would skip (a reserved or
  invalid id, or an id that differs from the folder name), with a warning, and `polder doctor`
  lists such manifests with the reason and the file to fix (#281).
