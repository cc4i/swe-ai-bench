# Spec 002: Live Conversation Status & Progress Streaming

**Linked Intent**: `docs/intent/002-live-progress-streaming.md`

## 1. Overview
Enhance `swe-ai-bench` so that headless agent runs (`swe-ai-bench run`) emit real-time progress and transcript step logs to stdout, and add a `swe-ai-bench monitor` CLI command for watching active or already-running background conversations.

## 2. Requirements & Acceptance Criteria (Gherkin)

### Feature: Real-time transcript & heartbeat progress during `adapter.execute`
```gherkin
Scenario: Streaming transcript steps during adapter execution
  Given a running BaseToolAdapter.execute call with stream_progress enabled
  When a new conversation transcript step is appended under brain_dir
  Then a formatted progress line showing elapsed seconds, conversation ID prefix, step index, step type, status, and invoked tool names is printed with flush=True
  And the full stdout and stderr of the subprocess are still captured and returned in the result dict
```

### Feature: CLI `swe-ai-bench monitor` command
```gherkin
Scenario: Snapshot status of recent background conversations
  Given one or more conversation directories in $ANTIGRAVITY_BRAIN_DIR
  When the user runs `swe-ai-bench monitor --no-follow`
  Then the CLI prints a summary table of recent conversations including conversation ID, step count, last step type/status, and last tool calls
```
