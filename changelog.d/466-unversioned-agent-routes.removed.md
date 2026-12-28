- The agents no longer serve the unversioned routes from before the agent contract v1 (ADR 0025).
  Polder itself has called only `/v1` since 0.1.0-rc.1, so this concerns only your own scripts:
  `POST /search` is now `POST /v1/search`, `POST /ask` is `POST /v1/ask`, and
  `GET /media/{id}` is `GET /v1/media/{id}`. The filter `domains`, `space_keys`, or `project_keys`
  is now `shards`, and every hit has the v1 shape (#466).
- Filesystem agent: `POST /api/run` is now `POST /v1/admin/run`, and `POST /api/rebuild-index` is
  `POST /v1/admin/rebuild-index`, with the same key. Your own copy of `tools/run-all.yaml` needs
  `run_path: /v1/admin/run`. `GET /status` is `GET /v1/status`, with only the `index` block: the
  last run is `index.run`, the file counters are on the status page at `GET /`, whether the
  schedule is on is in `GET /healthz`, its cron line is in `config.yaml`, and the suggested domains
  are in the file that `potential_domains.summary_file` names (#466).
- Confluence agent: the queued `POST /ask` with `GET /job/{id}` is now `POST /v1/ask`, which
  returns the answer in the response, still one question at a time. `GET /status` is gone with the
  queue; use `GET /healthz` to see whether the agent runs (#466).
