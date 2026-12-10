# Plan 002: Live Conversation Status & Progress Streaming

**Linked Spec**: `docs/specs/002-live-progress-streaming.md`

## Execution Group 1: Transcript Monitor & Streaming Adapter (`src/swe_ai_bench/adapters.py` & `src/swe_ai_bench/cli.py`)
- [x] 1.1 Write unit tests in `tests/test_runner_and_report.py` testing:
  - `format_transcript_step_line()` and `summarize_brain_conversations()`
  - `BaseToolAdapter.execute()` with `Popen` + live transcript monitoring & stdout/stderr capture
  - `swe-ai-bench monitor --no-follow` CLI subcommand
- [x] 1.2 Implement `TranscriptMonitor` and non-blocking `Popen` execution in `src/swe_ai_bench/adapters.py`.
- [x] 1.3 Add `monitor` subcommand in `src/swe_ai_bench/cli.py`.
- [x] 1.4 Run `make verify` to ensure all unit tests and linters pass.
