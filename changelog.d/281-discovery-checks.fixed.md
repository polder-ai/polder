- The maintenance tools skip an agent whose `agent.yaml` the gateway would skip (a reserved or
  invalid id, or an id that differs from the folder name), with a warning, and `polder doctor`
  lists such manifests with the reason and the file to fix (#281). For an agent that is not built
  in, the doctor also names the other gateway rules it breaks, such as a missing `display_name`,
  `version`, `contract`, `capabilities`, or `port`.
