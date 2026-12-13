"""Pure-stdlib E2_MEDIUM Cloud Build Finalizer entrypoint for swe-ai-bench v1.8.0."""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
import json
import os
import sys
import time
from typing import Any

from swe_ai_bench.cloud_gcs import (
    CloudApiError,
    CloudBuildClient,
    CloudGcsClient,
    GceMetadataTokenProvider,
    GitHubDispatchClient,
)
from swe_ai_bench.cloud_schemas import (
    FinalizerManifest,
    LeaderboardEntry,
    LeaderboardSnapshot,
    SchemaValidationError,
    ShardManifest,
    ShardStatus,
    normalize_bucket_name,
    scrub_harness_image,
    validate_sweep_id,
)
from swe_ai_bench.models import BenchmarkRunRecord, normalize_canonical_harness
from swe_ai_bench.report import _percentile_r7


TERMINAL_BUILD_STATUSES: frozenset[str] = frozenset(
    {"SUCCESS", "FAILURE", "INTERNAL_ERROR", "TIMEOUT", "CANCELLED", "EXPIRED"}
)
GH_DISPATCH_TOKEN_ENV = "SWE_AI_BENCH_GH_DISPATCH_TOKEN"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _validate_gcs_prefix(raw_prefix: str) -> str:
    cleaned = raw_prefix.strip().strip("/")
    if not cleaned or "\x00" in cleaned:
        raise SchemaValidationError("prefix must be a non-empty GCS path")
    if any(seg in ("", ".", "..") for seg in cleaned.split("/")):
        raise SchemaValidationError("prefix contains invalid path segments")
    return cleaned


def _join_gcs_path(prefix: str, rel_path: str) -> str:
    clean_prefix = _validate_gcs_prefix(prefix)
    clean_rel = rel_path.strip().lstrip("/")
    if not clean_rel or "\x00" in clean_rel:
        raise SchemaValidationError("GCS relative path must not be empty")
    if any(seg in ("", ".", "..") for seg in clean_rel.split("/")):
        raise SchemaValidationError(f"GCS relative path contains invalid segments: {rel_path!r}")
    if clean_rel == clean_prefix or clean_rel.startswith(f"{clean_prefix}/"):
        return clean_rel
    return f"{clean_prefix}/{clean_rel}"


def _redact_secret(text: str, secret: str) -> str:
    if secret and secret in text:
        return text.replace(secret, "***")
    return text


def _infer_language(
    *,
    shard_manifest: ShardManifest | None,
    rec: BenchmarkRunRecord,
    manifest: FinalizerManifest,
) -> str:
    if shard_manifest is not None and shard_manifest.language in ("python", "go"):
        return shard_manifest.language
    available_langs = [s.language for s in manifest.suites]
    if len(set(available_langs)) == 1:
        return available_langs[0]
    hint = f"{rec.meta.task} {rec.meta.config_id}".lower()
    if "python" in hint or hint.startswith("py-") or hint.startswith("py_"):
        return "python"
    if "go" in hint:
        return "go"
    return available_langs[0] if available_langs else "python"


def _infer_transport(
    *,
    shard_manifest: ShardManifest | None,
    config_id: str,
) -> str:
    if shard_manifest is not None:
        if shard_manifest.litellm_config_rel:
            return "litellm"
        raw_env = shard_manifest.matrix_entry.get("env")
        if isinstance(raw_env, dict) and "ANTHROPIC_BASE_URL" in raw_env:
            return "litellm"
    if "litellm" in config_id.lower():
        return "litellm"
    return "native"


def _poll_until_terminal(
    *,
    manifest: FinalizerManifest,
    bucket: str,
    prefix: str,
    gcs_client: Any,
    cloud_build_client: Any,
    monotonic_fn: Callable[[], float],
    sleep_fn: Callable[[float], None],
) -> dict[str, ShardStatus]:
    terminal_builds: dict[str, str] = {}
    shard_statuses: dict[str, ShardStatus] = {}
    deadline = monotonic_fn() + float(manifest.poll_timeout_s)

    while True:
        for build_id in manifest.worker_build_ids:
            if build_id in terminal_builds:
                continue
            build_obj = cloud_build_client.get_build(
                manifest.cloud_project,
                build_id,
                region=manifest.cloud_region,
            )
            status_str = str(build_obj.get("status", "")).strip().upper()
            if status_str in TERMINAL_BUILD_STATUSES:
                terminal_builds[build_id] = status_str

        for shard_id in manifest.shard_ids:
            try:
                raw_status = gcs_client.download_json(
                    bucket,
                    _join_gcs_path(prefix, f"status/{shard_id}.json"),
                )
                shard_statuses[shard_id] = ShardStatus.from_dict(raw_status)
            except CloudApiError as exc:
                if exc.status_code == 404:
                    continue
                raise
            except SchemaValidationError:
                continue

        if len(terminal_builds) == len(manifest.worker_build_ids):
            return shard_statuses

        now = monotonic_fn()
        if now >= deadline:
            pending = [b for b in manifest.worker_build_ids if b not in terminal_builds]
            raise TimeoutError(
                f"Timed out after {manifest.poll_timeout_s}s waiting for worker builds: {pending}"
            )
        remaining = max(0.0, deadline - now)
        sleep_fn(min(float(manifest.poll_interval_s), remaining))


def run_finalizer(
    *,
    bucket: str,
    prefix: str,
    sweep_id: str,
    gcs_client: Any | None = None,
    cloud_build_client: Any | None = None,
    github_dispatch_client: Any | None = None,
    env: Mapping[str, str] | None = None,
    monotonic_fn: Callable[[], float] = time.monotonic,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> int:
    """Poll worker shards to completion, aggregate LeaderboardSnapshot, upload, and dispatch GitHub."""
    norm_bucket = normalize_bucket_name(bucket)
    norm_prefix = _validate_gcs_prefix(prefix)
    norm_sweep_id = validate_sweep_id(sweep_id)

    active_env = dict(os.environ)
    if env is not None:
        active_env.update(env)
    dispatch_token = active_env.get(GH_DISPATCH_TOKEN_ENV, "").strip()

    token_provider = GceMetadataTokenProvider()
    gcs = gcs_client if gcs_client is not None else CloudGcsClient(token_provider=token_provider)
    cb = cloud_build_client if cloud_build_client is not None else CloudBuildClient(token_provider=token_provider)
    gh = github_dispatch_client if github_dispatch_client is not None else GitHubDispatchClient()

    try:
        raw_manifest = gcs.download_json(
            norm_bucket,
            _join_gcs_path(norm_prefix, "inputs/finalizer.json"),
        )
        manifest = FinalizerManifest.from_dict(raw_manifest)
        if manifest.sweep_id != norm_sweep_id:
            raise SchemaValidationError("FinalizerManifest.sweep_id mismatch with --sweep-id")

        shard_statuses = _poll_until_terminal(
            manifest=manifest,
            bucket=norm_bucket,
            prefix=norm_prefix,
            gcs_client=gcs,
            cloud_build_client=cb,
            monotonic_fn=monotonic_fn,
            sleep_fn=sleep_fn,
        )

        shard_manifests: dict[str, ShardManifest] = {}
        for shard_id in manifest.shard_ids:
            try:
                raw_sm = gcs.download_json(
                    norm_bucket,
                    _join_gcs_path(norm_prefix, f"inputs/shards/{shard_id}.json"),
                )
                shard_manifests[shard_id] = ShardManifest.from_dict(raw_sm)
            except CloudApiError as exc:
                if exc.status_code == 404:
                    continue
                raise

        dedup_records: dict[tuple[str, str, str, int], tuple[str, BenchmarkRunRecord, str]] = {}
        for shard_id in manifest.shard_ids:
            try:
                raw_bytes = gcs.download_bytes(
                    norm_bucket,
                    _join_gcs_path(norm_prefix, f"results/{shard_id}.jsonl"),
                )
            except CloudApiError as exc:
                if exc.status_code == 404:
                    continue
                raise
            for line in raw_bytes.decode("utf-8").splitlines():
                if not line.strip():
                    continue
                rec = BenchmarkRunRecord.from_dict(json.loads(line))
                lang = _infer_language(
                    shard_manifest=shard_manifests.get(shard_id),
                    rec=rec,
                    manifest=manifest,
                )
                slot = (lang, rec.meta.task, rec.meta.config_id, rec.meta.trial_index)
                dedup_records[slot] = (lang, rec, shard_id)

        if not dedup_records:
            raise RuntimeError("No valid shard results found across any worker shard")

        grouped: dict[tuple[str, str], list[tuple[BenchmarkRunRecord, str]]] = defaultdict(list)
        for lang, rec, shard_id in dedup_records.values():
            grouped[(lang, rec.meta.config_id)].append((rec, shard_id))

        entries: list[LeaderboardEntry] = []
        harness_versions: dict[str, str] = {}

        for (lang, config_id), items in sorted(grouped.items()):
            runs = [rec for rec, _ in items]
            shard_ids_for_group = [sid for _, sid in items]
            first = runs[0]
            first_sm = next(
                (shard_manifests[sid] for sid in shard_ids_for_group if sid in shard_manifests),
                None,
            )
            first_status = next(
                (shard_statuses[sid] for sid in shard_ids_for_group if sid in shard_statuses),
                None,
            )

            harness = normalize_canonical_harness(first.meta.tool)
            transport = _infer_transport(shard_manifest=first_sm, config_id=config_id)

            raw_version = next(
                (r.meta.harness_version for r in runs if r.meta.harness_version),
                None,
            ) or (first_status.harness_version if first_status else None) or "unknown"
            clean_version = str(raw_version).strip()[:64] or "unknown"
            harness_versions.setdefault(harness, clean_version)

            raw_image = (
                next((r.meta.harness_image for r in runs if r.meta.harness_image), None)
                or (first_sm.harness_image if first_sm else None)
                or (first_status.harness_image if first_status else None)
                or ""
            )
            scrubbed_image = scrub_harness_image(raw_image, harness=harness)

            tasks_total = len(runs)
            tasks_passed = sum(1 for r in runs if r.correctness.pass_at_1)
            pass_at_1 = round((tasks_passed / float(tasks_total)) * 100.0, 1)
            total_cost = sum(float(r.economics.estimated_cost_usd) for r in runs)
            avg_cost_usd = round(total_cost / float(tasks_total), 4)
            cprt_usd = round(total_cost / float(tasks_passed), 4) if tasks_passed > 0 else None
            avg_turns = round(
                sum(float(r.efficiency.total_turns) for r in runs) / float(tasks_total), 1
            )
            median_latency_s = _percentile_r7(
                [float(r.economics.wall_clock_seconds) for r in runs], 50.0
            )
            reason_counts = Counter(r.correctness.failure_reason for r in runs)
            failure_counts = {k: int(v) for k, v in sorted(reason_counts.items()) if v > 0}

            entries.append(
                LeaderboardEntry(
                    language=lang,
                    harness=harness,
                    harness_transport=transport,
                    model=first.meta.model,
                    config_id=config_id,
                    harness_version=clean_version,
                    harness_image=scrubbed_image,
                    tasks_passed=tasks_passed,
                    tasks_total=tasks_total,
                    pass_at_1=pass_at_1,
                    avg_cost_usd=avg_cost_usd,
                    cprt_usd=cprt_usd,
                    avg_turns=avg_turns,
                    median_latency_s=median_latency_s,
                    failure_counts=failure_counts,
                )
            )

        snapshot = LeaderboardSnapshot(
            schema_version="1",
            sweep_id=manifest.sweep_id,
            created_at=_utc_now_iso(),
            trigger_reason=manifest.trigger_reason,
            swe_ai_bench_version=manifest.swe_ai_bench_version,
            harness_versions=harness_versions,
            suites=manifest.suites,
            entries=entries,
        )
        validated_snapshot = LeaderboardSnapshot.from_dict(snapshot.to_dict())
        gcs.upload_json(
            norm_bucket,
            f"leaderboard/snapshots/{manifest.sweep_id}.json",
            validated_snapshot.to_dict(),
        )

        if not dispatch_token:
            raise RuntimeError(f"Missing required {GH_DISPATCH_TOKEN_ENV} for GitHub dispatch")

        gh.post_repository_dispatch(
            repo=manifest.dispatch_repo,
            token=dispatch_token,
            event_type="leaderboard-ready",
            client_payload={"sweep_id": manifest.sweep_id},
        )
        return 0
    except Exception as exc:
        safe_msg = _redact_secret(f"{type(exc).__name__}: {exc}", dispatch_token)
        print(f"Cloud finalizer failed: {safe_msg}", file=sys.stderr)
        return 1


def _build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python3 -m swe_ai_bench.cloud_finalizer",
        description="E2_MEDIUM Cloud Build Finalizer entrypoint for swe-ai-bench.",
    )
    parser.add_argument("--bucket", required=True, help="GCS bucket name")
    parser.add_argument("--prefix", required=True, help="GCS sweep prefix (e.g. sweeps/<sweep_id>)")
    parser.add_argument("--sweep-id", required=True, help="Sweep identifier")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_cli_parser()
    args = parser.parse_args(argv)
    try:
        bucket = normalize_bucket_name(args.bucket)
        prefix = _validate_gcs_prefix(args.prefix)
        sweep_id = validate_sweep_id(args.sweep_id)
    except SchemaValidationError as exc:
        print(f"Invalid finalizer arguments: {exc}", file=sys.stderr)
        return 2

    return run_finalizer(
        bucket=bucket,
        prefix=prefix,
        sweep_id=sweep_id,
    )


if __name__ == "__main__":
    sys.exit(main())
