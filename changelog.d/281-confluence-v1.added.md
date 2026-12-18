- The Confluence agent serves the agent contract v1 next to its current routes: `/v1/search`,
  a synchronous `/v1/ask`, and `/v1/media/{media_id}`, with a `Document` on every hit, and a new
  `GET /healthz` reports the agent id, version, and contract (#281).
