- The filesystem agent serves the agent contract v1 next to its current routes: `/v1/search`,
  `/v1/ask`, `/v1/media/{media_id}`, `/v1/status`, and `/v1/admin/*`, with a `Document` on every
  hit, and `GET /healthz` reports the agent id, version, and contract. A shared contract test suite
  in `polder_sdk.agent_contract` checks an agent's app against `agent.yaml` (#281).
