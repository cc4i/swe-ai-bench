# Fix Transient GCS 404 Retries in Cloud Status Polling and Warn on macOS agy Auth Bundles

## Problem Context

Two reliability and usability gaps affect cloud operations in `src/swe_ai_bench/`:

1. During `cloud status` polling, the CLI lists per-shard status JSON objects stored in Google Cloud Storage and reads each object to report sweep progress. When a remote worker overwrites a shard status object concurrently with a status poll, Google Cloud Storage object reads can fail transiently with an HTTP 404 ("not found") error. Without retry handling, a single transient 404 causes the status read to fail instead of recovering cleanly on an immediate retry.
2. When packaging credentials from the local home directory via `cloud auth-bundle` with `--from-home` for the `agy` tool on macOS (`darwin`), Antigravity stores OAuth credentials in the macOS Keychain. Because home-directory files alone do not export Keychain entries, creating an `agy` home bundle on macOS can succeed silently while producing a bundle that lacks usable credentials on remote Linux cloud workers.

## Requirements

### 1. Retry Transient GCS 404 Errors During `cloud status` Polling

- When reading individual shard status JSON objects from Google Cloud Storage during `cloud status`, inspect failed reads for transient 404 or "not found" errors reported on standard error.
- Automatically retry transient 404 read failures for a bounded number of attempts (at least one retry after the initial failure).
- Pause briefly between retry attempts by calling `sleep` through the `time` module in `swe_ai_bench.cloud`.
- When a retry succeeds and returns valid shard status JSON, parse the payload normally, render the shard status (such as `COMPLETE`) to standard output, and exit with status code `0`.
- Stop retrying once attempts are exhausted or when a read fails for a non-404 reason, preserving existing error-handling behavior.

### 2. Emit a Non-Fatal macOS Keychain Warning for `agy` Home Auth Bundles

- When `cloud auth-bundle` runs for the `agy` tool with `--from-home` on macOS (identified via `sys.platform` equal to `"darwin"` in `swe_ai_bench.cloud`), write a warning message to standard error.
- The warning text must include both `Keychain` and `GEMINI_API_KEY`, explaining that macOS keeps Antigravity authentication tokens in the system Keychain and advising users to configure `GEMINI_API_KEY` (or supply credentials compatible with remote Linux workers).
- Keep the warning non-fatal: continue building and storing the credential bundle, preserve existing handling of zero-byte `.gemini` session sentinel files, and exit with status code `0`.

## Public API & CLI Contracts

- **`cloud status` CLI command**:
  - Accepts `--sweep-id` and `--cloud-bucket` alongside its existing options.
  - Lists shard status objects for the sweep in the target bucket and reads each object via Google Cloud Storage CLI commands.
  - Recovers transparently from transient 404 read errors via bounded retries, writes the resulting sweep and shard statuses (including `COMPLETE` for finished shards) to standard output, and exits with code `0`.
- **`cloud auth-bundle` CLI command**:
  - Accepts `--from-home` when creating a bundle for the `agy` tool.
  - On macOS (`darwin`), prints a warning containing `Keychain` and `GEMINI_API_KEY` to standard error while still constructing and saving the credential bundle and exiting with code `0`.
  - Leaves the credential envelope format and zero-byte `.gemini` session sentinel handling unchanged.
- **Module behavior in `swe_ai_bench.cloud`**:
  - Platform checks read `sys.platform` on the module's `sys` reference.
  - Retry pauses invoke `time.sleep` on the module's `time` reference.
  - Warning output is directed exclusively to standard error (`stderr`), and status reporting remains on standard output (`stdout`).

## Edge Cases

- **Transient 404 resolved on the next attempt**: The first read of a listed status object fails with a non-zero exit status and a 404 / "not found" error on standard error; the second attempt succeeds with valid JSON, and `cloud status` prints the shard state and exits with code `0`.
- **Persistent 404 across all attempts**: A status object that remains missing on every retry stops after the retry limit is reached instead of looping indefinitely.
- **Non-404 read failures**: Errors such as permission denials, invalid credentials, or corrupted payloads are distinct from transient 404 errors and must follow existing failure handling.
- **Non-macOS hosts and non-`agy` tools**: Running `cloud auth-bundle --from-home` on Linux or for tools other than `agy` must not emit the macOS Keychain warning.
- **Zero-byte sentinel file on macOS**: When an empty (0-byte) `.gemini` session sentinel file is present on macOS, the Keychain warning is written to standard error and the zero-byte sentinel file is still archived and materialized properly in the credential bundle.
- **Stream isolation**: Emitting the macOS warning on standard error keeps standard output unpolluted for callers parsing command output.

## Acceptance Criteria

- Invoking `cloud status --sweep-id <sweep-id> --cloud-bucket <bucket>` when an initial GCS status object read fails with a 404 / "not found" error and the retry succeeds performs the retry with a `time.sleep` pause, outputs the shard status (including `COMPLETE`) on standard output, and exits with status code `0`.
- Transient 404 retries are capped at a finite attempt count so persistent missing objects terminate predictably.
- Invoking `cloud auth-bundle` for `agy` with `--from-home` when `sys.platform` is `"darwin"` writes a warning to standard error containing both `Keychain` and `GEMINI_API_KEY`, still uploads the credential bundle with zero-byte `.gemini` sentinel support intact, and exits with status code `0`.
- Non-macOS runs and bundles for other tools do not emit the macOS Keychain warning.
- All edits remain minimal and confined to production code in `src/swe_ai_bench/`, leaving unrelated documentation, lockfiles, and dependency manifests untouched.

## Target Scope

- `src/swe_ai_bench/` (cloud status polling and credential bundling logic in `src/swe_ai_bench/cloud.py`)
- Production source files only; exclude unrelated documentation, lockfiles, and dependency manifests.
