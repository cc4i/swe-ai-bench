"""TDD tests for v1.8.0 Cloud Build schemas, models, sandbox auth allowlist, stdlib GCS client, and Mermaid lint."""

from __future__ import annotations

import base64
from email.message import Message
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import urllib.error

from swe_ai_bench.models import (
    BenchmarkRunRecord,
    MatrixEntry,
    RunMeta,
    normalize_canonical_harness,
)
import swe_ai_bench.runner as runner_mod
from swe_ai_bench.sandbox import _AGY_ALLOWLISTED_AUTH_FILES, IsolatedGlobalAgentEnv

REPO_ROOT = Path(__file__).resolve().parent.parent
CHECK_DOCS_CHAIN_PATH = REPO_ROOT / ".sdlc" / "scripts" / "check_docs_chain.py"


def _load_check_docs_chain():
    spec = importlib.util.spec_from_file_location("check_docs_chain_mod", CHECK_DOCS_CHAIN_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["check_docs_chain_mod"] = mod
    spec.loader.exec_module(mod)
    return mod


class _FakeHTTPResponse:
    def __init__(self, status: int, body: bytes) -> None:
        self.status = status
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        return None


def _http_error(url: str, code: int, body: bytes = b"{}") -> urllib.error.HTTPError:
    return urllib.error.HTTPError(url, code, f"HTTP {code}", Message(), io.BytesIO(body))


class TestModelsAndSandboxV18(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="swe_v18_models_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_matrix_entry_and_run_meta_defaults_and_legacy_decoding(self) -> None:
        entry = MatrixEntry(tool="claude-code", model="claude-opus-5-5")
        self.assertIsNone(entry.image)
        self.assertIsNone(entry.machine_type)
        self.assertIsNone(entry.cloud_secret)

        custom_entry = MatrixEntry(
            tool="custom",
            model="my-model",
            image="us-central1-docker.pkg.dev/demo-proj/swe-ai-bench/custom-runner@sha256:abc123",
            machine_type="E2_HIGHCPU_32",
            cloud_secret="my-custom-secret",
        )
        self.assertEqual(custom_entry.machine_type, "E2_HIGHCPU_32")
        self.assertEqual(custom_entry.cloud_secret, "my-custom-secret")

        meta = RunMeta(
            repo_path="/tmp/repo",
            base_commit="abc123",
            task="TASK-1",
            tool="claude",
            model="claude-opus-5-5",
        )
        self.assertEqual(meta.execution_backend, "local")
        self.assertIsNone(meta.cloud_build_id)
        self.assertIsNone(meta.cloud_machine_type)
        self.assertIsNone(meta.harness_image)
        self.assertIsNone(meta.harness_version)
        self.assertEqual(runner_mod.HARNESS_SCHEMA_VERSION, "2026-12-12.v1.6")

        legacy_payload = {
            "benchmark_run_id": "run-1",
            "timestamp": "2026-12-12T00:00:00Z",
            "meta": {
                "repo_path": "/tmp/repo",
                "base_commit": "abc123",
                "task": "TASK-1",
                "tool": "claude",
                "model": "claude-opus-5-5",
            },
            "correctness": {
                "pass_at_1": True,
                "tests_passed": 3,
                "tests_failed": 0,
                "regression_delta": 0,
                "verification_exit_code": 0,
            },
            "efficiency": {
                "total_turns": 2,
                "patch_application_failures": 0,
                "files_inspected": 2,
                "files_edited": 1,
                "file_relevance_precision": 0.5,
                "error_self_correction_ratio": 1.0,
            },
            "economics": {
                "prompt_tokens": 1000,
                "completion_tokens": 100,
                "token_in_out_ratio": 10.0,
                "wall_clock_seconds": 5.0,
                "timed_out": False,
                "estimated_cost_usd": 0.01,
            },
            "hygiene": {
                "lines_added": 5,
                "lines_deleted": 1,
                "ground_truth_lines_changed": 6,
                "diff_churn_score": 1.0,
                "dependency_hallucination_count": 0,
                "new_linter_warnings": 0,
            },
        }
        rec = BenchmarkRunRecord.from_dict(legacy_payload)
        self.assertEqual(rec.meta.execution_backend, "local")
        self.assertIsNone(rec.meta.cloud_build_id)

        cloud_payload = dict(legacy_payload)
        cloud_payload["meta"] = {
            **legacy_payload["meta"],
            "execution_backend": "cloud-build",
            "cloud_build_id": "build-123",
            "cloud_machine_type": "E2_HIGHCPU_8",
            "harness_image": "harness-claude@sha256:" + ("a" * 64),
            "harness_version": "claude 1.2.3",
        }
        cloud_rec = BenchmarkRunRecord.from_dict(cloud_payload)
        self.assertEqual(cloud_rec.meta.execution_backend, "cloud-build")
        self.assertEqual(cloud_rec.meta.cloud_build_id, "build-123")
        self.assertEqual(cloud_rec.meta.cloud_machine_type, "E2_HIGHCPU_8")
        self.assertEqual(cloud_rec.meta.harness_version, "claude 1.2.3")

    def test_normalize_canonical_harness(self) -> None:
        self.assertEqual(normalize_canonical_harness("antigravity"), "agy")
        self.assertEqual(normalize_canonical_harness("agy"), "agy")
        self.assertEqual(normalize_canonical_harness(" AGY "), "agy")
        self.assertEqual(normalize_canonical_harness("claude-code"), "claude")
        self.assertEqual(normalize_canonical_harness("claude"), "claude")
        self.assertEqual(normalize_canonical_harness("codex"), "codex")
        self.assertEqual(normalize_canonical_harness("codex-cli"), "codex")
        self.assertEqual(normalize_canonical_harness("my-custom-agent"), "custom")
        self.assertEqual(normalize_canonical_harness(""), "custom")

    def test_agy_allowlist_includes_settings_json_and_isolated_env_preserves_it(self) -> None:
        settings_rel = "/".join((".gemini", "antigravity-cli", "settings.json"))
        self.assertIn(settings_rel, _AGY_ALLOWLISTED_AUTH_FILES)

        fake_home = self.tmp_dir / "home"
        cli_dir = fake_home / ".gemini" / "antigravity-cli"
        cli_dir.mkdir(parents=True)
        (cli_dir / "settings.json").write_text('{"modelProvider": "gemini"}\n', encoding="utf-8")

        with patch("swe_ai_bench.sandbox.Path.home", return_value=fake_home):
            with IsolatedGlobalAgentEnv() as iso:
                assert iso.isolated_home is not None
                copied = iso.isolated_home / settings_rel
                self.assertTrue(copied.is_file())
                self.assertEqual(stat.S_IMODE(copied.stat().st_mode), 0o600)
                self.assertEqual(json.loads(copied.read_text(encoding="utf-8")), {"modelProvider": "gemini"})

        # Symlink settings.json must be rejected
        (cli_dir / "settings.json").unlink()
        outside = self.tmp_dir / "outside.json"
        outside.write_text('{"modelProvider": "gemini"}\n', encoding="utf-8")
        os.symlink(outside, cli_dir / "settings.json")
        with patch("swe_ai_bench.sandbox.Path.home", return_value=fake_home):
            with IsolatedGlobalAgentEnv() as iso:
                assert iso.isolated_home is not None
                self.assertFalse(os.path.lexists(iso.isolated_home / settings_rel))


class TestCloudSchemasAndMaterializeEnvV18(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="swe_v18_schemas_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_credential_envelope_validation_and_strict_allowlists(self) -> None:
        from swe_ai_bench.cloud_schemas import (
            CREDENTIAL_ALLOWLISTED_REL_PATHS,
            CredentialEnvelope,
            SchemaValidationError,
        )

        settings_rel = "/".join((".gemini", "antigravity-cli", "settings.json"))
        self.assertIn(settings_rel, CREDENTIAL_ALLOWLISTED_REL_PATHS)

        payload_b64 = base64.b64encode(b'{"modelProvider":"gemini"}\n').decode("ascii")
        env = CredentialEnvelope.from_dict(
            {
                "schema_version": "1",
                "harness": "agy",
                "mode": "api-key",
                "env_vars": {"GEMINI_API_KEY": "secret-val-123"},
                "files": [
                    {
                        "rel_path": settings_rel,
                        "content_b64": payload_b64,
                        "mode_octal": "0600",
                    }
                ],
            }
        )
        self.assertEqual(env.harness, "agy")
        self.assertEqual(len(env.files), 1)

        litellm_env = CredentialEnvelope.from_dict(
            {
                "schema_version": "1",
                "harness": "claude",
                "mode": "litellm",
                "env_vars": {"GEMINI_API_KEY": "g-key"},
            }
        )
        self.assertEqual(litellm_env.mode, "litellm")

        # additionalProperties=False
        with self.assertRaises(SchemaValidationError):
            CredentialEnvelope.from_dict(
                {
                    "schema_version": "1",
                    "harness": "claude",
                    "mode": "oauth-token",
                    "extra_field": "nope",
                }
            )

        # Disallowed rel_path / traversal
        for bad_rel in ("../etc/passwd", "/etc/passwd", "/".join((".gemini", "skills", "x.md"))):
            with self.assertRaises(SchemaValidationError):
                CredentialEnvelope.from_dict(
                    {
                        "schema_version": "1",
                        "harness": "agy",
                        "mode": "auth-bundle",
                        "files": [
                            {
                                "rel_path": bad_rel,
                                "content_b64": payload_b64,
                                "mode_octal": "0600",
                            }
                        ],
                    }
                )

        # Invalid env_vars key or null byte
        with self.assertRaises(SchemaValidationError):
            CredentialEnvelope.from_dict(
                {
                    "schema_version": "1",
                    "harness": "claude",
                    "mode": "api-key",
                    "env_vars": {"BAD-KEY;id": "val"},
                }
            )

        # Too many files (> 8)
        with self.assertRaises(SchemaValidationError):
            CredentialEnvelope.from_dict(
                {
                    "schema_version": "1",
                    "harness": "agy",
                    "mode": "auth-bundle",
                    "files": [
                        {
                            "rel_path": settings_rel,
                            "content_b64": payload_b64,
                            "mode_octal": "0600",
                        }
                    ]
                    * 9,
                }
            )

    def test_shard_manifest_finalizer_manifest_status_matrix_and_snapshot(self) -> None:
        from swe_ai_bench.cloud_schemas import (
            FinalizerManifest,
            HarnessVersionMatrix,
            LeaderboardSnapshot,
            SchemaValidationError,
            ShardManifest,
            ShardStatus,
            scrub_harness_image,
        )

        status = ShardStatus.from_dict(
            {
                "sweep_id": "sweep_20261213_01",
                "shard_id": "claude:opus-5.5:s0",
                "config_id": "claude:opus-5.5",
                "harness": "claude",
                "cloud_build_id": "cb-1234",
                "state": "RUNNING",
                "tasks_total": 5,
                "tasks_completed": 2,
                "tasks_passed": 1,
                "harness_image": "harness-claude@sha256:" + ("b" * 64),
                "harness_version": "claude 1.2.3",
                "updated_at": "2026-12-13T01:00:00Z",
                "error": None,
            }
        )
        self.assertEqual(status.state, "RUNNING")

        with self.assertRaises(SchemaValidationError):
            ShardStatus.from_dict(
                {
                    "sweep_id": "bad",
                    "shard_id": "s1",
                    "config_id": "c1",
                    "harness": "claude",
                    "state": "RUNNING",
                    "tasks_total": True,  # bool must not pass int check
                    "tasks_completed": 0,
                    "tasks_passed": 0,
                    "updated_at": "2026-12-13T01:00:00Z",
                }
            )

        manifest = ShardManifest.from_dict(
            {
                "schema_version": "1",
                "sweep_id": "sweep_20261213_01",
                "shard_id": "shard-py-claude-0",
                "config_id": "claude:gemini-4-neon-medium",
                "harness": "claude",
                "matrix_entry": {"tool": "claude-code", "model": "gemini-4-neon-medium"},
                "task_ids": ["TASK-001"],
                "gcs_bucket": "demo-bench-bucket",
                "gcs_prefix": "sweeps/sweep_20261213_01",
                "repo_bundle_rel": "inputs/suites/python/repo.bundle",
                "tasks_archive_rel": "inputs/suites/python/tasks.tar.gz",
                "cloud_machine_type": "E2_HIGHCPU_8",
                "harness_image": "us-central1-docker.pkg.dev/demo-proj/swe-ai-bench/harness-claude@sha256:" + ("c" * 64),
                "artifacts_mode": "full",
                "repeats": 1,
                "timeout_s": 600,
                "verify_timeout_s": 300,
                "cloud_image_tag": "java21",
                "litellm_config_rel": "inputs/litellm-models.yaml",
                "language": "python",
                "suite_id": "py-oss-v1",
            }
        )
        self.assertEqual(manifest.language, "python")
        self.assertEqual(manifest.cloud_image_tag, "java21")

        fin_raw = {
            "schema_version": "1",
            "sweep_id": "sweep_20261213_01",
            "cloud_project": "demo-proj-1",
            "cloud_region": "us-central1",
            "gcs_bucket": "demo-bench-bucket",
            "gcs_prefix": "sweeps/sweep_20261213_01",
            "worker_build_ids": ["build-1", "build-2"],
            "shard_ids": ["shard-1", "shard-2"],
            "suites": [
                {
                    "language": "python",
                    "repo_slug": "org/py-repo",
                    "task_count": 10,
                    "suite_hash": "0123456789abcdef0123456789abcdef",
                }
            ],
            "trigger_reason": "cli_upgrade",
            "swe_ai_bench_version": "1.8.0",
            "dispatch_repo": "example-org/swe-ai-bench",
            "poll_interval_s": 15,
            "poll_timeout_s": 7200,
        }
        fin = FinalizerManifest.from_dict(fin_raw)
        self.assertEqual(fin.poll_interval_s, 15)

        with self.assertRaises(SchemaValidationError):
            FinalizerManifest.from_dict({**fin_raw, "poll_interval_s": 4})
        with self.assertRaises(SchemaValidationError):
            FinalizerManifest.from_dict({**fin_raw, "poll_timeout_s": 43201})
        with self.assertRaises(SchemaValidationError):
            FinalizerManifest.from_dict({**fin_raw, "dispatch_repo": "bad_repo_no_slash"})

        digest = "d" * 64
        self.assertEqual(
            scrub_harness_image(f"us-central1-docker.pkg.dev/secret-proj/swe-ai-bench/harness-claude:v1.8.0@sha256:{digest}"),
            f"harness-claude@sha256:{digest}",
        )
        self.assertEqual(
            scrub_harness_image(
                f"us-central1-docker.pkg.dev/secret-proj/repo/custom-img@sha256:{digest}",
                harness="custom",
            ),
            f"harness-custom@sha256:{digest}",
        )

        snap = LeaderboardSnapshot.from_dict(
            {
                "schema_version": "1",
                "sweep_id": "sweep_20261213_01",
                "created_at": "2026-12-13T02:00:00Z",
                "trigger_reason": "manual",
                "swe_ai_bench_version": "1.8.0",
                "harness_versions": {"claude": "1.2.3", "agy": "0.9.0"},
                "suites": fin_raw["suites"],
                "entries": [
                    {
                        "language": "python",
                        "harness": "claude",
                        "harness_transport": "litellm",
                        "model": "gemini-4-neon-medium",
                        "config_id": "claude:gemini-4-neon-medium",
                        "harness_version": "1.2.3",
                        "harness_image": f"harness-claude@sha256:{digest}",
                        "tasks_passed": 8,
                        "tasks_total": 10,
                        "pass_at_1": 80.0,
                        "avg_cost_usd": 0.12,
                        "cprt_usd": 0.15,
                        "avg_turns": 6.5,
                        "median_latency_s": 42.0,
                        "failure_counts": {"test_failed": 2},
                    }
                ],
            }
        )
        self.assertEqual(snap.entries[0].pass_at_1, 80.0)

        matrix = HarnessVersionMatrix.from_dict(
            {
                "rebuild_harnesses": ["claude"],
                "versions": {"claude": "1.2.3", "codex": "0.5.0"},
                "check_errors": {"agy": "check_failed"},
            }
        )
        self.assertEqual(matrix.rebuild_harnesses, ["claude"])

    def test_regex_allowlists(self) -> None:
        from swe_ai_bench.cloud_schemas import (
            SchemaValidationError,
            normalize_bucket_name,
            validate_cloud_bucket,
            validate_cloud_machine_type,
            validate_cloud_project,
            validate_dispatch_repo,
            validate_image_tag,
            validate_shard_id,
            validate_sweep_id,
        )

        self.assertEqual(validate_sweep_id("sweep_123456"), "sweep_123456")
        with self.assertRaises(SchemaValidationError):
            validate_sweep_id("short")
        with self.assertRaises(SchemaValidationError):
            validate_sweep_id("sweep;rm -rf /")

        self.assertEqual(validate_shard_id("claude:opus-5.5:0"), "claude:opus-5.5:0")
        with self.assertRaises(SchemaValidationError):
            validate_shard_id("shard/slash")

        self.assertEqual(validate_cloud_project("demo-proj-1"), "demo-proj-1")
        with self.assertRaises(SchemaValidationError):
            validate_cloud_project("Bad_Project!")

        self.assertEqual(normalize_bucket_name("gs://demo-bkt-1"), "demo-bkt-1")
        self.assertEqual(validate_cloud_bucket("demo-bkt-1"), "demo-bkt-1")
        with self.assertRaises(SchemaValidationError):
            validate_cloud_bucket("bad..bucket")

        self.assertEqual(validate_cloud_machine_type("E2_HIGHCPU_8"), "E2_HIGHCPU_8")
        with self.assertRaises(SchemaValidationError):
            validate_cloud_machine_type("GPU_H100")

        self.assertEqual(validate_image_tag("java21"), "java21")
        with self.assertRaises(SchemaValidationError):
            validate_image_tag("../bad")

        self.assertEqual(validate_dispatch_repo("org/repo-1"), "org/repo-1")
        with self.assertRaises(SchemaValidationError):
            validate_dispatch_repo("only-owner")

    def test_materialize_env_cli_permissions_eval_and_symlink_rejection(self) -> None:
        settings_rel = "/".join((".gemini", "antigravity-cli", "settings.json"))
        secret_token = "super-secret-oauth-token-xyz"
        envelope_oauth = {
            "schema_version": "1",
            "harness": "claude",
            "mode": "oauth-token",
            "env_vars": {
                "CLAUDE_CODE_OAUTH_TOKEN": secret_token,
            },
            "files": [
                {
                    "rel_path": settings_rel,
                    "content_b64": base64.b64encode(b'{"modelProvider": "gemini"}\n').decode("ascii"),
                    "mode_octal": "0600",
                }
            ],
        }

        creds_dir = self.tmp_dir / "creds_home"
        creds_dir.mkdir(mode=0o700)
        child_env = os.environ.copy()
        child_env["HOME"] = str(creds_dir)
        child_env["PYTHONPATH"] = str(REPO_ROOT / "src")
        child_env["SWE_AI_BENCH_CREDENTIAL_ENVELOPE_JSON"] = json.dumps(envelope_oauth)

        proc = subprocess.run(
            [sys.executable, "-m", "swe_ai_bench.cloud_schemas", "--materialize-env"],
            env=child_env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertEqual(proc.stderr, "")
        self.assertIn("export CLAUDE_CODE_OAUTH_TOKEN=", proc.stdout)
        self.assertIn("export SWE_AI_BENCH_CREDENTIAL_MODE=oauth-token", proc.stdout)
        self.assertIn("export SWE_AI_BENCH_CREDENTIAL_HARNESS=claude", proc.stdout)
        self.assertIn("unset ANTHROPIC_API_KEY", proc.stdout)

        mat_file = creds_dir / settings_rel
        self.assertTrue(mat_file.is_file())
        self.assertEqual(stat.S_IMODE(mat_file.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(mat_file.parent.stat().st_mode), 0o700)

        # Verify shell eval actually sets and unsets variables cleanly
        shell_out = subprocess.run(
            [
                "sh",
                "-c",
                f'ANTHROPIC_API_KEY=stale; eval "$1"; printf "%s|%s|%s" "$CLAUDE_CODE_OAUTH_TOKEN" "$SWE_AI_BENCH_CREDENTIAL_MODE" "${{ANTHROPIC_API_KEY:-unset}}"',
                "_",
                proc.stdout,
            ],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        self.assertEqual(shell_out, f"{secret_token}|oauth-token|unset")

        # Unset/empty env var exits 0 and emits nothing
        empty_env = {**child_env, "SWE_AI_BENCH_CREDENTIAL_ENVELOPE_JSON": ""}
        proc_empty = subprocess.run(
            [sys.executable, "-m", "swe_ai_bench.cloud_schemas", "--materialize-env"],
            env=empty_env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc_empty.returncode, 0)
        self.assertEqual(proc_empty.stdout.strip(), "")

        # Symlink target must be rejected with exit code 2 and zero secret leak
        sym_dir = self.tmp_dir / "sym_creds"
        sym_dir.mkdir(mode=0o700)
        (sym_dir / ".gemini").mkdir(mode=0o700)
        (sym_dir / ".gemini" / "antigravity-cli").mkdir(mode=0o700)
        outside = self.tmp_dir / "target.json"
        outside.write_text("{}", encoding="utf-8")
        os.symlink(outside, sym_dir / settings_rel)
        sym_env = {**child_env, "HOME": str(sym_dir)}
        proc_sym = subprocess.run(
            [sys.executable, "-m", "swe_ai_bench.cloud_schemas", "--materialize-env"],
            env=sym_env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc_sym.returncode, 2)
        self.assertNotIn(secret_token, proc_sym.stdout)
        self.assertNotIn(secret_token, proc_sym.stderr)

        # Malformed JSON exits 2 without leaking payload
        bad_env = {**child_env, "SWE_AI_BENCH_CREDENTIAL_ENVELOPE_JSON": "{bad-secret-" + secret_token}
        proc_bad = subprocess.run(
            [sys.executable, "-m", "swe_ai_bench.cloud_schemas", "--materialize-env"],
            env=bad_env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc_bad.returncode, 2)
        self.assertNotIn(secret_token, proc_bad.stdout)
        self.assertNotIn(secret_token, proc_bad.stderr)


class TestCloudGcsClientV18(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="swe_v18_gcs_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_metadata_adc_caching_and_refresh(self) -> None:
        from swe_ai_bench.cloud_gcs import GceMetadataTokenProvider

        calls: list[tuple[str, str | None]] = []
        clock = [1000.0]

        def fake_urlopen(req, timeout=60.0):
            calls.append((req.full_url, req.get_header("Metadata-flavor")))
            tok = f"tok-{len(calls)}"
            return _FakeHTTPResponse(
                200,
                json.dumps({"access_token": tok, "expires_in": 300, "token_type": "Bearer"}).encode(),
            )

        provider = GceMetadataTokenProvider(
            urlopen_fn=fake_urlopen,
            monotonic_fn=lambda: clock[0],
            retry_backoff_s=0.0,
        )
        t1 = provider.get_token()
        t2 = provider.get_token()
        self.assertEqual(t1, "tok-1")
        self.assertEqual(t2, "tok-1")
        self.assertEqual(len(calls), 1)
        self.assertEqual(
            calls[0][0],
            "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token",
        )
        self.assertEqual(calls[0][1], "Google")

        # Advance past refresh margin (300 - 60 = 240s)
        clock[0] = 1250.0
        t3 = provider.get_token()
        self.assertEqual(t3, "tok-2")
        self.assertEqual(len(calls), 2)

    def test_sec11_host_allowlist_and_retries(self) -> None:
        from swe_ai_bench.cloud_gcs import (
            CloudApiError,
            CloudBuildClient,
            CloudGcsClient,
            GitHubDispatchClient,
            validate_allowlisted_url,
        )

        # Allowed URLs
        validate_allowlisted_url("https://storage.googleapis.com/storage/v1/b/bkt/o")
        validate_allowlisted_url("https://cloudbuild.googleapis.com/v1/projects/p1/builds/b1")
        validate_allowlisted_url("https://api.github.com/repos/org/repo/dispatches")
        validate_allowlisted_url(
            "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token"
        )

        # Disallowed URLs
        for bad_url in (
            "http://storage.googleapis.com/storage/v1/b/bkt/o",
            "https://evil.example.com/steal",
            "http://169.254.169.254/computeMetadata/v1/",
            "https://user@storage.googleapis.com/storage/v1/b/bkt/o",
            "https://storage.googleapis.com:8443/storage/v1/b/bkt/o",
        ):
            with self.assertRaises(ValueError):
                validate_allowlisted_url(bad_url)

        # Retries <= 2 on transient 503 then success
        attempts = {"count": 0}
        timeouts: list[float] = []

        class _StaticProvider:
            def get_token(self) -> str:
                return "adc-token-1"

        def flaky_urlopen(req, timeout=60.0):
            timeouts.append(timeout)
            attempts["count"] += 1
            if attempts["count"] <= 2:
                raise _http_error(req.full_url, 503, b'{"error":"unavailable"}')
            return _FakeHTTPResponse(200, b'{"ok": true}')

        gcs = CloudGcsClient(
            token_provider=_StaticProvider(),
            urlopen_fn=flaky_urlopen,
            retry_backoff_s=0.0,
        )
        data = gcs.download_json("demo-bucket", "sweeps/sweep_123456/status/s1.json")
        self.assertEqual(data, {"ok": True})
        self.assertEqual(attempts["count"], 3)
        self.assertTrue(all(t == 60.0 for t in timeouts))

        # Exceeding 2 retries raises CloudApiError
        always_503_calls = {"count": 0}

        def always_503(req, timeout=60.0):
            always_503_calls["count"] += 1
            raise _http_error(req.full_url, 503, b"service unavailable")

        gcs_fail = CloudGcsClient(
            token_provider=_StaticProvider(),
            urlopen_fn=always_503,
            retry_backoff_s=0.0,
        )
        with self.assertRaises(CloudApiError):
            gcs_fail.download_bytes("demo-bucket", "sweeps/sweep_123456/inputs/repo.bundle")
        self.assertEqual(always_503_calls["count"], 3)  # 1 initial + 2 retries

        # Cloud Build builds.get + GitHub repository_dispatch
        seen_reqs: list[tuple[str, str, bytes | None, str | None]] = []

        def api_urlopen(req, timeout=60.0):
            seen_reqs.append((req.get_method(), req.full_url, req.data, req.get_header("Authorization")))
            if "cloudbuild.googleapis.com" in req.full_url:
                return _FakeHTTPResponse(200, b'{"id":"build-1","status":"SUCCESS"}')
            return _FakeHTTPResponse(204, b"")

        cb = CloudBuildClient(token_provider=_StaticProvider(), urlopen_fn=api_urlopen, retry_backoff_s=0.0)
        build_obj = cb.get_build("demo-proj-1", "build-1", region="us-central1")
        self.assertEqual(build_obj["status"], "SUCCESS")
        self.assertIn("/locations/us-central1/builds/build-1", seen_reqs[0][1])

        gh = GitHubDispatchClient(urlopen_fn=api_urlopen, retry_backoff_s=0.0)
        gh.post_repository_dispatch(
            repo="example-org/swe-ai-bench",
            token="ghp_secret_abc",
            event_type="leaderboard-ready",
            client_payload={"sweep_id": "sweep_123456"},
        )
        self.assertEqual(seen_reqs[1][0], "POST")
        self.assertEqual(seen_reqs[1][1], "https://api.github.com/repos/example-org/swe-ai-bench/dispatches")
        self.assertEqual(seen_reqs[1][3], "Bearer ghp_secret_abc")
        self.assertEqual(
            json.loads(seen_reqs[1][2].decode("utf-8")),
            {"event_type": "leaderboard-ready", "client_payload": {"sweep_id": "sweep_123456"}},
        )

    def test_gcs_upload_download_list_pagination_exists_delete_and_401_refresh(self) -> None:
        from swe_ai_bench.cloud_gcs import CloudApiError, CloudGcsClient

        tokens = ["tok-expired", "tok-fresh"]

        class _RefreshingProvider:
            def __init__(self) -> None:
                self.idx = 0

            def get_token(self) -> str:
                return tokens[min(self.idx, len(tokens) - 1)]

            def invalidate(self) -> None:
                self.idx += 1

        calls: list[tuple[str, str, str | None]] = []

        def fake_urlopen(req, timeout=60.0):
            auth = req.get_header("Authorization")
            calls.append((req.get_method(), req.full_url, auth))
            if auth == "Bearer tok-expired":
                raise _http_error(req.full_url, 401, b"unauthorized")
            if req.get_method() == "POST" and "upload/storage/v1" in req.full_url:
                return _FakeHTTPResponse(200, b'{"name":"obj"}')
            if req.get_method() == "GET" and "alt=media" in req.full_url:
                return _FakeHTTPResponse(200, b"hello-bytes")
            if req.get_method() == "GET" and "pageToken=p2" in req.full_url:
                return _FakeHTTPResponse(200, json.dumps({"items": [{"name": "b"}]}).encode())
            if req.get_method() == "GET" and "/o?" in req.full_url:
                return _FakeHTTPResponse(
                    200, json.dumps({"items": [{"name": "a"}], "nextPageToken": "p2"}).encode()
                )
            if req.get_method() == "GET" and "missing.json" in req.full_url:
                raise _http_error(req.full_url, 404, b"not found")
            if req.get_method() == "DELETE":
                return _FakeHTTPResponse(204, b"")
            return _FakeHTTPResponse(200, b'{"name":"exists.json"}')

        gcs = CloudGcsClient(
            token_provider=_RefreshingProvider(),
            urlopen_fn=fake_urlopen,
            retry_backoff_s=0.0,
        )
        # 401 triggers invalidate + refresh
        res = gcs.upload_json("demo-bucket", "sweeps/sweep_123456/inputs/m.json", {"k": "v"})
        self.assertEqual(res, {"name": "obj"})
        self.assertEqual(calls[0][2], "Bearer tok-expired")
        self.assertEqual(calls[1][2], "Bearer tok-fresh")

        # download_file atomic write
        dl_dest = self.tmp_dir / "nested" / "out.bin"
        gcs.download_file("demo-bucket", "sweeps/sweep_123456/inputs/out.bin", dl_dest)
        self.assertEqual(dl_dest.read_bytes(), b"hello-bytes")

        # list_objects pagination
        listed = gcs.list_objects("demo-bucket", prefix="sweeps/sweep_123456/")
        self.assertEqual([item["name"] for item in listed], ["a", "b"])

        # object_exists and delete_object
        self.assertTrue(gcs.object_exists("demo-bucket", "sweeps/sweep_123456/exists.json"))
        self.assertFalse(gcs.object_exists("demo-bucket", "sweeps/sweep_123456/missing.json"))
        self.assertTrue(gcs.delete_object("demo-bucket", "sweeps/sweep_123456/exists.json"))

        # 404 fails fast without retry
        non_retry_calls = {"n": 0}

        def fail_404(req, timeout=60.0):
            non_retry_calls["n"] += 1
            raise _http_error(req.full_url, 404, b"missing")

        gcs_404 = CloudGcsClient(
            token_provider=_RefreshingProvider(),
            urlopen_fn=fail_404,
            retry_backoff_s=0.0,
        )
        with self.assertRaises(CloudApiError) as ctx:
            gcs_404.download_bytes("demo-bucket", "sweeps/sweep_123456/missing.bin")
        self.assertEqual(ctx.exception.status_code, 404)
        self.assertEqual(non_retry_calls["n"], 1)


class TestMermaidSyntaxLintV18(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="swe_v18_mermaid_"))
        self.mod = _load_check_docs_chain()

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def _run_mermaid_check(self, filename: str, body: str) -> list[str]:
        specs_dir = self.tmp_dir / "docs" / "specs"
        specs_dir.mkdir(parents=True, exist_ok=True)
        spec_path = specs_dir / filename
        spec_path.write_text(body, encoding="utf-8")
        art = self.mod.Artifact(
            rel=f"docs/specs/{filename}",
            name=filename,
            kind="spec",
            slug="demo",
            status="approved",
            parent=None,
            shipped=None,
        )
        problems: list[str] = []
        self.mod.check_spec_mermaid_diagrams(
            [art],
            self.tmp_dir,
            problems,
            require_spec_mermaid=True,
            spec_mermaid_since="",
        )
        return problems

    def test_mermaid_lint_flags_new_specs_and_leaves_legacy_specs_unaffected(self) -> None:
        bad_spec = """# Spec

```mermaid
flowchart TB
    A[Run <sweep_id>] --> B[Done]
```

```mermaid
sequenceDiagram
    A->>B: step 1; step 2
    B-->>A: "quoted"
    A->>B: send A -> B
    B->>A: placeholder <bucket>
    alt ok
        A->>B: fine
```
"""
        # Spec dated >= 2026-12-13 must report all 5 violations
        problems_new = self._run_mermaid_check("2026-12-13-demo-design.md", bad_spec)
        joined = "\n".join(problems_new)
        self.assertGreaterEqual(len(problems_new), 5, msg=joined)
        self.assertIn(";", joined)
        self.assertIn('"', joined)
        self.assertIn("arrow", joined.lower())
        self.assertIn("<", joined)
        self.assertIn("alt", joined.lower())

        # Legacy spec dated < 2026-12-13 must be unaffected
        problems_old = self._run_mermaid_check("2026-12-12-legacy-design.md", bad_spec)
        self.assertEqual(problems_old, [])

    def test_mermaid_lint_passes_valid_2026_12_13_spec_with_flowchart_subgraphs_and_sequence(self) -> None:
        good_spec = """# Spec

```mermaid
flowchart TB
    subgraph Local ["Operator"]
        CLI["CLI Tool"]
    end
    CLI -->|"submit"| CB["Cloud Build"]
```

```mermaid
sequenceDiagram
    Operator->>CLI: run --backend cloud-build
    alt Missing secret
        CLI-->>Operator: Exit 2
    else Ready
        par Shards
            CLI->>CB: Submit A
        and Finalizer
            CLI->>CB: Submit Fin
        end
    end
```
"""
        problems = self._run_mermaid_check("2026-12-13-valid-design.md", good_spec)
        self.assertEqual(problems, [])

    def test_mermaid_lint_checks_all_block_keywords_and_unmatched_end(self) -> None:
        unmatched_end_spec = """# Spec

```mermaid
flowchart TB
    A[Start] --> B[End]
```

```mermaid
sequenceDiagram
    opt Maybe
        A->>B: ping
    end
    end
    loop Forever
        A->>B: tick
    rect rgb(200, 200, 200)
        B->>A: tock
```
"""
        problems = self._run_mermaid_check("2026-12-13-unbalanced-design.md", unmatched_end_spec)
        joined = "\n".join(problems)
        self.assertIn("unmatched `end`", joined)
        self.assertIn("loop", joined)
        self.assertIn("rect", joined)


if __name__ == "__main__":
    unittest.main()
