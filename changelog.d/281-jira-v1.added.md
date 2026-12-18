- The Jira agent serves the agent contract v1 next to its current routes: `/v1/search`,
  `/v1/ask`, and `/v1/media/{media_id}`, with a `Document` on every hit (the issue's title, browse
  link, and issue key), and `GET /healthz` reports the agent id, version, and contract (#281).
