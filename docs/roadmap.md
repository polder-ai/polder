# Roadmap

This roadmap describes intent, not commitments. Discuss changes in
[GitHub Discussions](https://github.com/polder-ai/polder/discussions). A ticked item exists in the
repository today; it does not mean the item is verified on every platform. The ticks were last
checked against the code on 2026-11-13.

## v0.1.0: first usable release

**Goal:** a new user can run Polder on a laptop from the README alone, index a folder of
documents, and chat with cited answers.

- [x] Repository skeleton: license, governance, branch model, documentation source (MkDocs)
- [ ] CI and security scanning: the workflows exist in `.github/workflows/` and have not run on
      GitHub yet
- [x] `polder-sdk` core modules: system profiles, device detection, inference and embedding
      clients, VLM OCR, chunking, retrieval helpers, shard metadata and reuse, media store,
      locale catalogs, platform config
- [ ] Agent contract v1 and registry (agents are still listed in the gateway): `agent.yaml`
      manifest, HTTP API (OpenAPI), shared contract test suite, and a `Document` type with
      required metadata (timestamps, author, source URL, access list)
- [ ] Document-level access control: hits are filtered by the caller's groups *before* ranking
- [ ] Guardrail pipeline (rule-based, local): prompt-injection heuristics, PII redaction, graceful
      fallback answers
- [ ] Tracing with OpenTelemetry, off by default and exported only to a self-hosted collector
- [ ] Evaluation sets per agent (synthetic corpus + questions) and an end-to-end citation check
- [x] Agents: file shares (PDF, Office, HTML, plain text, Markdown), wiki exports, issue-tracker
      backups. OCR of scanned PDFs and images needs the optional `ocr` extra and the Tesseract
      binary; for scanned PDFs in the file-share agent it also needs the AGPL-licensed
      `pdf-fallback-agpl` extra
- [x] Services: answer fusion with citation validation, cross-encoder reranking, document tools
- [x] Web UI and API gateway with OIDC (Keycloak-compatible) and a local single-user mode
- [ ] Generic OpenID Connect discovery and claim-to-role mapping
- [x] System profiles: CPU-only, Apple Silicon, AMD unified memory. Only `cpu-16gb` has been run
      end to end, on macOS and Windows 11
- [ ] System profile for NVIDIA GPUs, and a published profile schema
- [x] Process supervisor for native installs
- [ ] `docker compose` quickstart
- [x] English UI with an i18n layer (Dutch included)

## v0.2.0: monitoring and domain packs

- [ ] Source monitor agent: watches public sources (RSS, SRU, SPARQL), classifies new items
      with a local LLM, and keeps an audit trail
- [ ] Domain packs: taxonomy, prompts, keywords, and sources as configuration, with a gold
      evaluation set per pack
- [ ] Digest service: scheduled summaries and operational alerts over email, Slack, and Teams
- [ ] Hybrid retrieval (BM25 plus dense with reciprocal rank fusion)
- [ ] Structure-aware parsing: tables and heading paths preserved in chunks
- [ ] Optional local embedding- or LLM-based guardrails
- [ ] Answer feedback (opt-in) that flows back into the evaluation sets
- [ ] Bounded concurrency with backpressure, request deadlines, and schema-constrained decoding
      for every structured LLM output

## Later

- More runtimes as plugins (vLLM, MLX, LM Studio)
- Query routing across agents, and model routing per system profile (small model for routing and
  classification, larger model for synthesis)
- Signed releases and SBOMs for every image
- Helm chart
