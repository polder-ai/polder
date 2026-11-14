# 0009. One inference runtime on the default path

- **Status:** Proposed
- **Date:** 2026-11-13

## Context

The quickstart runs two inference runtimes. llama.cpp (`llama-server`) serves answer synthesis on
one port and embeddings on another. Ollama serves one job: the filesystem agent's document
classifier, an LLM fallback after a keyword pre-pass
(`agents/filesystem/src/polder_agent_filesystem/classifier/domain_classifier.py`). The optional
vision OCR second pass also uses Ollama, and is off by default
(`packages/sdk/src/polder_sdk/vlm_ocr.py`).

For a user who installs a desktop app, Ollama costs a lot for that one job:

- A third-party installer that our bundle cannot include, and one more process to supervise.
- The `qwen3:4b` model: 2.5 GB of download, and most of the gap between about 8 GB of memory in
  normal use and about 13.6 GB while indexing ([What it costs](../first-answer.md#what-it-costs)).

The classifier needs structured output, thinking turned off, and a fixed context size
(`agents/filesystem/src/polder_agent_filesystem/classifier/ollama_backend.py`). `llama-server`
supports all three through its OpenAI-compatible API: `response_format` with a JSON schema, and
`chat_template_kwargs` with `{"enable_thinking": false}`
([llama.cpp server README](https://raw.githubusercontent.com/ggml-org/llama.cpp/master/tools/server/README.md)).
The inference server of the quickstart already runs a 4B model with thinking turned off
(`tools/run-all.yaml`). The classifier factory is documented as the seam for other backends.

## Decision

- **Ollama leaves the default path.** No default profile, setup step, or installer requires it.
- **The classifier runs on the inference server that already runs.** A new classifier backend
  calls `llama-server` through its OpenAI-compatible chat API with a JSON schema for the answer,
  thinking turned off, and the context size set by the profile. It becomes the default in
  `agents/filesystem/config.example.yaml`.
- **Ollama stays an optional backend.** `classifier.backend: ollama` keeps working for users who
  run Ollama already or want a different classifier model. The vision OCR pass stays
  Ollama-only and optional.
- **Precondition.** The default changes only after a classifier evaluation on the sample corpus
  shows that the new backend agrees with the current Ollama classifier on at least an agreed share
  of documents. The threshold is set before the evaluation runs, during the review of this ADR or
  of the implementing pull request, and the results are recorded with the change. If the
  threshold is not met, Ollama stays the default and this ADR is revisited.

## Consequences

- One runtime fewer to install, update, and supervise. The default download drops by about
  2.5 GB.
- Classification and answer synthesis share one `llama-server`. Indexing can slow down answers
  while it runs. Concurrency stays bounded by `max_concurrent_classify`, and the evaluation
  measures latency as well as agreement.
- Classification results are cached under a key that includes the model name
  (`domain_classifier.py`). Switching backends therefore reclassifies every document once.
- Classifier quality depends on the inference model that the profile chooses
  ([ADR 0010](0010-hardware-detection-and-profile-contract-v2.md)). A profile that changes the
  inference model needs a new evaluation.
- `tools/setup-ollama.py` and the Ollama sections in the profiles become optional, and the docs
  move them out of the quickstart.

## Alternatives considered

- **Keep Ollama on the default path.** No classifier risk, but users must install a separate app
  and download a second model. Rejected for the desktop install.
- **Bundle Ollama.** Ollama is MIT-licensed, so this is allowed. Rejected: it duplicates the
  llama.cpp runtime we already ship, adds its own GPU libraries and update cycle, and does not
  reduce memory.
- **A third `llama-server` just for the classifier.** Keeps classification off the answer path, at
  the cost of another loaded model and its memory. Rejected for the default; a profile for a large
  machine can still point the classifier at a separate server.
- **Drop the LLM fallback and keep only keyword rules.** Rejected: it lowers classification quality
  for documents the keyword pre-pass cannot place.
