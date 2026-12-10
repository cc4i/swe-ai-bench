# Intent 002: Live Conversation Status & Progress Streaming

## Problem Statement
When running `swe-ai-bench run`, each `(Tool x Model x Task)` matrix entry executes in a headless subprocess (`subprocess.run(..., capture_output=True)`) inside an isolated temporary Git worktree. Because `capture_output=True` buffers stdout/stderr until exit and the temporary worktree is hidden from the Antigravity workspace sidebar, users see no output for minutes and cannot tell what step or tool call the background conversation is currently executing.

## Desired Outcome
1. **Real-Time Step & Heartbeat Streaming in `swe-ai-bench run`**:
   - Stream live step updates (conversation ID, step index, step type, status, and tool calls) from `$ANTIGRAVITY_BRAIN_DIR/<conv-id>/.system_generated/logs/transcript.jsonl` as well as incremental subprocess output and periodic heartbeats while `adapter.execute()` is running.
2. **Dedicated `swe-ai-bench monitor` CLI Subcommand**:
   - Provide `swe-ai-bench monitor` to inspect recent/active background benchmark conversations and optionally follow (`--follow` / `-f`) the latest conversation transcript in real time.
