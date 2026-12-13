# Require Positive Step Schema Before Suppressing Stderr `hook_denials` in Telemetry

## Problem Context

The telemetry subsystem under `src/swe_ai_bench/` computes the `hook_denials` count for agent runs by inspecting structured agent log files (such as Codex rollout JSONL logs and Claude session JSONL logs) and falling back to scanning process `stderr` output. When a structured log already records agent execution steps, telemetry suppresses the `stderr` fallback scan for `hook_denials` to avoid double-counting structured denials or producing false positives from unrelated `stderr` lines.

Currently, the suppression check relies on an overly permissive or exclusion-based heuristic (for example, ignoring only `token_count` events or treating any non-excluded JSONL entry as proof of structured step telemetry). Real agent logs routinely emit lifecycle, session metadata, turn context, and usage accounting entries even when no execution step has occurred:

- Codex rollout JSONL files include `session_meta`, `turn_context`, and `event_msg` (`token_count`) records before any tool call or response step item is written.
- Claude session JSONL files include `system` (`subtype: "init"`) and `progress` records before any conversational or tool step entry is written.

Because these non-step metadata records can satisfy a negative filter, telemetry prematurely suppresses `stderr` fallback detection when a run only logged metadata and accounting records alongside a `stderr` hook denial. Suppression must instead require positive confirmation that the structured log contains at least one recognized execution step record.

## Requirements

1. **Positive Step Schema Gate**: Suppress `stderr`-based `hook_denials` detection only when the structured log contains at least one record that positively matches an agent execution step schema. Replace negative/exclusion-only checks with explicit positive step schema detection.
2. **Codex Rollout Step Detection**:
   - Classify `session_meta`, `turn_context`, and `event_msg` records with `payload.type` equal to `"token_count"` as non-step records that leave `stderr` `hook_denials` fallback enabled when no step records are present.
   - Classify actual execution step entries (such as `function_call_output` and equivalent structured response or tool-call step records) as positive step schema matches that enable structured `hook_denials` counting and suppress duplicate `stderr` counting.
3. **Claude Session Step Detection**:
   - Classify lifecycle and status entries such as `system` (including `subtype` equal to `"init"`) and `progress` as non-step records that do not trigger `stderr` `hook_denials` suppression on their own.
   - Classify genuine conversation and execution step entries (such as `assistant` records carrying a `message` object with `id`, `usage`, and `content`, or corresponding `user` / tool step entries) as positive step schema matches.
   - Inspect all records in the JSONL stream so leading or interleaved `system` and `progress` records do not obscure a subsequent positive step record (`assistant`).
4. **Accurate Deduplication**:
   - When a structured log contains a positive step record with a hook denial (such as a Codex `function_call_output` denial) and `stderr` also contains a denial, report `hook_denials` cleanly from the structured log (`1`) without double-counting the `stderr` occurrence.
   - When a structured log contains a positive step record with zero denials (such as a Claude session containing `system`, `progress`, and an `assistant` message record with no denials), suppress `stderr` fallback counting for `hook_denials`.
5. **Preserve Existing Telemetry Metrics**: Keep token usage extraction (`input_tokens`, `output_tokens`) and all other telemetry fields functioning unchanged across Codex rollout and Claude session logs.

## Public API & CLI Contracts

- **Telemetry Output Field**: The extracted telemetry dictionary/object produced by `src/swe_ai_bench/` preserves its existing schema, with `hook_denials` reported as a non-negative integer (`int`).
- **Codex Rollout JSONL Schema Contract**:
  - Non-step records that must not suppress `stderr` `hook_denials` detection on their own:
    - `type: "session_meta"` with `payload` metadata (`id`, `cwd`).
    - `type: "turn_context"` with `payload`.
    - `type: "event_msg"` with `payload.type: "token_count"` and `payload.info.total_token_usage` (`input_tokens`, `output_tokens`).
  - Positive step records that suppress `stderr` `hook_denials` fallback: concrete execution step records including `function_call_output` and equivalent structured tool/response step items.
- **Claude Session JSONL Schema Contract**:
  - Non-step records that must not suppress `stderr` `hook_denials` detection on their own:
    - `type: "system"` (for example with `subtype: "init"`).
    - `type: "progress"` (for example with `data`).
  - Positive step records that suppress `stderr` `hook_denials` fallback:
    - `type: "assistant"` with a `message` dictionary (containing `id`, `usage` with `input_tokens` and `output_tokens`, and `content`), as well as corresponding `user` / tool step records.
- **CLI & Version Compatibility**: Existing public module interfaces, CLI flags, subcommands, exit codes, and version strings under `src/swe_ai_bench/` remain unchanged. No new CLI flags or breaking schema changes are introduced.

## Edge Cases

- **Codex metadata-only rollout with `stderr` denial**: A rollout file containing `session_meta`, `turn_context`, and `event_msg` (`token_count`) records paired with a `stderr` hook denial must still detect and count the `stderr` denial while still extracting token usage.
- **Single-record metadata logs**: A rollout or session file containing only one non-step entry (only `session_meta`, only `turn_context`, only `token_count`, only `system`, or only `progress`) must leave `stderr` `hook_denials` detection active.
- **Codex structured denial plus `stderr` denial**: A rollout file containing a `function_call_output` denial paired with a `stderr` denial must report `hook_denials` equal to `1`.
- **Claude clean session with boilerplate prefix**: A Claude session containing `system` (`subtype: "init"`), `progress`, and an `assistant` message record (even when `message.content` is an empty list `[]`) must satisfy the positive step schema check and suppress `stderr` fallback `hook_denials`.
- **Claude metadata-only session with `stderr` denial**: A Claude session containing only `system` and `progress` records with no `assistant` or `user` step records must still detect `stderr` `hook_denials`.
- **Unrecognized future record types**: Any unknown JSONL `type` value that does not match a known positive step schema must be treated as non-step so `stderr` `hook_denials` detection is not silently disabled.
- **Empty, missing, or malformed logs**: Missing files, empty files, blank lines, and malformed JSON lines must be handled safely without raising exceptions and without satisfying the positive step schema check.

## Acceptance Criteria

- Telemetry extraction for a Codex rollout JSONL containing `session_meta`, `turn_context`, and `event_msg` (`token_count`) records plus a `stderr` hook denial reports the `stderr` denial in `hook_denials` and continues extracting `input_tokens` and `output_tokens`.
- Telemetry extraction for a Codex rollout JSONL containing a `function_call_output` hook denial plus a `stderr` denial reports `hook_denials` equal to `1`.
- Telemetry extraction for a Claude session JSONL containing `system` (`subtype: "init"`), `progress`, and an `assistant` message record recognizes the positive step schema and suppresses `stderr` fallback `hook_denials`.
- Telemetry extraction for a Claude session JSONL containing only `system` and `progress` records leaves `stderr` `hook_denials` detection enabled.
- Unrecognized non-step JSONL record types do not suppress `stderr` `hook_denials`.
- Changes remain minimal, strictly focused on production telemetry logic, and introduce zero regressions in existing token accounting or telemetry fields.

## Target Scope

- Production source code under `src/swe_ai_bench/`.
- Avoid modifying unrelated modules, documentation, lockfiles, or dependency manifests.
