"""Pure-stdlib Cloud Build worker entrypoint for swe-ai-bench v1.8.0."""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping
from dataclasses import fields, replace
from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
import platform
import secrets
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from typing import Any
import urllib.error
import urllib.request

from swe_ai_bench.cloud_gcs import CloudGcsClient, GceMetadataTokenProvider
from swe_ai_bench.cloud_schemas import (
    SchemaValidationError,
    ShardManifest,
    ShardStatus,
    normalize_bucket_name,
    validate_shard_id,
    validate_sweep_id,
)
from swe_ai_bench.miner import TaskLoader
from swe_ai_bench.models import BenchmarkRunRecord, MatrixEntry, TaskSpec, normalize_canonical_harness
from swe_ai_bench.report import _atomic_write_text
from swe_ai_bench.runner import BenchmarkOrchestrator, _make_safe_run_id
from swe_ai_bench.sandbox import SANDBOX_ISOLATION_MODES


DEFAULT_LITELLM_BIN = "/opt/litellm-venv/bin/litellm"
DEFAULT_LITELLM_CONFIG = Path("/etc/swe-ai-bench/litellm-models.yaml")
LITELLM_HOST = "127.0.0.1"
LITELLM_PORT = "4000"
LITELLM_BASE_URL = f"http://{LITELLM_HOST}:{LITELLM_PORT}"
LITELLM_HEALTH_URL = f"{LITELLM_BASE_URL}/health/liveliness"
LITELLM_READY_TIMEOUT_S = 30.0
_ARTIFACT_FILES: tuple[str, ...] = (
    "agent.patch",
    "verify.log",
    "stdout.log",
    "stderr.log",
    "transcript.jsonl",
)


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


def _is_under_dev_shm(path_str: str) -> bool:
    norm = os.path.normpath(path_str.strip())
    return norm == "/dev/shm" or norm.startswith("/dev/shm/")


def _resolve_non_shm_cache_paths(env_map: Mapping[str, str], work_dir: Path) -> dict[str, Path]:
    """Resolve GOMODCACHE, CARGO_HOME, MISE_DATA_DIR, and UV_CACHE_DIR outside /dev/shm."""
    mapping = {
        "GOMODCACHE": "go-mod",
        "CARGO_HOME": "cargo",
        "MISE_DATA_DIR": "mise",
        "UV_CACHE_DIR": "uv",
    }
    bench_cache = Path("/home/bench/.cache")
    bench_writable = bench_cache.is_dir() and os.access(bench_cache, os.W_OK)
    fallback_base = bench_cache if bench_writable else (work_dir / ".cache")
    if _is_under_dev_shm(str(fallback_base)):
        fallback_base = Path(tempfile.gettempdir()) / "swe-ai-bench-cache"

    resolved: dict[str, Path] = {}
    for env_key, subdir in mapping.items():
        raw_val = (env_map.get(env_key) or os.environ.get(env_key) or "").strip()
        if raw_val and not _is_under_dev_shm(raw_val):
            target = Path(raw_val)
        else:
            target = fallback_base / subdir
        target.mkdir(parents=True, exist_ok=True)
        resolved[env_key] = target
    return resolved


def _extract_tar_gz_safe(archive_path: Path, dest_dir: Path) -> None:
    dest_dir.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive_path, "r:gz") as tf:
        tf.extractall(dest_dir, filter="data")


def _tar_gz_directory(src_dir: Path, archive_path: Path, *, arc_prefix: str = "") -> bool:
    if not src_dir.is_dir():
        return False
    entries = list(src_dir.iterdir())
    if not entries:
        return False
    archive_path.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive_path, "w:gz") as tf:
        if arc_prefix:
            tf.add(src_dir, arcname=arc_prefix)
        else:
            for item in sorted(entries):
                tf.add(item, arcname=item.name)
    return archive_path.is_file() and archive_path.stat().st_size > 0


def _clean_git_env(base_env: Mapping[str, str] | None = None) -> dict[str, str]:
    env = dict(base_env if base_env is not None else os.environ)
    for k in (
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_COMMON_DIR",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    ):
        env.pop(k, None)
    return env


def _prepare_repo_from_bundle(bundle_path: Path, repo_dir: Path, task_commits: list[str]) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    git_env = _clean_git_env()
    subprocess.run(["git", "init", str(repo_dir)], env=git_env, check=True, capture_output=True, text=True)
    subprocess.run(
        ["git", "-C", str(repo_dir), "bundle", "verify", str(bundle_path)],
        env=git_env,
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "-C", str(repo_dir), "fetch", str(bundle_path), "refs/*:refs/*"],
        env=git_env,
        check=True,
        capture_output=True,
        text=True,
    )
    for sha in dict.fromkeys(task_commits):
        subprocess.run(
            ["git", "-C", str(repo_dir), "rev-parse", "--verify", "--end-of-options", f"{sha}^{{commit}}"],
            env=git_env,
            check=True,
            capture_output=True,
            text=True,
        )


def _checkout_unmodified_commit(repo_dir: Path, commit_sha: str, checkout_dir: Path) -> None:
    if checkout_dir.exists():
        shutil.rmtree(checkout_dir, ignore_errors=True)
    checkout_dir.mkdir(parents=True, exist_ok=True)
    git_env = _clean_git_env()
    git_dir = subprocess.run(
        ["git", "-C", str(repo_dir), "rev-parse", "--absolute-git-dir"],
        env=git_env,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    idx_file = checkout_dir.parent / f".hydrate_{commit_sha[:12]}.index"
    export_env = dict(git_env)
    export_env["GIT_DIR"] = git_dir
    export_env["GIT_WORK_TREE"] = str(checkout_dir)
    export_env["GIT_INDEX_FILE"] = str(idx_file)
    try:
        subprocess.run(
            ["git", "-c", "core.autocrlf=false", "read-tree", commit_sha],
            cwd=checkout_dir,
            env=export_env,
            check=True,
            capture_output=True,
            text=True,
        )
        subprocess.run(
            ["git", "-c", "core.autocrlf=false", "checkout-index", "-a", "-f"],
            cwd=checkout_dir,
            env=export_env,
            check=True,
            capture_output=True,
            text=True,
        )
    finally:
        idx_file.unlink(missing_ok=True)


def _hydrate_single_stack(
    *,
    stack: str,
    arch: str,
    lock_sha: str,
    bucket: str,
    gcs_client: Any,
    restore_root: Path,
    checkout_dir: Path,
    build_cmd: list[str],
    source_dir_to_archive: Path,
    arc_prefix: str,
    cmd_env: dict[str, str],
    work_dir: Path,
    cache_runner_fn: Callable[..., subprocess.CompletedProcess[str]],
) -> None:
    cache_obj = f"caches/deps/{stack}-{arch}-{lock_sha}.tar.gz"
    dl_archive = work_dir / "cache_tmp" / f"{stack}-{lock_sha[:12]}.tar.gz"
    dl_archive.parent.mkdir(parents=True, exist_ok=True)
    try:
        if gcs_client.object_exists(bucket, cache_obj):
            gcs_client.download_file(bucket, cache_obj, dl_archive)
            _extract_tar_gz_safe(dl_archive, restore_root)
            return
    except Exception:
        return
    finally:
        dl_archive.unlink(missing_ok=True)

    try:
        res = cache_runner_fn(
            build_cmd,
            cwd=str(checkout_dir),
            env=cmd_env,
            check=False,
            capture_output=True,
            text=True,
            timeout=600,
        )
    except (OSError, subprocess.SubprocessError):
        return
    if getattr(res, "returncode", 1) != 0:
        return

    up_archive = work_dir / "cache_tmp" / f"{stack}-{lock_sha[:12]}-up.tar.gz"
    try:
        if _tar_gz_directory(source_dir_to_archive, up_archive, arc_prefix=arc_prefix):
            gcs_client.upload_file(bucket, cache_obj, up_archive, content_type="application/gzip")
    except Exception:
        pass
    finally:
        up_archive.unlink(missing_ok=True)


def _hydrate_pre_agent_caches(
    *,
    bucket: str,
    repo_dir: Path,
    tasks: list[TaskSpec],
    gcs_client: Any,
    cache_paths: dict[str, Path],
    work_dir: Path,
    base_env: Mapping[str, str],
    cache_runner_fn: Callable[..., subprocess.CompletedProcess[str]],
) -> None:
    """Restore or build/upload lockfile-hashed dep & mise caches strictly pre-agent on unmodified base_commit."""
    arch = platform.machine().lower() or "unknown"
    cmd_env = dict(base_env)
    for k, path_val in cache_paths.items():
        cmd_env[k] = str(path_val)
    cmd_env["UV_PROJECT_ENVIRONMENT"] = str(repo_dir / ".venv")

    seen_keys: set[tuple[str, str]] = set()
    unique_commits = list(dict.fromkeys(t.base_commit for t in tasks))
    for commit_sha in unique_commits:
        checkout_dir = work_dir / "hydrate" / commit_sha[:12]
        try:
            _checkout_unmodified_commit(repo_dir, commit_sha, checkout_dir)

            # 1. python-uv (uv.lock -> repo_dir/.venv)
            uv_lock = checkout_dir / "uv.lock"
            if uv_lock.is_file():
                lock_sha = hashlib.sha256(uv_lock.read_bytes()).hexdigest()
                if ("python-uv", lock_sha) not in seen_keys:
                    seen_keys.add(("python-uv", lock_sha))
                    _hydrate_single_stack(
                        stack="python-uv",
                        arch=arch,
                        lock_sha=lock_sha,
                        bucket=bucket,
                        gcs_client=gcs_client,
                        restore_root=repo_dir,
                        checkout_dir=checkout_dir,
                        build_cmd=["uv", "sync", "--frozen"],
                        source_dir_to_archive=repo_dir / ".venv",
                        arc_prefix=".venv",
                        cmd_env=cmd_env,
                        work_dir=work_dir,
                        cache_runner_fn=cache_runner_fn,
                    )

            # 2. node-npm (package-lock.json -> node_modules)
            npm_lock = checkout_dir / "package-lock.json"
            if npm_lock.is_file():
                lock_sha = hashlib.sha256(npm_lock.read_bytes()).hexdigest()
                if ("node-npm", lock_sha) not in seen_keys:
                    seen_keys.add(("node-npm", lock_sha))
                    _hydrate_single_stack(
                        stack="node-npm",
                        arch=arch,
                        lock_sha=lock_sha,
                        bucket=bucket,
                        gcs_client=gcs_client,
                        restore_root=repo_dir,
                        checkout_dir=checkout_dir,
                        build_cmd=["npm", "ci"],
                        source_dir_to_archive=checkout_dir / "node_modules",
                        arc_prefix="node_modules",
                        cmd_env=cmd_env,
                        work_dir=work_dir,
                        cache_runner_fn=cache_runner_fn,
                    )
                    if (checkout_dir / "node_modules").is_dir() and not (repo_dir / "node_modules").exists():
                        shutil.move(str(checkout_dir / "node_modules"), str(repo_dir / "node_modules"))

            # 3. go (go.sum -> GOMODCACHE)
            go_sum = checkout_dir / "go.sum"
            if go_sum.is_file():
                lock_sha = hashlib.sha256(go_sum.read_bytes()).hexdigest()
                if ("go", lock_sha) not in seen_keys:
                    seen_keys.add(("go", lock_sha))
                    _hydrate_single_stack(
                        stack="go",
                        arch=arch,
                        lock_sha=lock_sha,
                        bucket=bucket,
                        gcs_client=gcs_client,
                        restore_root=cache_paths["GOMODCACHE"],
                        checkout_dir=checkout_dir,
                        build_cmd=["go", "mod", "download"],
                        source_dir_to_archive=cache_paths["GOMODCACHE"],
                        arc_prefix="",
                        cmd_env=cmd_env,
                        work_dir=work_dir,
                        cache_runner_fn=cache_runner_fn,
                    )

            # 4. rust-cargo (Cargo.lock -> CARGO_HOME)
            cargo_lock = checkout_dir / "Cargo.lock"
            if cargo_lock.is_file():
                lock_sha = hashlib.sha256(cargo_lock.read_bytes()).hexdigest()
                if ("rust-cargo", lock_sha) not in seen_keys:
                    seen_keys.add(("rust-cargo", lock_sha))
                    _hydrate_single_stack(
                        stack="rust-cargo",
                        arch=arch,
                        lock_sha=lock_sha,
                        bucket=bucket,
                        gcs_client=gcs_client,
                        restore_root=cache_paths["CARGO_HOME"],
                        checkout_dir=checkout_dir,
                        build_cmd=["cargo", "fetch", "--locked"],
                        source_dir_to_archive=cache_paths["CARGO_HOME"],
                        arc_prefix="",
                        cmd_env=cmd_env,
                        work_dir=work_dir,
                        cache_runner_fn=cache_runner_fn,
                    )

            # 5. mise (.mise.toml / mise.toml / .tool-versions -> MISE_DATA_DIR)
            mise_parts: list[bytes] = []
            for fname in (".mise.toml", "mise.toml", ".tool-versions"):
                fpath = checkout_dir / fname
                if fpath.is_file():
                    mise_parts.append(fname.encode("utf-8") + b"\0" + fpath.read_bytes() + b"\0")
            if mise_parts:
                lock_sha = hashlib.sha256(b"".join(mise_parts)).hexdigest()
                if ("mise", lock_sha) not in seen_keys:
                    seen_keys.add(("mise", lock_sha))
                    _hydrate_single_stack(
                        stack="mise",
                        arch=arch,
                        lock_sha=lock_sha,
                        bucket=bucket,
                        gcs_client=gcs_client,
                        restore_root=cache_paths["MISE_DATA_DIR"],
                        checkout_dir=checkout_dir,
                        build_cmd=["mise", "install"],
                        source_dir_to_archive=cache_paths["MISE_DATA_DIR"],
                        arc_prefix="",
                        cmd_env=cmd_env,
                        work_dir=work_dir,
                        cache_runner_fn=cache_runner_fn,
                    )
        finally:
            shutil.rmtree(checkout_dir, ignore_errors=True)


def _locate_tasks_dir(extracted_root: Path, expected_task_ids: list[str]) -> Path:
    candidates = [extracted_root, extracted_root / "tasks"]
    for child in sorted(extracted_root.iterdir()):
        if child.is_dir() and child not in candidates:
            candidates.append(child)
    for cand in candidates:
        if not cand.is_dir():
            continue
        loaded = TaskLoader.load_tasks(cand)
        loaded_ids = {t.task_id for t in loaded}
        if expected_task_ids and all(tid in loaded_ids for tid in expected_task_ids):
            return cand
    return extracted_root


def _build_matrix_entry(raw_entry: dict[str, Any]) -> MatrixEntry:
    allowed = {f.name for f in fields(MatrixEntry)}
    kwargs = {k: v for k, v in raw_entry.items() if k in allowed}
    if "argv" in kwargs and isinstance(kwargs["argv"], list):
        kwargs["argv"] = tuple(str(tok) for tok in kwargs["argv"])
    if "env" in kwargs and isinstance(kwargs["env"], dict):
        kwargs["env"] = {str(k): str(v) for k, v in kwargs["env"].items()}
    return MatrixEntry(**kwargs)


def _default_detect_harness_version(entry: MatrixEntry, env_map: Mapping[str, str]) -> str | None:
    exe: str | None = None
    if entry.argv:
        exe = entry.argv[0]
    elif entry.command_template:
        tokens = shlex.split(entry.command_template)
        exe = tokens[0] if tokens else None
    else:
        canonical = normalize_canonical_harness(entry.tool)
        if canonical in ("claude", "codex", "agy"):
            exe = canonical
    if not exe:
        return None
    try:
        res = subprocess.run(
            [exe, "--version"],
            env=dict(env_map),
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if res.returncode != 0:
        return None
    combined = (res.stdout or "") + "\n" + (res.stderr or "")
    for line in combined.splitlines():
        cleaned = line.strip()
        if cleaned:
            return cleaned[:128]
    return None


def _default_health_check(url: str, timeout: float = 2.0) -> bool:
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return 200 <= int(getattr(resp, "status", 200)) < 300
    except (urllib.error.URLError, TimeoutError, OSError):
        return False


def _stop_process(proc: Any) -> None:
    if proc is None:
        return
    try:
        if proc.poll() is not None:
            return
    except Exception:
        pass
    try:
        proc.terminate()
    except Exception:
        return
    try:
        proc.wait(timeout=5)
    except Exception:
        try:
            proc.kill()
            proc.wait(timeout=2)
        except Exception:
            pass


def _enrich_record(
    rec: BenchmarkRunRecord,
    *,
    cloud_build_id: str | None,
    cloud_machine_type: str,
    harness_image: str,
    harness_version: str | None,
) -> BenchmarkRunRecord:
    return replace(
        rec,
        meta=replace(
            rec.meta,
            execution_backend="cloud-build",
            cloud_build_id=cloud_build_id,
            cloud_machine_type=cloud_machine_type,
            harness_image=harness_image,
            harness_version=harness_version,
        ),
    )


def _upload_status(
    *,
    gcs_client: Any,
    bucket: str,
    prefix: str,
    manifest: ShardManifest,
    cloud_build_id: str | None,
    state: str,
    tasks_total: int,
    tasks_completed: int,
    tasks_passed: int,
    harness_version: str | None,
    error: str | None = None,
) -> None:
    status = ShardStatus(
        sweep_id=manifest.sweep_id,
        shard_id=manifest.shard_id,
        config_id=manifest.config_id,
        harness=manifest.harness,
        cloud_build_id=cloud_build_id,
        state=state,
        tasks_total=max(1, tasks_total),
        tasks_completed=max(0, tasks_completed),
        tasks_passed=max(0, tasks_passed),
        harness_image=manifest.harness_image,
        harness_version=harness_version,
        updated_at=_utc_now_iso(),
        error=(error[:512] if error else None),
    )
    validated = ShardStatus.from_dict(status.to_dict())
    gcs_client.upload_json(
        bucket,
        _join_gcs_path(prefix, f"status/{manifest.shard_id}.json"),
        validated.to_dict(),
    )


def _upload_record_artifacts(
    *,
    gcs_client: Any,
    bucket: str,
    prefix: str,
    shard_id: str,
    output_dir: Path,
    rec: BenchmarkRunRecord,
) -> None:
    if not rec.meta.artifact_dir:
        return
    out_resolved = output_dir.resolve()
    art_dir = (out_resolved / rec.meta.artifact_dir).resolve()
    try:
        art_dir.relative_to(out_resolved)
    except ValueError:
        return
    if not art_dir.is_dir():
        return
    safe_run_id = art_dir.name or _make_safe_run_id(rec.meta.config_id, rec.meta.task, rec.meta.trial_index)
    for fname in _ARTIFACT_FILES:
        fpath = art_dir / fname
        if fpath.is_file() and not os.path.islink(fpath):
            obj = _join_gcs_path(prefix, f"artifacts/{shard_id}/{safe_run_id}/{fname}")
            gcs_client.upload_file(bucket, obj, fpath, content_type="text/plain; charset=utf-8")


def run_worker(
    *,
    bucket: str,
    prefix: str,
    sweep_id: str,
    shard_id: str,
    test_cmd: list[str] | None = None,
    lint_cmd: list[str] | None = None,
    sandbox_isolation: str = "hooks",
    isolate_global_config: bool = False,
    gcs_client: Any | None = None,
    orchestrator_cls: Any = BenchmarkOrchestrator,
    work_dir: Path | None = None,
    env: Mapping[str, str] | None = None,
    default_litellm_config: Path = DEFAULT_LITELLM_CONFIG,
    litellm_bin: str = DEFAULT_LITELLM_BIN,
    popen_fn: Callable[..., Any] = subprocess.Popen,
    health_check_fn: Callable[[str, float], bool] = _default_health_check,
    cache_runner_fn: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    version_detector_fn: Callable[[MatrixEntry, Mapping[str, str]], str | None] = _default_detect_harness_version,
    monotonic_fn: Callable[[], float] = time.monotonic,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> int:
    """Execute one Cloud Build shard from GCS inputs to GCS results/artifacts."""
    norm_bucket = normalize_bucket_name(bucket)
    norm_prefix = _validate_gcs_prefix(prefix)
    norm_sweep_id = validate_sweep_id(sweep_id)
    norm_shard_id = validate_shard_id(shard_id)
    if sandbox_isolation not in SANDBOX_ISOLATION_MODES:
        raise ValueError(f"Invalid sandbox_isolation {sandbox_isolation!r}")

    active_env = dict(os.environ)
    if env is not None:
        active_env.update(env)

    client = gcs_client if gcs_client is not None else CloudGcsClient(token_provider=GceMetadataTokenProvider())
    cloud_build_id = (
        active_env.get("BUILD_ID") or active_env.get("CLOUD_BUILD_ID") or ""
    ).strip() or None

    temp_ctx: tempfile.TemporaryDirectory[str] | None = None
    if work_dir is None:
        temp_ctx = tempfile.TemporaryDirectory(prefix="swe_cloud_worker_")
        root_dir = Path(temp_ctx.name)
    else:
        root_dir = Path(work_dir)
        root_dir.mkdir(parents=True, exist_ok=True)

    manifest: ShardManifest | None = None
    harness_version: str | None = None
    incremental_records: list[BenchmarkRunRecord] = []
    litellm_proc: Any = None
    saved_env_keys: dict[str, str | None] = {}
    tasks_total = 1

    def _set_process_env(key: str, value: str) -> None:
        if key not in saved_env_keys:
            saved_env_keys[key] = os.environ.get(key)
        os.environ[key] = value
        active_env[key] = value

    def _pop_process_env(key: str) -> None:
        if key not in saved_env_keys:
            saved_env_keys[key] = os.environ.get(key)
        os.environ.pop(key, None)
        active_env.pop(key, None)

    try:
        manifest_raw = client.download_json(
            norm_bucket,
            _join_gcs_path(norm_prefix, f"inputs/shards/{norm_shard_id}.json"),
        )
        manifest = ShardManifest.from_dict(manifest_raw)
        if manifest.sweep_id != norm_sweep_id or manifest.shard_id != norm_shard_id:
            raise SchemaValidationError("ShardManifest sweep_id/shard_id mismatch with CLI arguments")

        tasks_total = max(1, len(manifest.task_ids) * manifest.repeats)
        cache_paths = _resolve_non_shm_cache_paths(active_env, root_dir)
        for ck, cpath in cache_paths.items():
            _set_process_env(ck, str(cpath))

        bundle_path = root_dir / "repo.bundle"
        tasks_archive_path = root_dir / "tasks.tar.gz"
        client.download_file(
            norm_bucket,
            _join_gcs_path(norm_prefix, manifest.repo_bundle_rel),
            bundle_path,
        )
        client.download_file(
            norm_bucket,
            _join_gcs_path(norm_prefix, manifest.tasks_archive_rel),
            tasks_archive_path,
        )

        extracted_tasks_root = root_dir / "tasks_extracted"
        _extract_tar_gz_safe(tasks_archive_path, extracted_tasks_root)
        tasks_dir = _locate_tasks_dir(extracted_tasks_root, manifest.task_ids)
        loaded_by_id = {t.task_id: t for t in TaskLoader.load_tasks(tasks_dir)}
        missing_tasks = [tid for tid in manifest.task_ids if tid not in loaded_by_id]
        if missing_tasks:
            raise FileNotFoundError(f"Tasks missing from archive: {missing_tasks}")
        selected_tasks = [loaded_by_id[tid] for tid in manifest.task_ids]

        repo_dir = root_dir / "repo"
        _prepare_repo_from_bundle(
            bundle_path,
            repo_dir,
            [t.base_commit for t in selected_tasks],
        )

        # Pre-agent-only cache hydration on unmodified base_commit (never run post-agent)
        _hydrate_pre_agent_caches(
            bucket=norm_bucket,
            repo_dir=repo_dir,
            tasks=selected_tasks,
            gcs_client=client,
            cache_paths=cache_paths,
            work_dir=root_dir,
            base_env=active_env,
            cache_runner_fn=cache_runner_fn,
        )

        entry = _build_matrix_entry(manifest.matrix_entry)

        if active_env.get("SWE_AI_BENCH_CREDENTIAL_MODE") == "litellm":
            if manifest.litellm_config_rel:
                cfg_path = root_dir / "litellm-models.yaml"
                client.download_file(
                    norm_bucket,
                    _join_gcs_path(norm_prefix, manifest.litellm_config_rel),
                    cfg_path,
                )
            else:
                cfg_path = Path(default_litellm_config)
            if not cfg_path.is_file():
                raise FileNotFoundError(f"LiteLLM config not found: {cfg_path}")

            loopback_key = (
                active_env.get("LITELLM_MASTER_KEY")
                or os.environ.get("LITELLM_MASTER_KEY")
                or f"sk-loopback-{secrets.token_hex(16)}"
            ).strip()
            litellm_env = dict(active_env)
            litellm_env["LITELLM_MASTER_KEY"] = loopback_key
            litellm_env.setdefault("LITELLM_LOG", "ERROR")

            litellm_proc = popen_fn(
                [
                    litellm_bin,
                    "--host",
                    LITELLM_HOST,
                    "--port",
                    LITELLM_PORT,
                    "--config",
                    str(cfg_path),
                    "--num_workers",
                    "1",
                ],
                env=litellm_env,
            )
            deadline = monotonic_fn() + LITELLM_READY_TIMEOUT_S
            while True:
                if litellm_proc.poll() is not None:
                    raise RuntimeError("LiteLLM loopback process exited before becoming ready")
                if health_check_fn(LITELLM_HEALTH_URL, 2.0):
                    break
                if monotonic_fn() >= deadline:
                    raise TimeoutError("Timed out waiting for LiteLLM /health/liveliness")
                sleep_fn(0.25)

            _set_process_env("ANTHROPIC_BASE_URL", LITELLM_BASE_URL)
            _set_process_env("ANTHROPIC_AUTH_TOKEN", loopback_key)
            _set_process_env("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "1")
            _set_process_env("DISABLE_TELEMETRY", "1")
            _set_process_env("DISABLE_AUTOUPDATER", "1")
            _pop_process_env("ANTHROPIC_API_KEY")

        harness_version = version_detector_fn(entry, active_env)

        _upload_status(
            gcs_client=client,
            bucket=norm_bucket,
            prefix=norm_prefix,
            manifest=manifest,
            cloud_build_id=cloud_build_id,
            state="RUNNING",
            tasks_total=tasks_total,
            tasks_completed=0,
            tasks_passed=0,
            harness_version=harness_version,
        )

        output_dir = root_dir / "output"
        output_dir.mkdir(parents=True, exist_ok=True)
        jsonl_path = output_dir / "results.jsonl"
        incremental_lock = threading.Lock()
        uploaded_artifact_dirs: set[str] = set()

        orch = orchestrator_cls(
            repo_path=repo_dir,
            tasks=selected_tasks,
            matrix=[entry],
            output_dir=output_dir,
            test_cmd=test_cmd,
            lint_cmd=lint_cmd,
            timeout_seconds=manifest.timeout_s,
            tasks_dir=tasks_dir,
            repeats=manifest.repeats,
            sandbox_isolation=sandbox_isolation,
            isolate_global_config=isolate_global_config,
        )

        if type(orch) is BenchmarkOrchestrator:
            orig_evaluate = orch.evaluate_single_run

            def _incremental_evaluate(*args: Any, **kwargs: Any) -> BenchmarkRunRecord:
                assert manifest is not None
                rec = orig_evaluate(*args, **kwargs)
                enriched = _enrich_record(
                    rec,
                    cloud_build_id=cloud_build_id,
                    cloud_machine_type=manifest.cloud_machine_type,
                    harness_image=manifest.harness_image,
                    harness_version=harness_version,
                )
                with incremental_lock:
                    incremental_records.append(enriched)
                    partial_payload = "".join(r.to_json() + "\n" for r in incremental_records)
                    client.upload_bytes(
                        norm_bucket,
                        _join_gcs_path(norm_prefix, f"results/{manifest.shard_id}.jsonl"),
                        partial_payload.encode("utf-8"),
                        content_type="application/x-ndjson",
                    )
                    if manifest.artifacts_mode == "full" and enriched.meta.artifact_dir:
                        _upload_record_artifacts(
                            gcs_client=client,
                            bucket=norm_bucket,
                            prefix=norm_prefix,
                            shard_id=manifest.shard_id,
                            output_dir=output_dir,
                            rec=enriched,
                        )
                        uploaded_artifact_dirs.add(enriched.meta.artifact_dir)
                    _upload_status(
                        gcs_client=client,
                        bucket=norm_bucket,
                        prefix=norm_prefix,
                        manifest=manifest,
                        cloud_build_id=cloud_build_id,
                        state="RUNNING",
                        tasks_total=tasks_total,
                        tasks_completed=len(incremental_records),
                        tasks_passed=sum(1 for r in incremental_records if r.correctness.pass_at_1),
                        harness_version=harness_version,
                    )
                return enriched

            setattr(orch, "evaluate_single_run", _incremental_evaluate)

        raw_records: list[BenchmarkRunRecord] = list(orch.run_all())

        enriched_records = [
            _enrich_record(
                rec,
                cloud_build_id=cloud_build_id,
                cloud_machine_type=manifest.cloud_machine_type,
                harness_image=manifest.harness_image,
                harness_version=harness_version,
            )
            for rec in raw_records
        ]

        jsonl_payload = "".join(rec.to_json() + "\n" for rec in enriched_records)
        _atomic_write_text(jsonl_path, jsonl_payload)

        client.upload_file(
            norm_bucket,
            _join_gcs_path(norm_prefix, f"results/{manifest.shard_id}.jsonl"),
            jsonl_path,
            content_type="application/x-ndjson",
        )
        if manifest.artifacts_mode == "full":
            for rec in enriched_records:
                if rec.meta.artifact_dir and rec.meta.artifact_dir in uploaded_artifact_dirs:
                    continue
                _upload_record_artifacts(
                    gcs_client=client,
                    bucket=norm_bucket,
                    prefix=norm_prefix,
                    shard_id=manifest.shard_id,
                    output_dir=output_dir,
                    rec=rec,
                )

        passed_count = sum(1 for r in enriched_records if r.correctness.pass_at_1)
        _upload_status(
            gcs_client=client,
            bucket=norm_bucket,
            prefix=norm_prefix,
            manifest=manifest,
            cloud_build_id=cloud_build_id,
            state="COMPLETE",
            tasks_total=tasks_total,
            tasks_completed=len(enriched_records),
            tasks_passed=passed_count,
            harness_version=harness_version,
        )
        return 0
    except Exception as exc:
        if manifest is not None:
            try:
                _upload_status(
                    gcs_client=client,
                    bucket=norm_bucket,
                    prefix=norm_prefix,
                    manifest=manifest,
                    cloud_build_id=cloud_build_id,
                    state="FAILED",
                    tasks_total=tasks_total,
                    tasks_completed=len(incremental_records),
                    tasks_passed=sum(1 for r in incremental_records if r.correctness.pass_at_1),
                    harness_version=harness_version,
                    error=f"{type(exc).__name__}: {exc}",
                )
            except Exception:
                pass
        print(f"Cloud worker failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    finally:
        _stop_process(litellm_proc)
        for key, prev_val in saved_env_keys.items():
            if prev_val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = prev_val
        if temp_ctx is not None:
            temp_ctx.cleanup()


def _build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python3 -m swe_ai_bench.cloud_worker",
        description="Cloud Build shard worker entrypoint for swe-ai-bench.",
    )
    parser.add_argument("--bucket", required=True, help="GCS bucket name")
    parser.add_argument("--prefix", required=True, help="GCS sweep prefix (e.g. sweeps/<sweep_id>)")
    parser.add_argument("--sweep-id", required=True, help="Sweep identifier")
    parser.add_argument("--shard-id", required=True, help="Shard identifier")
    parser.add_argument("--test-cmd", default=None, help="Optional verification test command")
    parser.add_argument("--lint-cmd", default=None, help="Optional linter command")
    parser.add_argument(
        "--sandbox-isolation",
        choices=SANDBOX_ISOLATION_MODES,
        default="hooks",
        help="Worktree sandbox isolation mode (hooks, full, or none)",
    )
    parser.add_argument(
        "--isolate-global-config",
        action=argparse.BooleanOptionalAction,
        default=False,
        help="Isolate workstation/container global configs while keeping allowlisted auth",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_cli_parser()
    args = parser.parse_args(argv)
    try:
        bucket = normalize_bucket_name(args.bucket)
        prefix = _validate_gcs_prefix(args.prefix)
        sweep_id = validate_sweep_id(args.sweep_id)
        shard_id = validate_shard_id(args.shard_id)
        test_cmd = shlex.split(args.test_cmd) if args.test_cmd is not None else None
        if test_cmd is not None and (not test_cmd or not test_cmd[0].strip()):
            raise ValueError("--test-cmd must be non-empty")
        lint_cmd = shlex.split(args.lint_cmd) if args.lint_cmd is not None else None
        if lint_cmd is not None and (not lint_cmd or not lint_cmd[0].strip()):
            raise ValueError("--lint-cmd must be non-empty")
    except (SchemaValidationError, ValueError) as exc:
        print(f"Invalid worker arguments: {exc}", file=sys.stderr)
        return 2

    return run_worker(
        bucket=bucket,
        prefix=prefix,
        sweep_id=sweep_id,
        shard_id=shard_id,
        test_cmd=test_cmd,
        lint_cmd=lint_cmd,
        sandbox_isolation=args.sandbox_isolation,
        isolate_global_config=bool(args.isolate_global_config),
    )


if __name__ == "__main__":
    sys.exit(main())
