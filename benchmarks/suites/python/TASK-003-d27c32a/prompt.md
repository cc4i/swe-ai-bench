# Pass Keyword `token_provider` in Cloud Worker/Finalizer and Reconcile Failed Builds in `cloud status`

## Problem Context

Two defects affect cloud sweep execution and status monitoring in `src/swe_ai_bench/`:

1. **Positional `token_provider` instantiation error in worker and finalizer**: When `swe_ai_bench.cloud_worker.run_worker` is called with `gcs_client=None`, or when `swe_ai_bench.cloud_finalizer.run_finalizer` is called with `gcs_client=None` or `cloud_build_client=None`, default instances of `CloudGcsClient` and `CloudBuildClient` are constructed with a `GceMetadataTokenProvider` passed positionally. Because `CloudGcsClient` and `CloudBuildClient` require `token_provider` as a keyword argument, default client creation raises a `TypeError` before manifest retrieval can run.
2. **Stale `QUEUED` shard status hangs `cloud status --follow`**: When a Google Cloud Build shard job fails or times out before the worker writes a terminal state to Google Cloud Storage (GCS), the shard status JSON object in GCS remains in a non-terminal state such as `QUEUED` (with `tasks_completed: 0` and `tasks_passed: 0`). Without reconciling the GCS shard status against the authoritative Cloud Build job status from `gcloud builds describe`, `cloud status --follow` keeps sleeping and polling indefinitely instead of reporting the failure and exiting with code `1`.

## Requirements

1. **Keyword `token_provider` in `cloud_worker.run_worker`**:
   - When `gcs_client` is `None`, construct `GceMetadataTokenProvider` and instantiate `CloudGcsClient(token_provider=...)` using the `token_provider` keyword argument.
   - Proceed directly to manifest download via `CloudGcsClient.download_json`. When `CloudGcsClient.download_json` raises `CloudApiError` (such as a `404` missing manifest), return exit code `1`.

2. **Keyword `token_provider` in `cloud_finalizer.run_finalizer`**:
   - When `gcs_client` is `None`, instantiate `CloudGcsClient(token_provider=...)` using a `GceMetadataTokenProvider` passed by keyword.
   - When `cloud_build_client` is `None`, instantiate `CloudBuildClient(token_provider=...)` using a `GceMetadataTokenProvider` passed by keyword.
   - Instantiate omitted default clients cleanly before manifest download runs so neither client raises `TypeError`. When `CloudGcsClient.download_json` raises `CloudApiError`, return exit code `1`.

3. **Reconcile non-terminal GCS shard status against Cloud Build status in `cloud status`**:
   - For shard status objects discovered in GCS (`gs://<bucket>/sweeps/<sweep_id>/status/*.json` via `gcloud storage ls` and `gcloud storage cat`), query the associated Cloud Build job via `gcloud builds describe` using the configured `--cloud-project` whenever the GCS shard state is non-terminal (such as `QUEUED` or `RUNNING`).
   - Reconcile terminal unsuccessful Cloud Build statuses into terminal shard states:
     - Cloud Build status `FAILURE` maps to shard state `FAILED`.
     - Cloud Build status `TIMEOUT` maps to shard state `TIMEOUT`.
     - Other terminal Cloud Build error or cancellation statuses (`INTERNAL_ERROR`, `CANCELLED`, `EXPIRED`) map to a terminal failure or cancellation shard state so the shard is treated as finished.
   - Display the reconciled terminal shard state (`FAILED`, `TIMEOUT`, and other terminal states) in the `cloud status` standard output.

4. **Immediate termination and non-zero exit code in `cloud status --follow`**:
   - Determine whether all shards are terminal using the reconciled shard states.
   - When all shards are terminal after reconciliation on the current poll pass, exit the `--follow` loop immediately without sleeping (`time.sleep` must not be called once every shard has reached a terminal state).
   - Return exit code `1` when one or more shards end in a failed or timed-out state (`FAILED`, `TIMEOUT`, or another terminal unsuccessful state). Return exit code `0` when all shards finish in `COMPLETE`.

## Public API & CLI Contracts

### Python Modules and Symbols

- `swe_ai_bench.cloud_gcs.GceMetadataTokenProvider`: Metadata-server OAuth token provider exposing `get_token()`.
- `swe_ai_bench.cloud_gcs.CloudGcsClient`: GCS REST client instantiated with keyword argument `token_provider=...`; exposes `download_json(...)`.
- `swe_ai_bench.cloud_gcs.CloudBuildClient`: Cloud Build REST client instantiated with keyword argument `token_provider=...`; exposes `get_build(...)`.
- `swe_ai_bench.cloud_gcs.CloudApiError`: Exception raised on cloud API errors (carrying attributes including `status_code`).
- `swe_ai_bench.cloud_worker.run_worker(bucket, prefix, sweep_id, shard_id, ..., gcs_client=None, work_dir=...) -> int`: Worker entry point that creates a default `CloudGcsClient(token_provider=...)` when `gcs_client=None` and returns an integer exit code (`1` on `CloudApiError` during manifest fetch).
- `swe_ai_bench.cloud_finalizer.run_finalizer(bucket, prefix, sweep_id, ..., gcs_client=None, cloud_build_client=None, ...) -> int`: Finalizer entry point that creates default `CloudGcsClient(token_provider=...)` and `CloudBuildClient(token_provider=...)` instances when omitted and returns an integer exit code (`1` on `CloudApiError` during manifest fetch).
- `swe_ai_bench.cloud`: Cloud controller module implementing `cloud status` polling, Cloud Build reconciliation, and status output formatting.

### CLI Subcommand and Flags

- Command: `cloud status`
- `--sweep-id`: Target sweep identifier (for example, `sweep_20261213_01`).
- `--cloud-bucket`: GCS bucket storing sweep status objects under `sweeps/<sweep_id>/status/`.
- `--cloud-project`: GCP project ID used to inspect Cloud Build jobs via `gcloud builds describe`.
- `--follow`: Poll until all shards reach terminal states, print updated status output, and exit with `0` on all-`COMPLETE` or `1` when any shard fails or times out.

### Observable Output Phrases and Exit Codes

| GCS Shard State | Cloud Build `status` | Reconciled Output State (`stdout`) | `cloud status --follow` Exit Code |
| --- | --- | --- | --- |
| `QUEUED` | `FAILURE` | `FAILED` | `1` |
| `QUEUED` | `TIMEOUT` | `TIMEOUT` | `1` |
| `COMPLETE` | `SUCCESS` | `COMPLETE` | `0` |

## Edge Cases

- **Independent optional client defaults in `run_finalizer`**: Passing a custom `gcs_client` with `cloud_build_client=None`, or a custom `cloud_build_client` with `gcs_client=None`, instantiates only the omitted client using keyword `token_provider=...` and preserves the caller-supplied client unchanged.
- **Manifest missing on default-client startup**: If `CloudGcsClient.download_json` raises `CloudApiError(..., status_code=404)` immediately after default client instantiation, both `run_worker` and `run_finalizer` return `1` cleanly without uncaught `TypeError` exceptions.
- **First-pass terminal reconciliation under `--follow`**: If every shard in GCS is `QUEUED` while its corresponding Cloud Build job is already `FAILURE` or `TIMEOUT` on the initial check, `cloud status --follow` reconciles all shards on that pass and exits with `1` without calling `time.sleep`.
- **Active Cloud Build jobs remain pollable**: When `gcloud builds describe` reports a non-terminal build status (such as `QUEUED`, `PENDING`, or `WORKING`), the shard remains non-terminal and `--follow` continues polling normally.
- **Mixed shard outcomes**: When a sweep contains both `COMPLETE` shards and shards reconciled to `FAILED` or `TIMEOUT`, `--follow` waits only while non-terminal shards remain and exits with `1` once all shards are terminal.
- **Already-terminal GCS shard state**: When a shard's GCS status JSON already reports a terminal state (`COMPLETE`, `FAILED`, `TIMEOUT`), reconciliation retains that terminal state and preserves existing build-log reporting behavior.
- **Missing build ID or transient describe failure**: If a shard status payload omits a Cloud Build ID or `gcloud builds describe` fails to return valid build JSON, `cloud status` handles the missing data gracefully without crashing.

## Acceptance Criteria

1. Invoking `swe_ai_bench.cloud_worker.run_worker` with `gcs_client=None` constructs `CloudGcsClient` via keyword `token_provider=...` without raising `TypeError`, calls `CloudGcsClient.download_json` once, and returns `1` when manifest download raises `CloudApiError`.
2. Invoking `swe_ai_bench.cloud_finalizer.run_finalizer` with `gcs_client=None` and `cloud_build_client=None` constructs both `CloudGcsClient` and `CloudBuildClient` via keyword `token_provider=...` without raising `TypeError`, calls `CloudGcsClient.download_json` once, and returns `1` when manifest download raises `CloudApiError`.
3. Invoking `cloud status --sweep-id <id> --cloud-bucket <bucket> --cloud-project <project> --follow` when GCS reports shard state `QUEUED` and `gcloud builds describe` returns `{"status": "FAILURE"}` prints `FAILED` to `stdout`, returns exit code `1`, and exits without sleeping for another polling cycle.
4. Invoking `cloud status --sweep-id <id> --cloud-bucket <bucket> --cloud-project <project> --follow` when GCS reports shard state `QUEUED` and `gcloud builds describe` returns `{"status": "TIMEOUT"}` prints `TIMEOUT` to `stdout`, returns exit code `1`, and exits without sleeping for another polling cycle.
5. Existing `cloud status` output for `COMPLETE` shards (including build log lines and exit code `0`) continues to pass unchanged.
6. Changes remain minimal and restricted to production code in the target scope, leaving unrelated documentation, lockfiles, and dependency manifests untouched.

## Target Scope

- `src/swe_ai_bench/` (specifically the cloud worker, cloud finalizer, and cloud status controller modules under `src/swe_ai_bench/`).
- Out of scope: unrelated documentation, dependency manifests, lockfiles, and non-cloud benchmark modules.
