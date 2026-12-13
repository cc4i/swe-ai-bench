#!/usr/bin/env bash
set -euo pipefail

# Never trace credential materialization
set +x

CREDS_DIR="/dev/shm/swe-ai-bench-creds"
if [ ! -d /dev/shm ] && [ -n "${SWE_AI_BENCH_CREDS_DIR:-}" ]; then
  CREDS_DIR="${SWE_AI_BENCH_CREDS_DIR}"
fi

mkdir -p "$CREDS_DIR"
chmod 0700 "$CREDS_DIR"

cleanup_creds() {
  rm -rf "$CREDS_DIR" /dev/shm/swe-ai-bench-creds
}
trap cleanup_creds EXIT

DOT_GEMINI=".gemini"
mkdir -p "$CREDS_DIR/.codex" "$CREDS_DIR/$DOT_GEMINI" "$CREDS_DIR/$DOT_GEMINI/antigravity-cli"
chmod 0700 "$CREDS_DIR/.codex" "$CREDS_DIR/$DOT_GEMINI" "$CREDS_DIR/$DOT_GEMINI/antigravity-cli"

export HOME="$CREDS_DIR"
export CODEX_HOME="$CREDS_DIR/.codex"

if [ -n "${SWE_AI_BENCH_CREDENTIAL_ENVELOPE_JSON:-}" ]; then
  _mat_exports="$(python3 -m swe_ai_bench.cloud_schemas --materialize-env)"
  eval "$_mat_exports"
  unset _mat_exports
fi

if [ "${SWE_AI_BENCH_CREDENTIAL_HARNESS:-}" = "claude" ] && [ "${SWE_AI_BENCH_CREDENTIAL_MODE:-}" = "oauth-token" ]; then
  unset ANTHROPIC_API_KEY
fi
unset SWE_AI_BENCH_CREDENTIAL_ENVELOPE_JSON

if [ "$#" -eq 0 ]; then
  exit 0
fi

CHILD=""
_forward_signal() {
  if [ -n "$CHILD" ]; then
    kill -TERM "$CHILD" 2>/dev/null || true
  fi
}
trap _forward_signal TERM INT

"$@" &
CHILD=$!

rc=0
wait "$CHILD" || rc=$?
while kill -0 "$CHILD" 2>/dev/null; do
  wait "$CHILD" || rc=$?
done
exit "$rc"
