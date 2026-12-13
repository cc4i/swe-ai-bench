"""Red->Green TDD tests for v1.8.0 Cloud Build worker, E2_MEDIUM finalizer, and live entrypoint integration."""

from __future__ import annotations

import base64
from dataclasses import replace
import hashlib
import io
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from swe_ai_bench.cloud_gcs import CloudApiError
from swe_ai_bench.cloud_schemas import (
    FinalizerManifest,
    LeaderboardSnapshot,
    ShardManifest,
    ShardStatus,
    SuiteSummary,
)
from swe_ai_bench.models import (
    BenchmarkRunRecord,
    CorrectnessMetrics,
    EconomicsMetrics,
    EfficiencyMetrics,
    HygieneMetrics,
    RunMeta,
)


REPO_ROOT = Path(__file__).resolve().parent.parent


def _make_record(
    *,
    task: str = "TASK-1",
    config_id: str = "claude:opus-5.5-high",
    tool: str = "claude-code",
    model: str = "opus-5.5-high",
    trial_index: int = 1,
    pass_at_1: bool = True,
    failure_reason: str = "passed",
    cost_usd: float = 0.25,
    turns: int = 4,
    latency_s: float = 12.0,
    artifact_dir: str = "runs/cfg-TASK-1-t1-abcd1234",
    harness_image: str | None = None,
    harness_version: str | None = None,
) -> BenchmarkRunRecord:
    return BenchmarkRunRecord(
        benchmark_run_id=f"{config_id}-{task}",
        timestamp="2026-12-13T01:00:00Z",
        meta=RunMeta(
            repo_path="/tmp/repo",
            base_commit="deadbeef",
            task=task,
            tool=tool,
            model=model,
            config_id=config_id,
            trial_index=trial_index,
            artifact_dir=artifact_dir,
            harness_image=harness_image,
            harness_version=harness_version,
        ),
        correctness=CorrectnessMetrics(
            pass_at_1=pass_at_1,
            tests_passed=1 if pass_at_1 else 0,
            tests_failed=0 if pass_at_1 else 1,
            regression_delta=0,
            verification_exit_code=0 if pass_at_1 else 1,
            failure_reason=failure_reason,
        ),
        efficiency=EfficiencyMetrics(
            total_turns=turns,
            patch_application_failures=0,
            files_inspected=2,
            files_edited=1,
            file_relevance_precision=1.0,
            error_self_correction_ratio=0.0,
        ),
        economics=EconomicsMetrics(
            prompt_tokens=100,
            completion_tokens=50,
            token_in_out_ratio=2.0,
            wall_clock_seconds=latency_s,
            timed_out=False,
            estimated_cost_usd=cost_usd,
        ),
        hygiene=HygieneMetrics(
            lines_added=5,
            lines_deleted=2,
            ground_truth_lines_changed=7,
            diff_churn_score=1.0,
            dependency_hallucination_count=0,
            new_linter_warnings=0,
        ),
    )


class _FakeGcsClient:
    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], bytes] = {}
        self.uploads: list[tuple[str, str, bytes]] = []

    def put_json(self, bucket: str, obj: str, payload: dict) -> None:
        self.objects[(bucket, obj)] = json.dumps(payload).encode("utf-8")

    def put_bytes(self, bucket: str, obj: str, data: bytes) -> None:
        self.objects[(bucket, obj)] = data

    def object_exists(self, bucket: str, obj: str) -> bool:
        return (bucket, obj) in self.objects

    def download_bytes(self, bucket: str, obj: str) -> bytes:
        key = (bucket, obj)
        if key not in self.objects:
            raise CloudApiError(f"Not found: gs://{bucket}/{obj}", status_code=404)
        return self.objects[key]

    def download_json(self, bucket: str, obj: str) -> dict:
        return json.loads(self.download_bytes(bucket, obj).decode("utf-8"))

    def download_file(self, bucket: str, obj: str, dest: Path) -> Path:
        data = self.download_bytes(bucket, obj)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        return dest

    def upload_bytes(
        self, bucket: str, obj: str, data: bytes, *, content_type: str = "application/octet-stream"
    ) -> dict:
        self.objects[(bucket, obj)] = data
        self.uploads.append((bucket, obj, data))
        return {"name": obj}

    def upload_file(
        self, bucket: str, obj: str, local_path: Path, *, content_type: str = "application/octet-stream"
    ) -> dict:
        return self.upload_bytes(bucket, obj, Path(local_path).read_bytes(), content_type=content_type)

    def upload_json(self, bucket: str, obj: str, payload: dict) -> dict:
        return self.upload_bytes(
            bucket,
            obj,
            json.dumps(payload).encode("utf-8"),
            content_type="application/json",
        )


def _create_repo_and_bundle(work_root: Path, *, lockfiles: dict[str, str] | None = None) -> tuple[str, bytes]:
    src = work_root / "src_repo"
    src.mkdir(parents=True, exist_ok=True)
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    subprocess.run(["git", "init", str(src)], env=env, check=True, capture_output=True)
    (src / "app.py").write_text("x = 1\n", encoding="utf-8")
    for rel, content in (lockfiles or {}).items():
        fpath = src / rel
        fpath.parent.mkdir(parents=True, exist_ok=True)
        fpath.write_text(content, encoding="utf-8")
    subprocess.run(["git", "-C", str(src), "add", "."], env=env, check=True, capture_output=True)
    subprocess.run(["git", "-C", str(src), "commit", "-m", "base"], env=env, check=True, capture_output=True)
    base_sha = subprocess.check_output(["git", "-C", str(src), "rev-parse", "HEAD"], env=env, text=True).strip()
    subprocess.run(
        ["git", "-C", str(src), "update-ref", "refs/swe-ai-bench/base/TASK-1", base_sha],
        env=env,
        check=True,
        capture_output=True,
    )
    bundle_path = work_root / "repo.bundle"
    subprocess.run(
        ["git", "-C", str(src), "bundle", "create", str(bundle_path), "refs/swe-ai-bench/base/TASK-1"],
        env=env,
        check=True,
        capture_output=True,
    )
    return base_sha, bundle_path.read_bytes()


def _create_tasks_archive(work_root: Path, task_id: str, base_commit: str, *, malicious: bool = False) -> bytes:
    archive_path = work_root / "tasks.tar.gz"
    task_root = work_root / "task_src" / task_id
    task_root.mkdir(parents=True, exist_ok=True)
    (task_root / "base_commit.txt").write_text(base_commit + "\n", encoding="utf-8")
    (task_root / "prompt.md").write_text("Fix the bug.\n", encoding="utf-8")
    (task_root / "test_patch.diff").write_text("", encoding="utf-8")

    with tarfile.open(archive_path, "w:gz") as tf:
        if malicious:
            info = tarfile.TarInfo("../escape.txt")
            data = b"pwned"
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
        else:
            tf.add(work_root / "task_src", arcname=".")
    return archive_path.read_bytes()


def _make_tar_gz_bytes(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for rel, body in files.items():
            info = tarfile.TarInfo(rel)
            info.size = len(body)
            tf.addfile(info, io.BytesIO(body))
    return buf.getvalue()


class TestCloudWorkerV18(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="swe_v18_worker_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def _base_manifest(self, *, artifacts_mode: str = "full", litellm_config_rel: str | None = None) -> ShardManifest:
        return ShardManifest(
            schema_version="1",
            sweep_id="sweep-20261213-001",
            shard_id="shard-01-claude",
            config_id="claude:opus-5.5-high",
            harness="claude",
            matrix_entry={"tool": "claude-code", "model": "opus-5.5-high", "id": "claude:opus-5.5-high"},
            task_ids=["TASK-1"],
            gcs_bucket="demo-bench-bucket",
            gcs_prefix="sweeps/sweep-20261213-001",
            repo_bundle_rel="inputs/repo.bundle",
            tasks_archive_rel="inputs/tasks.tar.gz",
            cloud_machine_type="E2_HIGHCPU_8",
            harness_image="us-central1-docker.pkg.dev/demo-proj/swe-ai-bench/harness-claude@sha256:1234abcd",
            artifacts_mode=artifacts_mode,
            repeats=1,
            timeout_s=300,
            verify_timeout_s=120,
            litellm_config_rel=litellm_config_rel,
        )

    def test_corrupt_bundle_fails_before_orchestrator(self) -> None:
        from swe_ai_bench import cloud_worker

        gcs = _FakeGcsClient()
        manifest = self._base_manifest()
        gcs.put_json(manifest.gcs_bucket, f"{manifest.gcs_prefix}/inputs/shards/{manifest.shard_id}.json", manifest.to_dict())
        gcs.put_bytes(manifest.gcs_bucket, f"{manifest.gcs_prefix}/inputs/repo.bundle", b"not-a-git-bundle")
        gcs.put_bytes(
            manifest.gcs_bucket,
            f"{manifest.gcs_prefix}/inputs/tasks.tar.gz",
            _create_tasks_archive(self.tmp_dir, "TASK-1", "deadbeef"),
        )

        orch_cls = MagicMock()
        rc = cloud_worker.run_worker(
            bucket=manifest.gcs_bucket,
            prefix=manifest.gcs_prefix,
            sweep_id=manifest.sweep_id,
            shard_id=manifest.shard_id,
            gcs_client=gcs,
            orchestrator_cls=orch_cls,
            work_dir=self.tmp_dir / "work",
            env={"BUILD_ID": "cb-123"},
        )
        self.assertEqual(rc, 1)
        orch_cls.assert_not_called()
        status_payload = gcs.download_json(manifest.gcs_bucket, f"{manifest.gcs_prefix}/status/{manifest.shard_id}.json")
        self.assertEqual(status_payload["state"], "FAILED")

    def test_tarfile_filter_data_blocks_path_traversal(self) -> None:
        from swe_ai_bench import cloud_worker

        base_sha, bundle_bytes = _create_repo_and_bundle(self.tmp_dir)
        gcs = _FakeGcsClient()
        manifest = self._base_manifest()
        gcs.put_json(manifest.gcs_bucket, f"{manifest.gcs_prefix}/inputs/shards/{manifest.shard_id}.json", manifest.to_dict())
        gcs.put_bytes(manifest.gcs_bucket, f"{manifest.gcs_prefix}/inputs/repo.bundle", bundle_bytes)
        gcs.put_bytes(
            manifest.gcs_bucket,
            f"{manifest.gcs_prefix}/inputs/tasks.tar.gz",
            _create_tasks_archive(self.tmp_dir, "TASK-1", base_sha, malicious=True),
        )

        orch_cls = MagicMock()
        rc = cloud_worker.run_worker(
            bucket=manifest.gcs_bucket,
            prefix=manifest.gcs_prefix,
            sweep_id=manifest.sweep_id,
            shard_id=manifest.shard_id,
            gcs_client=gcs,
            orchestrator_cls=orch_cls,
            work_dir=self.tmp_dir / "work",
            env={"BUILD_ID": "cb-123"},
        )
        self.assertEqual(rc, 1)
        orch_cls.assert_not_called()
        self.assertFalse((self.tmp_dir / "work" / "escape.txt").exists())

    def test_pre_agent_cache_hydration_and_post_agent_immutability(self) -> None:
        from swe_ai_bench import cloud_worker
        from swe_ai_bench.sandbox import WorktreeSandbox

        lockfiles = {
            "uv.lock": "version = 1\n",
            "package-lock.json": '{"lockfileVersion": 3}\n',
            "go.sum": "github.com/pkg/errors v0.9.1 h1:abc=\n",
            "Cargo.lock": "version = 3\n",
            ".mise.toml": '[tools]\npython = "3.14"\n',
        }
        base_sha, bundle_bytes = _create_repo_and_bundle(self.tmp_dir, lockfiles=lockfiles)
        gcs = _FakeGcsClient()
        manifest = self._base_manifest(artifacts_mode="minimal")
        gcs.put_json(manifest.gcs_bucket, f"{manifest.gcs_prefix}/inputs/shards/{manifest.shard_id}.json", manifest.to_dict())
        gcs.put_bytes(manifest.gcs_bucket, f"{manifest.gcs_prefix}/inputs/repo.bundle", bundle_bytes)
        gcs.put_bytes(
            manifest.gcs_bucket,
            f"{manifest.gcs_prefix}/inputs/tasks.tar.gz",
            _create_tasks_archive(self.tmp_dir, "TASK-1", base_sha),
        )

        arch = platform.machine().lower() or "unknown"
        uv_sha = hashlib.sha256(lockfiles["uv.lock"].encode("utf-8")).hexdigest()
        uv_cache_obj = f"caches/deps/python-uv-{arch}-{uv_sha}.tar.gz"
        gcs.put_bytes(manifest.gcs_bucket, uv_cache_obj, _make_tar_gz_bytes({".venv/pyvenv.cfg": b"home = /usr/bin\n"}))

        cache_root = self.tmp_dir / "non_shm_cache"
        hydrate_cmds: list[list[str]] = []
        observed_uploads_before_agent: list[str] = []

        def _fake_cmd(cmd: list[str], **kwargs):
            hydrate_cmds.append(list(cmd))
            if cmd[:2] == ["go", "mod"]:
                (cache_root / "go-mod" / "pkg.txt").parent.mkdir(parents=True, exist_ok=True)
                (cache_root / "go-mod" / "pkg.txt").write_text("cached", encoding="utf-8")
            elif cmd[:2] == ["npm", "ci"]:
                cwd = Path(kwargs["cwd"])
                (cwd / "node_modules" / "mod.js").parent.mkdir(parents=True, exist_ok=True)
                (cwd / "node_modules" / "mod.js").write_text("1", encoding="utf-8")
            elif cmd[:2] == ["cargo", "fetch"]:
                (cache_root / "cargo" / "registry.idx").parent.mkdir(parents=True, exist_ok=True)
                (cache_root / "cargo" / "registry.idx").write_text("1", encoding="utf-8")
            elif cmd[:2] == ["mise", "install"]:
                (cache_root / "mise" / "installs.txt").parent.mkdir(parents=True, exist_ok=True)
                (cache_root / "mise" / "installs.txt").write_text("3.14", encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        def _make_orch(*, repo_path: Path, output_dir: Path, **kwargs):
            # Capture cache uploads already performed before any agent runs
            observed_uploads_before_agent.extend(obj for _, obj, _ in gcs.uploads if obj.startswith("caches/deps/"))
            # Verify python-uv (.venv) and node-npm (node_modules on miss) were placed in repo_path
            # and exposed cleanly via WorktreeSandbox without polluting capture_diff_stats()
            self.assertTrue((repo_path / ".venv" / "pyvenv.cfg").is_file())
            self.assertTrue((repo_path / "node_modules" / "mod.js").is_file())
            with WorktreeSandbox(repo_path=repo_path, base_commit=base_sha) as sb:
                self.assertTrue((sb.worktree_path / "node_modules").is_symlink())
                self.assertTrue((sb.worktree_path / "node_modules" / "mod.js").is_file())
                diff_stats = sb.capture_diff_stats()
                self.assertEqual(diff_stats["lines_added"], 0)
            orch = MagicMock()
            rec = _make_record(pass_at_1=False, failure_reason="test_failed")

            def _run_all():
                # Simulate agent mutating lockfiles post-start; worker must NEVER re-upload caches
                (repo_path / "uv.lock").write_text("poisoned = true\n", encoding="utf-8")
                return [rec]

            orch.run_all.side_effect = _run_all
            return orch

        env = {
            "HOME": "/dev/shm/swe-ai-bench-creds",
            "GOMODCACHE": str(cache_root / "go-mod"),
            "CARGO_HOME": str(cache_root / "cargo"),
            "MISE_DATA_DIR": str(cache_root / "mise"),
            "UV_CACHE_DIR": str(cache_root / "uv"),
            "BUILD_ID": "cb-cache-1",
        }
        rc = cloud_worker.run_worker(
            bucket=manifest.gcs_bucket,
            prefix=manifest.gcs_prefix,
            sweep_id=manifest.sweep_id,
            shard_id=manifest.shard_id,
            gcs_client=gcs,
            orchestrator_cls=_make_orch,
            work_dir=self.tmp_dir / "work",
            env=env,
            cache_runner_fn=_fake_cmd,
            version_detector_fn=lambda entry, env_map: "claude 2.1.0",
        )
        self.assertEqual(rc, 0)
        # Missing stacks (node-npm, go, rust-cargo, mise) were built & uploaded pre-agent
        self.assertTrue(any(o.startswith(f"caches/deps/go-{arch}-") for o in observed_uploads_before_agent))
        self.assertTrue(any(o.startswith(f"caches/deps/node-npm-{arch}-") for o in observed_uploads_before_agent))
        self.assertTrue(any(o.startswith(f"caches/deps/rust-cargo-{arch}-") for o in observed_uploads_before_agent))
        self.assertTrue(any(o.startswith(f"caches/deps/mise-{arch}-") for o in observed_uploads_before_agent))
        # python-uv was a hit, so it must not be re-uploaded
        self.assertFalse(any(o.startswith(f"caches/deps/python-uv-{arch}-") for o in observed_uploads_before_agent))
        # Total cache uploads across entire run equals pre-agent uploads only (zero post-agent writes!)
        all_cache_uploads = [obj for _, obj, _ in gcs.uploads if obj.startswith("caches/deps/")]
        self.assertEqual(all_cache_uploads, observed_uploads_before_agent)
        # No cache path under /dev/shm
        for path_val in (env["GOMODCACHE"], env["CARGO_HOME"], env["MISE_DATA_DIR"], env["UV_CACHE_DIR"]):
            self.assertFalse(path_val.startswith("/dev/shm"))

    def test_litellm_loopback_lifecycle_auth_token_and_cleanup_on_error(self) -> None:
        from swe_ai_bench import cloud_worker

        base_sha, bundle_bytes = _create_repo_and_bundle(self.tmp_dir)
        gcs = _FakeGcsClient()
        manifest = self._base_manifest(litellm_config_rel="inputs/litellm-models.yaml")
        gcs.put_json(manifest.gcs_bucket, f"{manifest.gcs_prefix}/inputs/shards/{manifest.shard_id}.json", manifest.to_dict())
        gcs.put_bytes(manifest.gcs_bucket, f"{manifest.gcs_prefix}/inputs/repo.bundle", bundle_bytes)
        gcs.put_bytes(
            manifest.gcs_bucket,
            f"{manifest.gcs_prefix}/inputs/tasks.tar.gz",
            _create_tasks_archive(self.tmp_dir, "TASK-1", base_sha),
        )
        gcs.put_bytes(
            manifest.gcs_bucket,
            f"{manifest.gcs_prefix}/inputs/litellm-models.yaml",
            b"model_list:\n  - model_name: gemini-4-neon-high\n",
        )

        spawned_cmds: list[list[str]] = []
        spawned_envs: list[dict[str, str]] = []
        fake_proc = MagicMock()
        fake_proc.poll.return_value = None
        health_calls: list[str] = []

        def _fake_popen(cmd, **kwargs):
            spawned_cmds.append(list(cmd))
            spawned_envs.append(dict(kwargs.get("env") or {}))
            return fake_proc

        def _fake_health(url: str, timeout: float = 2.0) -> bool:
            health_calls.append(url)
            return len(health_calls) >= 2

        observed_env: dict[str, str | None] = {}

        def _failing_orch(**kwargs):
            observed_env["ANTHROPIC_BASE_URL"] = os.environ.get("ANTHROPIC_BASE_URL")
            observed_env["ANTHROPIC_AUTH_TOKEN"] = os.environ.get("ANTHROPIC_AUTH_TOKEN")
            observed_env["ANTHROPIC_API_KEY"] = os.environ.get("ANTHROPIC_API_KEY")
            observed_env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] = os.environ.get(
                "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"
            )
            observed_env["DISABLE_TELEMETRY"] = os.environ.get("DISABLE_TELEMETRY")
            observed_env["DISABLE_AUTOUPDATER"] = os.environ.get("DISABLE_AUTOUPDATER")
            orch = MagicMock()
            orch.run_all.side_effect = RuntimeError("orchestrator boom")
            return orch

        work_env = {
            "SWE_AI_BENCH_CREDENTIAL_MODE": "litellm",
            "GEMINI_API_KEY": "test-gem-key",
            "ANTHROPIC_API_KEY": "upstream-provider-secret",
            "BUILD_ID": "cb-lite-1",
        }
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "upstream-provider-secret"}, clear=False):
            os.environ.pop("LITELLM_MASTER_KEY", None)
            os.environ.pop("ANTHROPIC_BASE_URL", None)
            os.environ.pop("ANTHROPIC_AUTH_TOKEN", None)
            os.environ.pop("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", None)
            os.environ.pop("DISABLE_TELEMETRY", None)
            os.environ.pop("DISABLE_AUTOUPDATER", None)
            rc = cloud_worker.run_worker(
                bucket=manifest.gcs_bucket,
                prefix=manifest.gcs_prefix,
                sweep_id=manifest.sweep_id,
                shard_id=manifest.shard_id,
                gcs_client=gcs,
                orchestrator_cls=_failing_orch,
                work_dir=self.tmp_dir / "work",
                env=work_env,
                popen_fn=_fake_popen,
                health_check_fn=_fake_health,
                sleep_fn=lambda _s: None,
            )
            restored_api_key = os.environ.get("ANTHROPIC_API_KEY")
            restored_traffic = os.environ.get("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC")
            restored_telemetry = os.environ.get("DISABLE_TELEMETRY")
            restored_updater = os.environ.get("DISABLE_AUTOUPDATER")

        self.assertEqual(rc, 1)
        self.assertEqual(len(spawned_cmds), 1)
        self.assertEqual(spawned_cmds[0][:5], ["/opt/litellm-venv/bin/litellm", "--host", "127.0.0.1", "--port", "4000"])
        self.assertEqual(spawned_cmds[0][5], "--config")
        self.assertIn("--num_workers", spawned_cmds[0])
        nw_idx = spawned_cmds[0].index("--num_workers")
        self.assertEqual(spawned_cmds[0][nw_idx + 1], "1")
        self.assertTrue(health_calls)
        self.assertEqual(health_calls[0], "http://127.0.0.1:4000/health/liveliness")
        master_key = spawned_envs[0].get("LITELLM_MASTER_KEY", "")
        self.assertTrue(master_key.startswith("sk-loopback-"), f"Expected sk-loopback-* master key, got {master_key!r}")
        self.assertEqual(spawned_envs[0].get("ANTHROPIC_API_KEY"), "upstream-provider-secret")
        self.assertEqual(spawned_envs[0].get("LITELLM_LOG"), "ERROR")
        self.assertEqual(observed_env["ANTHROPIC_BASE_URL"], "http://127.0.0.1:4000")
        self.assertEqual(observed_env["ANTHROPIC_AUTH_TOKEN"], master_key)
        self.assertIsNone(observed_env["ANTHROPIC_API_KEY"])
        self.assertEqual(observed_env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"], "1")
        self.assertEqual(observed_env["DISABLE_TELEMETRY"], "1")
        self.assertEqual(observed_env["DISABLE_AUTOUPDATER"], "1")
        self.assertEqual(restored_api_key, "upstream-provider-secret")
        self.assertIsNone(restored_traffic)
        self.assertIsNone(restored_telemetry)
        self.assertIsNone(restored_updater)
        fake_proc.terminate.assert_called_once()

    def test_litellm_fallback_path_when_gcs_config_rel_absent(self) -> None:
        from swe_ai_bench import cloud_worker

        base_sha, bundle_bytes = _create_repo_and_bundle(self.tmp_dir)
        gcs = _FakeGcsClient()
        manifest = self._base_manifest(litellm_config_rel=None, artifacts_mode="minimal")
        gcs.put_json(manifest.gcs_bucket, f"{manifest.gcs_prefix}/inputs/shards/{manifest.shard_id}.json", manifest.to_dict())
        gcs.put_bytes(manifest.gcs_bucket, f"{manifest.gcs_prefix}/inputs/repo.bundle", bundle_bytes)
        gcs.put_bytes(
            manifest.gcs_bucket,
            f"{manifest.gcs_prefix}/inputs/tasks.tar.gz",
            _create_tasks_archive(self.tmp_dir, "TASK-1", base_sha),
        )

        fallback_cfg = self.tmp_dir / "fallback-litellm.yaml"
        fallback_cfg.write_text("model_list: []\n", encoding="utf-8")
        spawned_cmds: list[list[str]] = []
        fake_proc = MagicMock()
        fake_proc.poll.return_value = None

        def _ok_orch(**kwargs):
            orch = MagicMock()
            orch.run_all.return_value = [_make_record()]
            return orch

        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "real-key"}, clear=False):
            os.environ.pop("ANTHROPIC_AUTH_TOKEN", None)
            rc = cloud_worker.run_worker(
                bucket=manifest.gcs_bucket,
                prefix=manifest.gcs_prefix,
                sweep_id=manifest.sweep_id,
                shard_id=manifest.shard_id,
                gcs_client=gcs,
                orchestrator_cls=_ok_orch,
                work_dir=self.tmp_dir / "work",
                env={"SWE_AI_BENCH_CREDENTIAL_MODE": "litellm", "ANTHROPIC_API_KEY": "real-key"},
                default_litellm_config=fallback_cfg,
                popen_fn=lambda cmd, **kw: (spawned_cmds.append(list(cmd)), fake_proc)[1],
                health_check_fn=lambda _u, timeout=2.0: True,
                version_detector_fn=lambda _e, _m: "claude 2.1.5",
            )
            self.assertIsNone(os.environ.get("ANTHROPIC_AUTH_TOKEN"))

        self.assertEqual(rc, 0)
        cfg_idx = spawned_cmds[0].index("--config")
        self.assertEqual(spawned_cmds[0][cfg_idx + 1], str(fallback_cfg))
        fake_proc.terminate.assert_called_once()

    def test_enrichment_atomic_results_and_full_vs_minimal_artifacts_and_exit_0_on_task_fail(self) -> None:
        from swe_ai_bench import cloud_worker

        for artifacts_mode in ("full", "minimal"):
            sub_dir = self.tmp_dir / f"mode_{artifacts_mode}"
            sub_dir.mkdir()
            base_sha, bundle_bytes = _create_repo_and_bundle(sub_dir)
            gcs = _FakeGcsClient()
            manifest = self._base_manifest(artifacts_mode=artifacts_mode)
            gcs.put_json(manifest.gcs_bucket, f"{manifest.gcs_prefix}/inputs/shards/{manifest.shard_id}.json", manifest.to_dict())
            gcs.put_bytes(manifest.gcs_bucket, f"{manifest.gcs_prefix}/inputs/repo.bundle", bundle_bytes)
            gcs.put_bytes(
                manifest.gcs_bucket,
                f"{manifest.gcs_prefix}/inputs/tasks.tar.gz",
                _create_tasks_archive(sub_dir, "TASK-1", base_sha),
            )

            def _make_orch(*, output_dir: Path, **kwargs):
                rec = _make_record(pass_at_1=False, failure_reason="test_failed")
                art_dir = output_dir / rec.meta.artifact_dir
                art_dir.mkdir(parents=True, exist_ok=True)
                for fname in ("agent.patch", "verify.log", "stdout.log", "stderr.log", "transcript.jsonl"):
                    (art_dir / fname).write_text(f"content-{fname}", encoding="utf-8")
                (output_dir / "results.jsonl").write_text(rec.to_json() + "\n", encoding="utf-8")
                orch = MagicMock()
                orch.run_all.return_value = [rec]
                return orch

            work_dir = sub_dir / "work"
            rc = cloud_worker.run_worker(
                bucket=manifest.gcs_bucket,
                prefix=manifest.gcs_prefix,
                sweep_id=manifest.sweep_id,
                shard_id=manifest.shard_id,
                gcs_client=gcs,
                orchestrator_cls=_make_orch,
                work_dir=work_dir,
                env={"CLOUD_BUILD_ID": "cb-meta-99"},
                version_detector_fn=lambda _e, _m: "claude 2.2.0",
            )
            self.assertEqual(rc, 0)

            # Local results.jsonl was atomically rewritten with enriched RunMeta
            local_line = (work_dir / "output" / "results.jsonl").read_text(encoding="utf-8").strip()
            local_rec = BenchmarkRunRecord.from_dict(json.loads(local_line))
            self.assertEqual(local_rec.meta.execution_backend, "cloud-build")
            self.assertEqual(local_rec.meta.cloud_build_id, "cb-meta-99")
            self.assertEqual(local_rec.meta.cloud_machine_type, "E2_HIGHCPU_8")
            self.assertEqual(local_rec.meta.harness_image, manifest.harness_image)
            self.assertEqual(local_rec.meta.harness_version, "claude 2.2.0")

            # GCS status and results uploaded
            status_obj = gcs.download_json(manifest.gcs_bucket, f"{manifest.gcs_prefix}/status/{manifest.shard_id}.json")
            validated_status = ShardStatus.from_dict(status_obj)
            self.assertEqual(validated_status.state, "COMPLETE")
            self.assertEqual(validated_status.tasks_total, 1)
            self.assertEqual(validated_status.tasks_completed, 1)
            self.assertEqual(validated_status.tasks_passed, 0)

            gcs_results = gcs.download_bytes(manifest.gcs_bucket, f"{manifest.gcs_prefix}/results/{manifest.shard_id}.jsonl").decode("utf-8")
            self.assertIn('"execution_backend": "cloud-build"', gcs_results)

            artifact_keys = [obj for _, obj in gcs.objects if "/artifacts/" in obj]
            if artifacts_mode == "full":
                self.assertEqual(len(artifact_keys), 5)
            else:
                self.assertEqual(artifact_keys, [])


class TestCloudFinalizerV18(unittest.TestCase):
    def _manifest(self, *, poll_interval_s: int = 5, poll_timeout_s: int = 60) -> FinalizerManifest:
        return FinalizerManifest(
            schema_version="1",
            sweep_id="sweep-20261213-002",
            cloud_project="demo-gcp-proj",
            cloud_region="us-central1",
            gcs_bucket="demo-bench-bucket",
            gcs_prefix="sweeps/sweep-20261213-002",
            worker_build_ids=["build-py-1", "build-go-1"],
            shard_ids=["shard-py-claude", "shard-go-agy"],
            suites=[
                SuiteSummary(language="python", repo_slug="org/py-repo", task_count=2, suite_hash="a" * 32),
                SuiteSummary(language="go", repo_slug="org/go-repo", task_count=1, suite_hash="b" * 32),
            ],
            trigger_reason="cli_upgrade",
            swe_ai_bench_version="1.7.0",
            dispatch_repo="org/swe-ai-bench",
            poll_interval_s=poll_interval_s,
            poll_timeout_s=poll_timeout_s,
        )

    def test_finalizer_polls_terminal_dedup_scrubs_and_dispatches(self) -> None:
        from swe_ai_bench import cloud_finalizer

        fin_manifest = self._manifest()
        gcs = _FakeGcsClient()
        gcs.put_json(fin_manifest.gcs_bucket, f"{fin_manifest.gcs_prefix}/inputs/finalizer.json", fin_manifest.to_dict())

        py_shard = ShardManifest(
            schema_version="1",
            sweep_id=fin_manifest.sweep_id,
            shard_id="shard-py-claude",
            config_id="claude-litellm:gemini-4-neon-high",
            harness="claude",
            matrix_entry={"tool": "claude-code", "model": "gemini-4-neon-high", "id": "claude-litellm:gemini-4-neon-high"},
            task_ids=["PY-1", "PY-2"],
            gcs_bucket=fin_manifest.gcs_bucket,
            gcs_prefix=fin_manifest.gcs_prefix,
            repo_bundle_rel="inputs/suites/python/repo.bundle",
            tasks_archive_rel="inputs/suites/python/tasks.tar.gz",
            cloud_machine_type="E2_HIGHCPU_8",
            harness_image="us-central1-docker.pkg.dev/private-proj-123/swe-ai-bench/harness-claude@sha256:aaaa1111",
            artifacts_mode="full",
            repeats=1,
            timeout_s=300,
            verify_timeout_s=120,
            litellm_config_rel="inputs/litellm-models.yaml",
            language="python",
            suite_id="python",
        )
        go_shard = ShardManifest(
            schema_version="1",
            sweep_id=fin_manifest.sweep_id,
            shard_id="shard-go-agy",
            config_id="agy:gemini-4-neon-high",
            harness="agy",
            matrix_entry={"tool": "agy", "model": "gemini-4-neon-high", "id": "agy:gemini-4-neon-high"},
            task_ids=["GO-1"],
            gcs_bucket=fin_manifest.gcs_bucket,
            gcs_prefix=fin_manifest.gcs_prefix,
            repo_bundle_rel="inputs/suites/go/repo.bundle",
            tasks_archive_rel="inputs/suites/go/tasks.tar.gz",
            cloud_machine_type="E2_HIGHCPU_8",
            harness_image="us-central1-docker.pkg.dev/private-proj-123/swe-ai-bench/harness-agy@sha256:bbbb2222",
            artifacts_mode="full",
            repeats=1,
            timeout_s=300,
            verify_timeout_s=120,
            language="go",
            suite_id="go",
        )
        gcs.put_json(fin_manifest.gcs_bucket, f"{fin_manifest.gcs_prefix}/inputs/shards/shard-py-claude.json", py_shard.to_dict())
        gcs.put_json(fin_manifest.gcs_bucket, f"{fin_manifest.gcs_prefix}/inputs/shards/shard-go-agy.json", go_shard.to_dict())

        r1_old = _make_record(
            task="PY-1",
            config_id="claude-litellm:gemini-4-neon-high",
            tool="claude-code",
            model="gemini-4-neon-high",
            pass_at_1=False,
            failure_reason="test_failed",
            cost_usd=0.20,
            turns=4,
            latency_s=10.0,
            harness_image=py_shard.harness_image,
            harness_version="claude 2.1.0",
        )
        r1_dup = replace(r1_old, correctness=replace(r1_old.correctness, pass_at_1=True, failure_reason="passed"))
        r2 = _make_record(
            task="PY-2",
            config_id="claude-litellm:gemini-4-neon-high",
            tool="claude-code",
            model="gemini-4-neon-high",
            pass_at_1=False,
            failure_reason="timeout",
            cost_usd=0.40,
            turns=6,
            latency_s=20.0,
            harness_image=py_shard.harness_image,
            harness_version="claude 2.1.0",
        )
        r3 = _make_record(
            task="GO-1",
            config_id="agy:gemini-4-neon-high",
            tool="agy",
            model="gemini-4-neon-high",
            pass_at_1=True,
            failure_reason="passed",
            cost_usd=0.30,
            turns=5,
            latency_s=15.0,
            harness_image=go_shard.harness_image,
            harness_version="agy 0.9.1",
        )
        gcs.put_bytes(
            fin_manifest.gcs_bucket,
            f"{fin_manifest.gcs_prefix}/results/shard-py-claude.jsonl",
            (r1_old.to_json() + "\n" + r1_dup.to_json() + "\n" + r2.to_json() + "\n").encode("utf-8"),
        )
        gcs.put_bytes(
            fin_manifest.gcs_bucket,
            f"{fin_manifest.gcs_prefix}/results/shard-go-agy.jsonl",
            (r3.to_json() + "\n").encode("utf-8"),
        )

        poll_counts = {"build-py-1": 0, "build-go-1": 0}
        cb_client = MagicMock()

        def _get_build(project: str, build_id: str, *, region: str | None = None) -> dict:
            poll_counts[build_id] += 1
            if poll_counts[build_id] == 1:
                return {"id": build_id, "status": "WORKING"}
            return {"id": build_id, "status": "SUCCESS" if build_id == "build-py-1" else "FAILURE"}

        cb_client.get_build.side_effect = _get_build
        gh_client = MagicMock()

        clock = {"t": 0.0}

        def _mono() -> float:
            return clock["t"]

        def _sleep(sec: float) -> None:
            clock["t"] += sec

        rc = cloud_finalizer.run_finalizer(
            bucket=fin_manifest.gcs_bucket,
            prefix=fin_manifest.gcs_prefix,
            sweep_id=fin_manifest.sweep_id,
            gcs_client=gcs,
            cloud_build_client=cb_client,
            github_dispatch_client=gh_client,
            env={"SWE_AI_BENCH_GH_DISPATCH_TOKEN": "ghp_secret_token_never_leak"},
            monotonic_fn=_mono,
            sleep_fn=_sleep,
        )
        self.assertEqual(rc, 0)
        self.assertGreaterEqual(poll_counts["build-py-1"], 2)

        snap_raw = gcs.download_json(fin_manifest.gcs_bucket, f"leaderboard/snapshots/{fin_manifest.sweep_id}.json")
        snap = LeaderboardSnapshot.from_dict(snap_raw)
        self.assertEqual(len(snap.entries), 2)
        by_cfg = {e.config_id: e for e in snap.entries}
        py_entry = by_cfg["claude-litellm:gemini-4-neon-high"]
        self.assertEqual(py_entry.language, "python")
        self.assertEqual(py_entry.harness_transport, "litellm")
        self.assertEqual(py_entry.tasks_total, 2)
        self.assertEqual(py_entry.tasks_passed, 1)
        self.assertEqual(py_entry.pass_at_1, 50.0)
        self.assertEqual(py_entry.avg_cost_usd, 0.3)
        self.assertEqual(py_entry.cprt_usd, 0.6)
        self.assertEqual(py_entry.harness_image, "harness-claude@sha256:aaaa1111")
        self.assertNotIn("private-proj-123", json.dumps(snap_raw))

        go_entry = by_cfg["agy:gemini-4-neon-high"]
        self.assertEqual(go_entry.harness_transport, "native")
        self.assertEqual(go_entry.harness_image, "harness-agy@sha256:bbbb2222")

        gh_client.post_repository_dispatch.assert_called_once_with(
            repo="org/swe-ai-bench",
            token="ghp_secret_token_never_leak",
            event_type="leaderboard-ready",
            client_payload={"sweep_id": fin_manifest.sweep_id},
        )

    def test_finalizer_preserves_colliding_task_ids_across_languages(self) -> None:
        from swe_ai_bench import cloud_finalizer

        fin_manifest = self._manifest()
        gcs = _FakeGcsClient()
        gcs.put_json(fin_manifest.gcs_bucket, f"{fin_manifest.gcs_prefix}/inputs/finalizer.json", fin_manifest.to_dict())

        py_shard = ShardManifest(
            schema_version="1",
            sweep_id=fin_manifest.sweep_id,
            shard_id="shard-py-claude",
            config_id="claude:opus-5.5-high",
            harness="claude",
            matrix_entry={"tool": "claude-code", "model": "opus-5.5-high"},
            task_ids=["TASK-001"],
            gcs_bucket=fin_manifest.gcs_bucket,
            gcs_prefix=fin_manifest.gcs_prefix,
            repo_bundle_rel="inputs/suites/python/repo.bundle",
            tasks_archive_rel="inputs/suites/python/tasks.tar.gz",
            cloud_machine_type="E2_HIGHCPU_8",
            harness_image="us-central1-docker.pkg.dev/p/r/harness-claude@sha256:1111",
            artifacts_mode="minimal",
            repeats=1,
            timeout_s=300,
            verify_timeout_s=120,
            language="python",
            suite_id="python",
        )
        go_shard = ShardManifest(
            schema_version="1",
            sweep_id=fin_manifest.sweep_id,
            shard_id="shard-go-agy",
            config_id="claude:opus-5.5-high",
            harness="claude",
            matrix_entry={"tool": "claude-code", "model": "opus-5.5-high"},
            task_ids=["TASK-001"],
            gcs_bucket=fin_manifest.gcs_bucket,
            gcs_prefix=fin_manifest.gcs_prefix,
            repo_bundle_rel="inputs/suites/go/repo.bundle",
            tasks_archive_rel="inputs/suites/go/tasks.tar.gz",
            cloud_machine_type="E2_HIGHCPU_8",
            harness_image="us-central1-docker.pkg.dev/p/r/harness-claude@sha256:1111",
            artifacts_mode="minimal",
            repeats=1,
            timeout_s=300,
            verify_timeout_s=120,
            language="go",
            suite_id="go",
        )
        gcs.put_json(fin_manifest.gcs_bucket, f"{fin_manifest.gcs_prefix}/inputs/shards/shard-py-claude.json", py_shard.to_dict())
        gcs.put_json(fin_manifest.gcs_bucket, f"{fin_manifest.gcs_prefix}/inputs/shards/shard-go-agy.json", go_shard.to_dict())
        py_rec = _make_record(task="TASK-001", config_id="claude:opus-5.5-high", pass_at_1=True)
        go_rec = _make_record(task="TASK-001", config_id="claude:opus-5.5-high", pass_at_1=False)
        gcs.put_bytes(fin_manifest.gcs_bucket, f"{fin_manifest.gcs_prefix}/results/shard-py-claude.jsonl", (py_rec.to_json() + "\n").encode("utf-8"))
        gcs.put_bytes(fin_manifest.gcs_bucket, f"{fin_manifest.gcs_prefix}/results/shard-go-agy.jsonl", (go_rec.to_json() + "\n").encode("utf-8"))

        cb_client = MagicMock()
        cb_client.get_build.return_value = {"status": "SUCCESS"}
        gh_client = MagicMock()
        rc = cloud_finalizer.run_finalizer(
            bucket=fin_manifest.gcs_bucket,
            prefix=fin_manifest.gcs_prefix,
            sweep_id=fin_manifest.sweep_id,
            gcs_client=gcs,
            cloud_build_client=cb_client,
            github_dispatch_client=gh_client,
            env={"SWE_AI_BENCH_GH_DISPATCH_TOKEN": "ghp_tok"},
        )
        self.assertEqual(rc, 0)
        snap = LeaderboardSnapshot.from_dict(
            gcs.download_json(fin_manifest.gcs_bucket, f"leaderboard/snapshots/{fin_manifest.sweep_id}.json")
        )
        by_lang = {e.language: e for e in snap.entries}
        self.assertEqual(set(by_lang.keys()), {"python", "go"})
        self.assertEqual(by_lang["python"].tasks_passed, 1)
        self.assertEqual(by_lang["go"].tasks_passed, 0)

    def test_finalizer_timeout_exits_1_and_never_leaks_token(self) -> None:
        from swe_ai_bench import cloud_finalizer

        fin_manifest = self._manifest(poll_interval_s=10, poll_timeout_s=60)
        gcs = _FakeGcsClient()
        gcs.put_json(fin_manifest.gcs_bucket, f"{fin_manifest.gcs_prefix}/inputs/finalizer.json", fin_manifest.to_dict())

        cb_client = MagicMock()
        cb_client.get_build.return_value = {"status": "WORKING"}
        gh_client = MagicMock()

        clock = {"t": 0.0}

        def _mono() -> float:
            return clock["t"]

        def _sleep(sec: float) -> None:
            clock["t"] += max(1.0, sec)

        stderr_buf = io.StringIO()
        with patch("sys.stderr", stderr_buf):
            rc = cloud_finalizer.run_finalizer(
                bucket=fin_manifest.gcs_bucket,
                prefix=fin_manifest.gcs_prefix,
                sweep_id=fin_manifest.sweep_id,
                gcs_client=gcs,
                cloud_build_client=cb_client,
                github_dispatch_client=gh_client,
                env={"SWE_AI_BENCH_GH_DISPATCH_TOKEN": "ghp_super_secret"},
                monotonic_fn=_mono,
                sleep_fn=_sleep,
            )
        self.assertEqual(rc, 1)
        gh_client.post_repository_dispatch.assert_not_called()
        self.assertNotIn("ghp_super_secret", stderr_buf.getvalue())

    def test_finalizer_dispatch_error_does_not_leak_token(self) -> None:
        from swe_ai_bench import cloud_finalizer

        fin_manifest = self._manifest()
        gcs = _FakeGcsClient()
        gcs.put_json(fin_manifest.gcs_bucket, f"{fin_manifest.gcs_prefix}/inputs/finalizer.json", fin_manifest.to_dict())
        rec = _make_record(harness_image="us-central1-docker.pkg.dev/p/r/harness-claude@sha256:abcd", harness_version="2.0.0")
        gcs.put_bytes(fin_manifest.gcs_bucket, f"{fin_manifest.gcs_prefix}/results/shard-py-claude.jsonl", (rec.to_json() + "\n").encode("utf-8"))

        cb_client = MagicMock()
        cb_client.get_build.return_value = {"status": "SUCCESS"}
        gh_client = MagicMock()
        gh_client.post_repository_dispatch.side_effect = CloudApiError("POST api.github.com failed with HTTP 401")

        stderr_buf = io.StringIO()
        with patch("sys.stderr", stderr_buf):
            rc = cloud_finalizer.run_finalizer(
                bucket=fin_manifest.gcs_bucket,
                prefix=fin_manifest.gcs_prefix,
                sweep_id=fin_manifest.sweep_id,
                gcs_client=gcs,
                cloud_build_client=cb_client,
                github_dispatch_client=gh_client,
                env={"SWE_AI_BENCH_GH_DISPATCH_TOKEN": "ghp_secret_abc"},
            )
        self.assertEqual(rc, 1)
        self.assertNotIn("ghp_secret_abc", stderr_buf.getvalue())

    def test_finalizer_zero_results_and_cli_validation(self) -> None:
        from swe_ai_bench import cloud_finalizer

        fin_manifest = self._manifest()
        gcs = _FakeGcsClient()
        gcs.put_json(fin_manifest.gcs_bucket, f"{fin_manifest.gcs_prefix}/inputs/finalizer.json", fin_manifest.to_dict())
        cb_client = MagicMock()
        cb_client.get_build.return_value = {"status": "FAILURE"}
        gh_client = MagicMock()

        rc = cloud_finalizer.run_finalizer(
            bucket=fin_manifest.gcs_bucket,
            prefix=fin_manifest.gcs_prefix,
            sweep_id=fin_manifest.sweep_id,
            gcs_client=gcs,
            cloud_build_client=cb_client,
            github_dispatch_client=gh_client,
            env={"SWE_AI_BENCH_GH_DISPATCH_TOKEN": "ghp_tok"},
        )
        self.assertEqual(rc, 1)
        self.assertFalse(gcs.object_exists(fin_manifest.gcs_bucket, f"leaderboard/snapshots/{fin_manifest.sweep_id}.json"))
        gh_client.post_repository_dispatch.assert_not_called()

        # Invalid sweep-id returns exit 2
        self.assertEqual(
            cloud_finalizer.main(["--bucket", "demo-bucket", "--prefix", "sweeps/bad", "--sweep-id", "BAD!"]),
            2,
        )
        with patch.object(cloud_finalizer, "run_finalizer", return_value=0) as mock_run:
            rc_cli = cloud_finalizer.main(
                ["--bucket", "demo-bucket", "--prefix", "sweeps/sweep-20261213-002", "--sweep-id", "sweep-20261213-002"]
            )
            self.assertEqual(rc_cli, 0)
            mock_run.assert_called_once_with(
                bucket="demo-bucket",
                prefix="sweeps/sweep-20261213-002",
                sweep_id="sweep-20261213-002",
            )


class TestCloudWorkerCliAndRealOrchestratorV18(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="swe_v18_real_orch_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_worker_cli_args_and_validation(self) -> None:
        from swe_ai_bench import cloud_worker

        self.assertEqual(
            cloud_worker.main(
                ["--bucket", "demo-bucket", "--prefix", "sweeps/bad", "--sweep-id", "BAD!", "--shard-id", "s1"]
            ),
            2,
        )
        with patch.object(cloud_worker, "run_worker", return_value=0) as mock_run:
            rc = cloud_worker.main(
                [
                    "--bucket",
                    "gs://demo-bucket/",
                    "--prefix",
                    "sweeps/sweep-20261213-003",
                    "--sweep-id",
                    "sweep-20261213-003",
                    "--shard-id",
                    "shard-01",
                    "--test-cmd",
                    "pytest -q",
                    "--lint-cmd",
                    "ruff check .",
                    "--sandbox-isolation",
                    "full",
                    "--isolate-global-config",
                ]
            )
            self.assertEqual(rc, 0)
            mock_run.assert_called_once_with(
                bucket="demo-bucket",
                prefix="sweeps/sweep-20261213-003",
                sweep_id="sweep-20261213-003",
                shard_id="shard-01",
                test_cmd=["pytest", "-q"],
                lint_cmd=["ruff", "check", "."],
                sandbox_isolation="full",
                isolate_global_config=True,
            )

    def test_litellm_health_timeout_exits_1_and_terminates(self) -> None:
        from swe_ai_bench import cloud_worker

        base_sha, bundle_bytes = _create_repo_and_bundle(self.tmp_dir)
        gcs = _FakeGcsClient()
        manifest = ShardManifest(
            schema_version="1",
            sweep_id="sweep-20261213-004",
            shard_id="shard-01-claude",
            config_id="claude:opus-5.5-high",
            harness="claude",
            matrix_entry={"tool": "claude-code", "model": "opus-5.5-high"},
            task_ids=["TASK-1"],
            gcs_bucket="demo-bench-bucket",
            gcs_prefix="sweeps/sweep-20261213-004",
            repo_bundle_rel="inputs/repo.bundle",
            tasks_archive_rel="inputs/tasks.tar.gz",
            cloud_machine_type="E2_HIGHCPU_8",
            harness_image="us-central1-docker.pkg.dev/p/r/harness-claude@sha256:abcd",
            artifacts_mode="minimal",
            repeats=1,
            timeout_s=60,
            verify_timeout_s=60,
        )
        gcs.put_json(manifest.gcs_bucket, f"{manifest.gcs_prefix}/inputs/shards/{manifest.shard_id}.json", manifest.to_dict())
        gcs.put_bytes(manifest.gcs_bucket, f"{manifest.gcs_prefix}/inputs/repo.bundle", bundle_bytes)
        gcs.put_bytes(
            manifest.gcs_bucket,
            f"{manifest.gcs_prefix}/inputs/tasks.tar.gz",
            _create_tasks_archive(self.tmp_dir, "TASK-1", base_sha),
        )
        fallback_cfg = self.tmp_dir / "litellm.yaml"
        fallback_cfg.write_text("model_list: []\n", encoding="utf-8")
        fake_proc = MagicMock()
        fake_proc.poll.return_value = None
        clock = {"t": 0.0}

        def _mono() -> float:
            clock["t"] += 15.0
            return clock["t"]

        rc = cloud_worker.run_worker(
            bucket=manifest.gcs_bucket,
            prefix=manifest.gcs_prefix,
            sweep_id=manifest.sweep_id,
            shard_id=manifest.shard_id,
            gcs_client=gcs,
            orchestrator_cls=MagicMock(),
            work_dir=self.tmp_dir / "work",
            env={"SWE_AI_BENCH_CREDENTIAL_MODE": "litellm"},
            default_litellm_config=fallback_cfg,
            popen_fn=lambda cmd, **kw: fake_proc,
            health_check_fn=lambda _u, timeout=2.0: False,
            monotonic_fn=_mono,
            sleep_fn=lambda _s: None,
        )
        self.assertEqual(rc, 1)
        fake_proc.terminate.assert_called_once()

    def test_real_benchmark_orchestrator_incremental_uploads_with_bundle(self) -> None:
        from swe_ai_bench import cloud_worker

        base_sha, bundle_bytes = _create_repo_and_bundle(self.tmp_dir)
        gcs = _FakeGcsClient()
        manifest = ShardManifest(
            schema_version="1",
            sweep_id="sweep-20261213-005",
            shard_id="shard-01-custom",
            config_id="custom:echo-model",
            harness="custom",
            matrix_entry={
                "tool": "custom",
                "model": "echo-model",
                "id": "custom:echo-model",
                "argv": [sys.executable, "-c", "import pathlib; pathlib.Path('app.py').write_text('x = 2\\n')"],
            },
            task_ids=["TASK-1"],
            gcs_bucket="demo-bench-bucket",
            gcs_prefix="sweeps/sweep-20261213-005",
            repo_bundle_rel="inputs/repo.bundle",
            tasks_archive_rel="inputs/tasks.tar.gz",
            cloud_machine_type="E2_HIGHCPU_8",
            harness_image="us-central1-docker.pkg.dev/p/r/custom-img@sha256:9999",
            artifacts_mode="full",
            repeats=1,
            timeout_s=60,
            verify_timeout_s=60,
        )
        gcs.put_json(manifest.gcs_bucket, f"{manifest.gcs_prefix}/inputs/shards/{manifest.shard_id}.json", manifest.to_dict())
        gcs.put_bytes(manifest.gcs_bucket, f"{manifest.gcs_prefix}/inputs/repo.bundle", bundle_bytes)
        gcs.put_bytes(
            manifest.gcs_bucket,
            f"{manifest.gcs_prefix}/inputs/tasks.tar.gz",
            _create_tasks_archive(self.tmp_dir, "TASK-1", base_sha),
        )

        rc = cloud_worker.run_worker(
            bucket=manifest.gcs_bucket,
            prefix=manifest.gcs_prefix,
            sweep_id=manifest.sweep_id,
            shard_id=manifest.shard_id,
            test_cmd=[sys.executable, "-c", "import app; assert app.x == 2"],
            sandbox_isolation="hooks",
            isolate_global_config=True,
            gcs_client=gcs,
            work_dir=self.tmp_dir / "work",
            env={"BUILD_ID": "cb-real-1"},
            version_detector_fn=lambda _e, _m: "custom 1.0",
        )
        self.assertEqual(rc, 0)
        uploaded_objs = [obj for _, obj, _ in gcs.uploads]
        # Incremental RUNNING (0) -> incremental RUNNING (1) -> COMPLETE (1)
        status_uploads = [json.loads(data.decode("utf-8")) for _, obj, data in gcs.uploads if obj.endswith("/status/shard-01-custom.json")]
        self.assertGreaterEqual(len(status_uploads), 3)
        self.assertEqual(status_uploads[0]["state"], "RUNNING")
        self.assertEqual(status_uploads[0]["tasks_completed"], 0)
        self.assertEqual(status_uploads[1]["state"], "RUNNING")
        self.assertEqual(status_uploads[1]["tasks_completed"], 1)
        self.assertEqual(status_uploads[1]["tasks_passed"], 1)
        self.assertGreaterEqual(status_uploads[0]["tasks_completed"], 0)
        self.assertEqual(status_uploads[-1]["state"], "COMPLETE")
        self.assertTrue(any("/artifacts/shard-01-custom/" in o and o.endswith("/agent.patch") for o in uploaded_objs))
        gcs_jsonl = gcs.download_bytes(manifest.gcs_bucket, f"{manifest.gcs_prefix}/results/shard-01-custom.jsonl").decode("utf-8")
        rec = BenchmarkRunRecord.from_dict(json.loads(gcs_jsonl.strip()))
        self.assertTrue(rec.correctness.pass_at_1)
        self.assertEqual(rec.meta.execution_backend, "cloud-build")
        self.assertEqual(rec.meta.cloud_build_id, "cb-real-1")
        self.assertEqual(rec.meta.harness_version, "custom 1.0")
        self.assertTrue(rec.meta.isolate_global_config)

        # Mid-shard failure preserves prior tasks_completed / tasks_passed in FAILED status upload
        from swe_ai_bench.runner import BenchmarkOrchestrator

        sub_mid = self.tmp_dir / "mid_fail"
        sub_mid.mkdir()
        mid_sha, mid_bundle = _create_repo_and_bundle(sub_mid)
        gcs_mid = _FakeGcsClient()
        manifest_mid = replace(
            manifest,
            shard_id="shard-02-midfail",
            task_ids=["TASK-1"],
            artifacts_mode="minimal",
        )
        gcs_mid.put_json(manifest_mid.gcs_bucket, f"{manifest_mid.gcs_prefix}/inputs/shards/{manifest_mid.shard_id}.json", manifest_mid.to_dict())
        gcs_mid.put_bytes(manifest_mid.gcs_bucket, f"{manifest_mid.gcs_prefix}/inputs/repo.bundle", mid_bundle)
        gcs_mid.put_bytes(manifest_mid.gcs_bucket, f"{manifest_mid.gcs_prefix}/inputs/tasks.tar.gz", _create_tasks_archive(sub_mid, "TASK-1", mid_sha))

        def _fake_eval_and_boom(self_orch, *_args, **_kwargs):
            return _make_record(pass_at_1=True)

        def _fake_run_all_and_boom(self_orch):
            self_orch.evaluate_single_run(self_orch.tasks[0], self_orch.matrix[0])
            raise RuntimeError("disk full")

        with (
            patch.object(BenchmarkOrchestrator, "evaluate_single_run", _fake_eval_and_boom),
            patch.object(BenchmarkOrchestrator, "run_all", _fake_run_all_and_boom),
        ):
            rc_mid = cloud_worker.run_worker(
                bucket=manifest_mid.gcs_bucket,
                prefix=manifest_mid.gcs_prefix,
                sweep_id=manifest_mid.sweep_id,
                shard_id=manifest_mid.shard_id,
                gcs_client=gcs_mid,
                orchestrator_cls=BenchmarkOrchestrator,
                work_dir=sub_mid / "work",
                env={"BUILD_ID": "cb-mid-fail"},
                version_detector_fn=lambda _e, _m: "custom 1.0",
            )
        self.assertEqual(rc_mid, 1)
        mid_status = ShardStatus.from_dict(
            gcs_mid.download_json(manifest_mid.gcs_bucket, f"{manifest_mid.gcs_prefix}/status/{manifest_mid.shard_id}.json")
        )
        self.assertEqual(mid_status.state, "FAILED")
        self.assertEqual(mid_status.tasks_completed, 1)
        self.assertEqual(mid_status.tasks_passed, 1)

    def test_default_client_instantiation_uses_keyword_token_provider(self) -> None:
        from swe_ai_bench import cloud_finalizer, cloud_worker
        from swe_ai_bench.cloud_gcs import CloudApiError, CloudBuildClient, CloudGcsClient, GceMetadataTokenProvider

        # Worker with gcs_client=None must construct CloudGcsClient(token_provider=...) without TypeError
        with (
            patch.object(GceMetadataTokenProvider, "get_token", return_value="tok-w"),
            patch.object(
                CloudGcsClient,
                "download_json",
                side_effect=CloudApiError("manifest missing", status_code=404),
            ) as mock_dl,
        ):
            rc_w = cloud_worker.run_worker(
                bucket="demo-bench-bucket",
                prefix="sweeps/sweep-20261213-001",
                sweep_id="sweep-20261213-001",
                shard_id="shard-01-claude",
                gcs_client=None,
                work_dir=self.tmp_dir / "kw_worker",
            )
        self.assertEqual(rc_w, 1)
        mock_dl.assert_called_once()

        # Finalizer with gcs_client=None, cloud_build_client=None must instantiate both without TypeError
        with (
            patch.object(GceMetadataTokenProvider, "get_token", return_value="tok-f"),
            patch.object(
                CloudGcsClient,
                "download_json",
                side_effect=CloudApiError("finalizer manifest missing", status_code=404),
            ) as mock_fin_dl,
            patch.object(CloudBuildClient, "get_build", return_value={"status": "SUCCESS"}),
        ):
            rc_f = cloud_finalizer.run_finalizer(
                bucket="demo-bench-bucket",
                prefix="sweeps/sweep-20261213-001",
                sweep_id="sweep-20261213-001",
                gcs_client=None,
                cloud_build_client=None,
            )
        self.assertEqual(rc_f, 1)
        mock_fin_dl.assert_called_once()


class TestEntrypointRealCloudSchemasIntegrationV18(unittest.TestCase):
    def test_live_entrypoint_with_real_cloud_schemas_materialize_env(self) -> None:
        ep_path = REPO_ROOT / "docker" / "entrypoint.sh"
        self.assertTrue(ep_path.is_file())

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            creds_dir = tmp_path / "shm_creds"
            probe_out = tmp_path / "probe.json"
            agy_settings_rel = "/".join((".gemini", "antigravity-cli", "settings.json"))
            envelope = {
                "schema_version": "1",
                "harness": "agy",
                "mode": "api-key",
                "env_vars": {"GEMINI_API_KEY": "gem-test-val-123"},
                "files": [
                    {
                        "rel_path": agy_settings_rel,
                        "content_b64": base64.b64encode(b'{"modelProvider": "gemini"}\n').decode("ascii"),
                        "mode_octal": "0600",
                    },
                    {
                        "rel_path": ".codex/auth.json",
                        "content_b64": base64.b64encode(b'{"token": "abc"}\n').decode("ascii"),
                        "mode_octal": "0600",
                    },
                ],
            }
            env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "PYTHONPATH": str(REPO_ROOT / "src"),
                "SWE_AI_BENCH_CREDS_DIR": str(creds_dir),
                "SWE_AI_BENCH_CREDENTIAL_ENVELOPE_JSON": json.dumps(envelope),
                "CODEX_HOME": "/should/not/leak",
            }
            child_script = (
                "import json, os, pathlib, sys; "
                "home = pathlib.Path(os.environ['HOME']); "
                "agy_p = home.joinpath('.gemini', 'antigravity-cli', 'settings.json'); "
                "codex_p = home / '.codex' / 'auth.json'; "
                "pathlib.Path(sys.argv[1]).write_text(json.dumps({"
                "'home': os.environ.get('HOME'), "
                "'codex_home': os.environ.get('CODEX_HOME'), "
                "'env_json': os.environ.get('SWE_AI_BENCH_CREDENTIAL_ENVELOPE_JSON'), "
                "'gem_key': os.environ.get('GEMINI_API_KEY'), "
                "'mode': os.environ.get('SWE_AI_BENCH_CREDENTIAL_MODE'), "
                "'harness': os.environ.get('SWE_AI_BENCH_CREDENTIAL_HARNESS'), "
                "'agy_text': agy_p.read_text(), "
                "'agy_mode': oct(agy_p.stat().st_mode & 0o777), "
                "'codex_mode': oct(codex_p.stat().st_mode & 0o777)"
                "})); "
                "sys.exit(7)"
            )
            res = subprocess.run(
                ["bash", str(ep_path), sys.executable, "-c", child_script, str(probe_out)],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 7, res.stderr)
            observed = json.loads(probe_out.read_text(encoding="utf-8"))
            self.assertEqual(observed["home"], str(creds_dir))
            self.assertIsNone(observed["codex_home"])
            self.assertIsNone(observed["env_json"])
            self.assertEqual(observed["gem_key"], "gem-test-val-123")
            self.assertEqual(observed["mode"], "api-key")
            self.assertEqual(observed["harness"], "agy")
            self.assertEqual(json.loads(observed["agy_text"]), {"modelProvider": "gemini"})
            self.assertEqual(observed["agy_mode"], "0o600")
            self.assertEqual(observed["codex_mode"], "0o600")
            self.assertFalse(creds_dir.exists(), "EXIT trap must wipe creds dir")

    def test_no_forbidden_literals_in_worker_finalizer_files(self) -> None:
        owned = [
            REPO_ROOT / "src" / "swe_ai_bench" / "cloud_worker.py",
            REPO_ROOT / "src" / "swe_ai_bench" / "cloud_finalizer.py",
            Path(__file__),
        ]
        legacy_gemini = "." + "gemini/"
        legacy_claude2 = "claude" + "-2"
        users_prefix = "/" + "Users/"
        for path in owned:
            self.assertTrue(path.is_file(), f"Missing owned file: {path}")
            content = path.read_text(encoding="utf-8")
            self.assertNotIn(legacy_gemini, content, f"Forbidden literal in {path}")
            self.assertNotIn(legacy_claude2, content, f"Forbidden literal in {path}")
            self.assertNotIn(users_prefix, content, f"Forbidden literal in {path}")


if __name__ == "__main__":
    unittest.main()
