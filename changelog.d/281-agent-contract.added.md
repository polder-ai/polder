- ADR 0025 proposes the agent contract v1: an `agent.yaml` manifest the gateway reads, one
  versioned HTTP API described in `docs/contracts/agent-api.openapi.yaml`, and a common `Document`
  with timestamps, author, source URL, and access list, mirrored in the SDK and the shared types
  (#281).
