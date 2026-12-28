#!/usr/bin/env bash
# tools/smoke-inference.sh - end-to-end liveness check of a running Polder stack.
#
# Verifies, against the addresses in tools/run-all.yaml:
#   1. the inference server (:8005) and the shared embedding server (:8010) answer /health;
#   2. fusion (:8001), rerank (:8004), document-tools (:8007) and the API gateway (:3000)
#      answer /healthz;
#   3. every agent answers a real question (POST /v1/ask) through the inference server within
#      the budget: confluence (:8888), jira (:9999) and filesystem (:7777).
#
# It proves liveness only: it does not judge answer quality and sends no data anywhere but the
# loopback services. The agents need an index; an empty one still answers.
#
# Usage (after `python tools/run-all.py` is up):
#   bash tools/smoke-inference.sh           # everything
#   bash tools/smoke-inference.sh --quick   # health checks plus one agent (confluence)
#
# Override an address or the budget with POLDER_SMOKE_* variables, for example
# POLDER_SMOKE_API=https://127.0.0.1:3000 when the gateway runs with api.tls (the check then
# skips certificate verification: it only talks to loopback). POLDER_SMOKE_BUDGET_S sets the
# seconds each `ask` may take (default 180).
#
# Exit codes:
#   0 - all checks passed
#   1 - a health check failed (a server is down)
#   3 - an agent did not answer within the budget, or answered with an error

set -uo pipefail

QUICK=0
[[ "${1:-}" == "--quick" ]] && QUICK=1

API=${POLDER_SMOKE_API:-http://127.0.0.1:3000}
INFERENCE=${POLDER_SMOKE_INFERENCE:-http://127.0.0.1:8005}
EMBEDDING=${POLDER_SMOKE_EMBEDDING:-http://127.0.0.1:8010}
FUSION=${POLDER_SMOKE_FUSION:-http://127.0.0.1:8001}
RERANK=${POLDER_SMOKE_RERANK:-http://127.0.0.1:8004}
DOCUMENT_TOOLS=${POLDER_SMOKE_DOCUMENT_TOOLS:-http://127.0.0.1:8007}
FILESYSTEM=${POLDER_SMOKE_FILESYSTEM:-http://127.0.0.1:7777}
CONFLUENCE=${POLDER_SMOKE_CONFLUENCE:-http://127.0.0.1:8888}
JIRA=${POLDER_SMOKE_JIRA:-http://127.0.0.1:9999}
BUDGET_S=${POLDER_SMOKE_BUDGET_S:-180}

QUESTION='{"question":"What does this collection describe, in short?"}'

red()   { printf '\033[31m%s\033[0m\n' "$*" >&2; }
green() { printf '\033[32m%s\033[0m\n' "$*"; }
info()  { printf '[smoke] %s\n' "$*"; }

fail() {
  local code=$1; shift
  red "[smoke] FAIL: $*"
  exit "$code"
}

probe_health() {
  # $1 = name, $2 = url
  local name=$1 url=$2 insecure=()
  [[ "$url" == https://127.0.0.1* ]] && insecure=(-k)
  info "checking $name ($url)"
  curl -fsS ${insecure[@]+"${insecure[@]}"} --max-time 5 "$url" >/dev/null \
    || fail 1 "$name unreachable at $url"
  green "[smoke] OK  $name"
}

ask_agent() {
  # $1 = name, $2 = base url
  local name=$1 base=$2 out n
  info "asking $name ($base/v1/ask, ${BUDGET_S}s budget)"
  out=$(curl -fsS --max-time "$BUDGET_S" -H 'Content-Type: application/json' \
              --data "$QUESTION" "$base/v1/ask" 2>&1) \
    || fail 3 "$name did not answer within ${BUDGET_S}s: $out"
  # A real answer has some substance; this filters out empty {} bodies and bare envelopes.
  n=$(printf '%s' "$out" | tr -d '[:space:]' | wc -c)
  [[ "$n" -ge 20 ]] || fail 3 "$name returned a suspiciously short response (${n} chars)"
  green "[smoke] OK  $name"
}

probe_health inference "$INFERENCE/health"
probe_health embedding "$EMBEDDING/health"
probe_health fusion "$FUSION/healthz"
probe_health rerank "$RERANK/healthz"
probe_health document-tools "$DOCUMENT_TOOLS/healthz"
probe_health api "$API/healthz"

ask_agent confluence-agent "$CONFLUENCE"

if [[ "$QUICK" == "1" ]]; then
  green "[smoke] --quick: done after the health checks and one agent"
  exit 0
fi

ask_agent jira-agent "$JIRA"
ask_agent filesystem-agent "$FILESYSTEM"

green "[smoke] all checks passed"
exit 0
