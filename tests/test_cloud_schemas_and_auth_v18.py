"""TDD tests for v1.8.0 Cloud Build schemas, models, sandbox auth allowlist, stdlib GCS client, and Mermaid lint."""

from __future__ import annotations

import base64
from dataclasses import replace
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

        sentinel_rel = "/".join((".gemini", "antigravity-unified-session"))
        sentinel_env = CredentialEnvelope.from_dict(
            {
                "schema_version": "1",
                "harness": "agy",
                "mode": "auth-bundle",
                "files": [
                    {
                        "rel_path": sentinel_rel,
                        "content_b64": "",
                        "mode_octal": "0600",
                    }
                ],
            }
        )
        self.assertEqual(sentinel_env.files[0].content_b64, "")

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


def _git_run(repo: Path, *args: str) -> str:
    env = {
        k: v
        for k, v in os.environ.items()
        if k
        not in {
            "GIT_DIR",
            "GIT_WORK_TREE",
            "GIT_INDEX_FILE",
            "GIT_COMMON_DIR",
            "GIT_OBJECT_DIRECTORY",
            "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        }
    }
    res = subprocess.run(
        ["git", *args],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout.strip()


def _create_sample_tasks_dir(root: Path, base_commit: str, task_ids: tuple[str, ...] = ("TASK-001",)) -> Path:
    tasks_dir = root / "tasks"
    tasks_dir.mkdir(parents=True, exist_ok=True)
    for tid in task_ids:
        tdir = tasks_dir / tid
        tdir.mkdir(parents=True, exist_ok=True)
        (tdir / "base_commit.txt").write_text(base_commit + "\n", encoding="utf-8")
        (tdir / "prompt.md").write_text(f"Fix issue in {tid}.\n", encoding="utf-8")
        (tdir / "test_patch.diff").write_text("", encoding="utf-8")
        (tdir / "ground_truth.diff").write_text("", encoding="utf-8")
    return tasks_dir


class TestCloudControllerAndCliV18(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="swe_v18_cloud_ctrl_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_cli_version_and_expanded_matrix_validation(self) -> None:
        from swe_ai_bench import __version__
        from swe_ai_bench.cli import _load_matrix_file, main as cli_main

        proc = subprocess.run(
            [sys.executable, "-m", "swe_ai_bench.cli", "--version"],
            cwd=REPO_ROOT,
            env={**os.environ, "PYTHONPATH": str(REPO_ROOT / "src")},
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertEqual(proc.stdout.strip(), f"swe-ai-bench v{__version__}")

        matrix_path = self.tmp_dir / "matrix.json"
        matrix_path.write_text(
            json.dumps(
                [
                    {
                        "id": "custom-1",
                        "tool": "custom-runner",
                        "model": "m1",
                        "argv": ["my-runner", "{prompt}"],
                        "image": "us-central1-docker.pkg.dev/demo-proj/swe-ai-bench/custom@sha256:" + ("a" * 64),
                        "machine_type": "E2_HIGHCPU_32",
                        "cloud_secret": "custom-secret-1",
                    }
                ]
            ),
            encoding="utf-8",
        )
        loaded = _load_matrix_file(matrix_path)
        self.assertEqual(len(loaded), 1)
        self.assertEqual(loaded[0].machine_type, "E2_HIGHCPU_32")
        self.assertEqual(loaded[0].cloud_secret, "custom-secret-1")
        self.assertTrue(loaded[0].image and loaded[0].image.endswith("a" * 64))

        for bad_entry in (
            {"tool": "claude", "model": "m1", "machine_type": "GPU_H100"},
            {"tool": "claude", "model": "m1", "cloud_secret": "bad/secret"},
            {"tool": "claude", "model": "m1", "image": ""},
        ):
            bad_path = self.tmp_dir / "bad_matrix.json"
            bad_path.write_text(json.dumps([bad_entry]), encoding="utf-8")
            with self.assertRaises(ValueError):
                _load_matrix_file(bad_path)

        # Local backend must make zero GCP / cloud controller calls
        repo_dir = self.tmp_dir / "local_repo"
        repo_dir.mkdir()
        _git_run(repo_dir, "init")
        _git_run(repo_dir, "config", "user.email", "bench@example.com")
        _git_run(repo_dir, "config", "user.name", "Bench")
        (repo_dir / "app.py").write_text("x = 1\n", encoding="utf-8")
        _git_run(repo_dir, "add", "app.py")
        _git_run(repo_dir, "commit", "-m", "init")
        sha = _git_run(repo_dir, "rev-parse", "HEAD")
        tasks_dir = _create_sample_tasks_dir(self.tmp_dir, sha)
        out_dir = self.tmp_dir / "local_out"

        with (
            patch("swe_ai_bench.cli.BenchmarkOrchestrator") as mock_orch,
            patch("swe_ai_bench.cloud.subprocess.run", side_effect=AssertionError("no gcloud in local mode")),
        ):
            mock_orch.return_value.run_all.return_value = []
            rc = cli_main(
                [
                    "run",
                    "--backend",
                    "local",
                    "--repo",
                    str(repo_dir),
                    "--tasks-dir",
                    str(tasks_dir),
                    "--output-dir",
                    str(out_dir),
                    "--matrix",
                    str(matrix_path),
                ]
            )
            self.assertEqual(rc, 0)
            mock_orch.assert_called_once()

    def test_cloud_auth_set_check_revoke_all_modes(self) -> None:
        from swe_ai_bench.cli import main as cli_main
        from swe_ai_bench.cloud_schemas import CredentialEnvelope

        stored_secrets: dict[str, dict[str, object]] = {}
        gcloud_calls: list[list[str]] = []

        def fake_gcloud(cmd: list[str], *, input_text: str | None = None, **kwargs):
            gcloud_calls.append(list(cmd))
            if cmd[:3] == ["gcloud", "projects", "describe"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="1234567890\n", stderr="")
            if cmd[:3] == ["gcloud", "secrets", "describe"]:
                sec = cmd[3]
                if sec not in stored_secrets:
                    return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="NOT_FOUND")
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"name": sec}), stderr="")
            if cmd[:3] == ["gcloud", "secrets", "create"]:
                sec = cmd[3]
                stored_secrets[sec] = {"versions": [], "iam": []}
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            if cmd[:4] == ["gcloud", "secrets", "versions", "add"]:
                sec = cmd[4]
                assert input_text is not None
                stored_secrets[sec]["versions"].append({"name": "1", "state": "ENABLED", "payload": input_text})
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            if cmd[:3] == ["gcloud", "secrets", "add-iam-policy-binding"]:
                sec = cmd[3]
                member = next(a.split("=", 1)[1] for a in cmd if a.startswith("--member="))
                role = next(a.split("=", 1)[1] for a in cmd if a.startswith("--role="))
                stored_secrets[sec]["iam"].append({"role": role, "members": [member]})
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            if cmd[:4] == ["gcloud", "secrets", "versions", "list"]:
                sec = cmd[4]
                if "--format=value(name.basename())" in cmd or "--format=value(name)" in cmd:
                    vers = [v["name"] for v in stored_secrets.get(sec, {}).get("versions", []) if v["state"] != "DESTROYED"]
                    return subprocess.CompletedProcess(cmd, 0, stdout="\n".join(vers) + "\n", stderr="")
                enabled = [v for v in stored_secrets.get(sec, {}).get("versions", []) if v["state"] == "ENABLED"]
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(enabled), stderr="")
            if cmd[:4] == ["gcloud", "secrets", "versions", "access"]:
                sec_arg = next(a.split("=", 1)[1] for a in cmd if a.startswith("--secret="))
                vers = stored_secrets.get(sec_arg, {}).get("versions", [])
                return subprocess.CompletedProcess(cmd, 0, stdout=vers[-1]["payload"], stderr="")
            if cmd[:4] == ["gcloud", "secrets", "versions", "destroy"]:
                ver = cmd[4]
                sec_arg = next(a.split("=", 1)[1] for a in cmd if a.startswith("--secret="))
                for v in stored_secrets.get(sec_arg, {}).get("versions", []):
                    if str(v["name"]).rsplit("/", 1)[-1] == ver:
                        v["state"] = "DESTROYED"
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            if cmd[:3] == ["gcloud", "secrets", "get-iam-policy"]:
                sec = cmd[3]
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=json.dumps({"bindings": stored_secrets.get(sec, {}).get("iam", [])}),
                    stderr="",
                )
            if cmd[:3] == ["gcloud", "projects", "get-iam-policy"]:
                # Include aiplatform.user or aiplatform.admin when test env enables it
                bindings = []
                role_mode = os.environ.get("TEST_HAS_AIPLATFORM_ROLE", "1")
                if role_mode == "1":
                    bindings.append(
                        {
                            "role": "roles/aiplatform.user",
                            "members": ["serviceAccount:1234567890@cloudbuild.gserviceaccount.com"],
                        }
                    )
                elif role_mode == "admin":
                    bindings.append(
                        {
                            "role": "roles/aiplatform.admin",
                            "members": ["serviceAccount:1234567890@cloudbuild.gserviceaccount.com"],
                        }
                    )
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"bindings": bindings}), stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        settings_rel = "/".join((".gemini", "antigravity-cli", "settings.json"))
        with patch("swe_ai_bench.cloud._run_gcloud", side_effect=fake_gcloud):
            # 1. claude oauth-token from env -> CLAUDE_CODE_OAUTH_TOKEN (zero echo)
            stdout_buf = io.StringIO()
            stderr_buf = io.StringIO()
            with (
                patch.dict(os.environ, {"MY_CLAUDE_TOK": "tok-secret-val-999"}),
                patch("sys.stdout", stdout_buf),
                patch("sys.stderr", stderr_buf),
            ):
                rc = cli_main(
                    [
                        "cloud",
                        "auth",
                        "set",
                        "claude",
                        "--mode",
                        "oauth-token",
                        "--from-env",
                        "MY_CLAUDE_TOK",
                        "--cloud-project",
                        "demo-proj-1",
                    ]
                )
            self.assertEqual(rc, 0, msg=stderr_buf.getvalue())
            self.assertNotIn("tok-secret-val-999", stdout_buf.getvalue())
            self.assertNotIn("tok-secret-val-999", stderr_buf.getvalue())
            env_claude = CredentialEnvelope.from_json(stored_secrets["swe-ai-bench-auth-claude"]["versions"][-1]["payload"])
            self.assertEqual(env_claude.env_vars, {"CLAUDE_CODE_OAUTH_TOKEN": "tok-secret-val-999"})

            # 2. agy api-key auto-adds antigravity-cli settings.json
            with patch.dict(os.environ, {"GEMINI_API_KEY": "gem-key-abc"}):
                rc = cli_main(
                    [
                        "cloud",
                        "auth",
                        "set",
                        "agy",
                        "--mode",
                        "api-key",
                        "--from-env",
                        "GEMINI_API_KEY",
                        "--cloud-project",
                        "demo-proj-1",
                    ]
                )
            self.assertEqual(rc, 0)
            env_agy = CredentialEnvelope.from_json(stored_secrets["swe-ai-bench-auth-agy"]["versions"][-1]["payload"])
            self.assertEqual(env_agy.env_vars, {"GEMINI_API_KEY": "gem-key-abc"})
            self.assertEqual(len(env_agy.files), 1)
            self.assertEqual(env_agy.files[0].rel_path, settings_rel)
            self.assertEqual(
                json.loads(base64.b64decode(env_agy.files[0].content_b64).decode("utf-8")),
                {"modelProvider": "gemini"},
            )

            # 3. codex api-key
            with patch.dict(os.environ, {"OPENAI_API_KEY": "oai-key-xyz"}):
                rc = cli_main(
                    [
                        "cloud",
                        "auth",
                        "set",
                        "codex",
                        "--mode",
                        "api-key",
                        "--from-env",
                        "OPENAI_API_KEY",
                        "--cloud-project",
                        "demo-proj-1",
                    ]
                )
            self.assertEqual(rc, 0)
            env_codex = CredentialEnvelope.from_json(stored_secrets["swe-ai-bench-auth-codex"]["versions"][-1]["payload"])
            self.assertEqual(env_codex.env_vars, {"OPENAI_API_KEY": "oai-key-xyz"})

            # 4. cloud auth check --harness all passes (0)
            rc = cli_main(["cloud", "auth", "check", "--harness", "all", "--cloud-project", "demo-proj-1"])
            self.assertEqual(rc, 0)

            # 5. claude & agy vertex-adc rejections + happy paths + aiplatform.user/admin check
            self.assertEqual(
                cli_main(["cloud", "auth", "set", "codex", "--mode", "vertex-adc", "--cloud-project", "demo-proj-1"]),
                2,
            )
            self.assertEqual(
                cli_main(
                    [
                        "cloud",
                        "auth",
                        "set",
                        "claude",
                        "--mode",
                        "vertex-adc",
                        "--from-env",
                        "SOME_VAR",
                        "--cloud-project",
                        "demo-proj-1",
                    ]
                ),
                2,
            )
            self.assertEqual(
                cli_main(
                    [
                        "cloud",
                        "auth",
                        "set",
                        "agy",
                        "--mode",
                        "vertex-adc",
                        "--from-env",
                        "SOME_VAR",
                        "--cloud-project",
                        "demo-proj-1",
                    ]
                ),
                2,
            )
            rc = cli_main(
                [
                    "cloud",
                    "auth",
                    "set",
                    "claude",
                    "--mode",
                    "vertex-adc",
                    "--vertex-region",
                    "us-east5",
                    "--cloud-project",
                    "demo-proj-1",
                ]
            )
            self.assertEqual(rc, 0)
            env_vtx = CredentialEnvelope.from_json(stored_secrets["swe-ai-bench-auth-claude"]["versions"][-1]["payload"])
            self.assertEqual(
                env_vtx.env_vars,
                {
                    "CLAUDE_CODE_USE_VERTEX": "1",
                    "ANTHROPIC_VERTEX_PROJECT_ID": "demo-proj-1",
                    "CLOUD_ML_REGION": "us-east5",
                },
            )
            rc_agy_vtx = cli_main(
                [
                    "cloud",
                    "auth",
                    "set",
                    "agy",
                    "--mode",
                    "vertex-adc",
                    "--vertex-region",
                    "global",
                    "--cloud-project",
                    "demo-proj-1",
                ]
            )
            self.assertEqual(rc_agy_vtx, 0)
            env_agy_vtx = CredentialEnvelope.from_json(stored_secrets["swe-ai-bench-auth-agy"]["versions"][-1]["payload"])
            self.assertEqual(env_agy_vtx.harness, "agy")
            self.assertEqual(env_agy_vtx.mode, "vertex-adc")
            self.assertEqual(
                env_agy_vtx.env_vars,
                {
                    "AGY_ADC_AUTH": "1",
                    "GOOGLE_CLOUD_PROJECT": "demo-proj-1",
                    "GOOGLE_CLOUD_LOCATION": "global",
                },
            )
            self.assertEqual(len(env_agy_vtx.files), 1)
            self.assertEqual(env_agy_vtx.files[0].rel_path, settings_rel)
            self.assertEqual(
                json.loads(base64.b64decode(env_agy_vtx.files[0].content_b64).decode("utf-8")),
                {"gcp": {"project": "demo-proj-1", "location": "global"}},
            )
            with patch.dict(os.environ, {"TEST_HAS_AIPLATFORM_ROLE": "1"}):
                self.assertEqual(
                    cli_main(["cloud", "auth", "check", "--harness", "claude", "--cloud-project", "demo-proj-1"]),
                    0,
                )
                self.assertEqual(
                    cli_main(["cloud", "auth", "check", "--harness", "agy", "--cloud-project", "demo-proj-1"]),
                    0,
                )
            with patch.dict(os.environ, {"TEST_HAS_AIPLATFORM_ROLE": "admin"}):
                self.assertEqual(
                    cli_main(["cloud", "auth", "check", "--harness", "claude", "--cloud-project", "demo-proj-1"]),
                    0,
                )
                self.assertEqual(
                    cli_main(["cloud", "auth", "check", "--harness", "agy", "--cloud-project", "demo-proj-1"]),
                    0,
                )
            with patch.dict(os.environ, {"TEST_HAS_AIPLATFORM_ROLE": "0"}):
                self.assertEqual(
                    cli_main(["cloud", "auth", "check", "--harness", "claude", "--cloud-project", "demo-proj-1"]),
                    1,
                )
                self.assertEqual(
                    cli_main(["cloud", "auth", "check", "--harness", "agy", "--cloud-project", "demo-proj-1"]),
                    1,
                )

            # 6. litellm mode (claude only)
            self.assertEqual(
                cli_main(
                    [
                        "cloud",
                        "auth",
                        "set",
                        "agy",
                        "--mode",
                        "litellm",
                        "--from-env",
                        "GEMINI_API_KEY",
                        "--cloud-project",
                        "demo-proj-1",
                    ]
                ),
                2,
            )
            with patch.dict(os.environ, {"GEMINI_API_KEY": "g-1", "ANTHROPIC_API_KEY": "a-1"}):
                rc = cli_main(
                    [
                        "cloud",
                        "auth",
                        "set",
                        "claude",
                        "--mode",
                        "litellm",
                        "--from-env",
                        "GEMINI_API_KEY",
                        "--from-env",
                        "ANTHROPIC_API_KEY",
                        "--cloud-project",
                        "demo-proj-1",
                    ]
                )
            self.assertEqual(rc, 0)
            env_lt = CredentialEnvelope.from_json(stored_secrets["swe-ai-bench-auth-claude"]["versions"][-1]["payload"])
            self.assertEqual(env_lt.mode, "litellm")
            self.assertEqual(env_lt.env_vars, {"GEMINI_API_KEY": "g-1", "ANTHROPIC_API_KEY": "a-1"})

            # 7. auth-bundle: repeatable --from-file, --from-home, symlink rejection, claude rejection
            self.assertEqual(
                cli_main(["cloud", "auth", "set", "claude", "--mode", "auth-bundle", "--from-home", "--cloud-project", "demo-proj-1"]),
                2,
            )
            bundle_home = self.tmp_dir / "bundle_home"
            (bundle_home / ".gemini" / "antigravity-cli").mkdir(parents=True)
            f1 = bundle_home / ".gemini" / "google_accounts.json"
            f2 = bundle_home / settings_rel
            f1.write_text('{"active":"a@example.com"}', encoding="utf-8")
            f2.write_text('{"modelProvider":"gemini"}', encoding="utf-8")
            rc = cli_main(
                [
                    "cloud",
                    "auth",
                    "set",
                    "agy",
                    "--mode",
                    "auth-bundle",
                    "--from-file",
                    str(f1),
                    "--from-file",
                    str(f2),
                    "--cloud-project",
                    "demo-proj-1",
                ]
            )
            self.assertEqual(rc, 0)
            env_bundle = CredentialEnvelope.from_json(stored_secrets["swe-ai-bench-auth-agy"]["versions"][-1]["payload"])
            self.assertEqual({f.rel_path for f in env_bundle.files}, {"/".join((".gemini", "google_accounts.json")), settings_rel})

            # --from-home for codex
            (bundle_home / ".codex").mkdir(parents=True)
            (bundle_home / ".codex" / "auth.json").write_text('{"token":"c-secret"}', encoding="utf-8")
            with patch.dict(os.environ, {"HOME": str(bundle_home)}):
                rc = cli_main(
                    [
                        "cloud",
                        "auth",
                        "set",
                        "codex",
                        "--mode",
                        "auth-bundle",
                        "--from-home",
                        "--cloud-project",
                        "demo-proj-1",
                    ]
                )
            self.assertEqual(rc, 0)

            # 7b. --from-home for agy handles 0-byte antigravity-unified-session sentinel + warns on darwin Keychain
            dot_gemini = bundle_home / ".gemini"
            (dot_gemini / "antigravity-unified-session").write_bytes(b"")
            warn_err = io.StringIO()
            with (
                patch.dict(os.environ, {"HOME": str(bundle_home)}),
                patch("swe_ai_bench.cloud.sys.platform", "darwin"),
                patch("sys.stderr", warn_err),
            ):
                rc = cli_main(
                    [
                        "cloud",
                        "auth",
                        "set",
                        "agy",
                        "--mode",
                        "auth-bundle",
                        "--from-home",
                        "--cloud-project",
                        "demo-proj-1",
                    ]
                )
            self.assertEqual(rc, 0)
            self.assertIn("Keychain", warn_err.getvalue())
            self.assertIn("GEMINI_API_KEY", warn_err.getvalue())
            agy_home_bundle = CredentialEnvelope.from_json(stored_secrets["swe-ai-bench-auth-agy"]["versions"][-1]["payload"])
            by_rel = {f.rel_path: f.content_b64 for f in agy_home_bundle.files}
            sentinel_rel = "/".join((".gemini", "antigravity-unified-session"))
            self.assertEqual(by_rel.get(sentinel_rel), "")

            # Symlink rejection (exit 2)
            outside = self.tmp_dir / "outside.json"
            outside.write_text("{}", encoding="utf-8")
            sym_path = self.tmp_dir / "google_accounts.json"
            os.symlink(outside, sym_path)
            self.assertEqual(
                cli_main(
                    [
                        "cloud",
                        "auth",
                        "set",
                        "agy",
                        "--mode",
                        "auth-bundle",
                        "--from-file",
                        str(sym_path),
                        "--cloud-project",
                        "demo-proj-1",
                    ]
                ),
                2,
            )

            # Non-TTY missing source exits 2
            fake_stdin = io.StringIO("")
            with patch("sys.stdin", fake_stdin):
                self.assertEqual(
                    cli_main(["cloud", "auth", "set", "claude", "--mode", "api-key", "--cloud-project", "demo-proj-1"]),
                    2,
                )

            # 8. cloud auth revoke handles full GCP resource names and bare version numbers, and rejects garbage
            stored_secrets["swe-ai-bench-auth-codex"]["versions"] = [
                {"name": "projects/1234567890/secrets/swe-ai-bench-auth-codex/versions/1", "state": "ENABLED", "payload": "{}"},
                {"name": "2", "state": "ENABLED", "payload": "{}"},
            ]
            destroy_calls_before = [c for c in gcloud_calls if c[:4] == ["gcloud", "secrets", "versions", "destroy"]]
            self.assertEqual(cli_main(["cloud", "auth", "revoke", "codex", "--cloud-project", "demo-proj-1"]), 0)
            list_calls = [c for c in gcloud_calls if c[:4] == ["gcloud", "secrets", "versions", "list"] and c[4] == "swe-ai-bench-auth-codex"]
            self.assertTrue(any("--format=value(name.basename())" in c for c in list_calls))
            destroy_calls_after = [c for c in gcloud_calls if c[:4] == ["gcloud", "secrets", "versions", "destroy"]]
            new_destroys = destroy_calls_after[len(destroy_calls_before) :]
            self.assertEqual([c[4] for c in new_destroys], ["1", "2"])
            self.assertEqual(cli_main(["cloud", "auth", "check", "--harness", "codex", "--cloud-project", "demo-proj-1"]), 1)

        def fake_bad_revoke_gcloud(cmd: list[str], **kwargs):
            if cmd[:4] == ["gcloud", "secrets", "versions", "list"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="not-a-numeric-version\n", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with patch("swe_ai_bench.cloud._run_gcloud", side_effect=fake_bad_revoke_gcloud):
            self.assertEqual(cli_main(["cloud", "auth", "revoke", "codex", "--cloud-project", "demo-proj-1"]), 1)

        # Missing swe-ai-bench-gh-dispatch produces gcloud secrets create remediation (not cloud auth set claude)
        from swe_ai_bench.cloud import DEFAULT_DISPATCH_SECRET, _verify_single_secret_ready

        with patch(
            "swe_ai_bench.cloud._run_gcloud",
            return_value=subprocess.CompletedProcess(["gcloud"], 1, stdout="", stderr="NOT_FOUND"),
        ):
            ok_disp, msg_disp = _verify_single_secret_ready(
                cloud_project="demo-proj-1",
                secret_name=DEFAULT_DISPATCH_SECRET,
                sa="1234567890@cloudbuild.gserviceaccount.com",
                remediation_harness="claude",
            )
        self.assertFalse(ok_disp)
        self.assertIn("gcloud secrets create swe-ai-bench-gh-dispatch", msg_disp)
        self.assertNotIn("cloud auth set claude", msg_disp)

    def test_least_privilege_cloudbuild_payload_isolation(self) -> None:
        from swe_ai_bench.cloud import (
            build_finalizer_cloudbuild_config,
            build_worker_cloudbuild_config,
            render_cloudbuild_yaml,
        )

        worker_cfg = build_worker_cloudbuild_config(
            cloud_project="demo-proj-1",
            gcs_bucket="demo-bench-bucket",
            gcs_prefix="sweeps/sweep_20261213_01",
            sweep_id="sweep_20261213_01",
            shard_id="claude:opus-5.5:s0",
            harness="claude",
            harness_image="us-central1-docker.pkg.dev/demo-proj-1/swe-ai-bench/harness-claude@sha256:" + ("a" * 64),
            machine_type="E2_HIGHCPU_8",
            secret_name="swe-ai-bench-auth-claude",
            test_cmd=["pytest", "-q"],
            lint_cmd=["ruff", "check", "."],
            sandbox_isolation="hooks",
            isolate_global_config=True,
        )
        worker_secrets = worker_cfg["availableSecrets"]["secretManager"]
        self.assertEqual(len(worker_secrets), 1)
        self.assertEqual(worker_secrets[0]["env"], "SWE_AI_BENCH_CREDENTIAL_ENVELOPE_JSON")
        self.assertEqual(
            worker_secrets[0]["versionName"],
            "projects/demo-proj-1/secrets/swe-ai-bench-auth-claude/versions/latest",
        )
        worker_yaml = render_cloudbuild_yaml(worker_cfg)
        self.assertNotIn("swe-ai-bench-auth-codex", worker_yaml)
        self.assertNotIn("swe-ai-bench-auth-agy", worker_yaml)
        self.assertNotIn("swe-ai-bench-gh-dispatch", worker_yaml)
        step0 = worker_cfg["steps"][0]
        self.assertNotIn("entrypoint", step0)  # must preserve Dockerfile entrypoint.sh
        self.assertEqual(step0["args"][:3], ["python3", "-m", "swe_ai_bench.cloud_worker"])
        self.assertIn("--shard-id", step0["args"])
        self.assertIn("--isolate-global-config", step0["args"])
        self.assertNotIn("serviceAccount", worker_cfg)

        sa_worker_cfg = build_worker_cloudbuild_config(
            cloud_project="demo-proj-1",
            gcs_bucket="demo-bench-bucket",
            gcs_prefix="sweeps/sweep_20261213_01",
            sweep_id="sweep_20261213_01",
            shard_id="claude:opus-5.5:s0",
            harness="claude",
            harness_image="us-central1-docker.pkg.dev/demo-proj-1/swe-ai-bench/harness-claude@sha256:" + ("a" * 64),
            cloud_service_account="custom-cb@demo-proj-1.iam.gserviceaccount.com",
        )
        self.assertEqual(
            sa_worker_cfg["serviceAccount"],
            "projects/demo-proj-1/serviceAccounts/custom-cb@demo-proj-1.iam.gserviceaccount.com",
        )

        # Custom harness without cloud_secret omits availableSecrets
        custom_cfg = build_worker_cloudbuild_config(
            cloud_project="demo-proj-1",
            gcs_bucket="demo-bench-bucket",
            gcs_prefix="sweeps/sweep_20261213_01",
            sweep_id="sweep_20261213_01",
            shard_id="custom:m1:s0",
            harness="custom",
            harness_image="us-central1-docker.pkg.dev/demo-proj-1/swe-ai-bench/custom@sha256:" + ("b" * 64),
            machine_type="E2_HIGHCPU_8",
            secret_name=None,
        )
        self.assertNotIn("availableSecrets", custom_cfg)
        self.assertNotIn("secretEnv", custom_cfg["steps"][0])

        # Finalizer binds ONLY swe-ai-bench-gh-dispatch on E2_MEDIUM
        fin_cfg = build_finalizer_cloudbuild_config(
            cloud_project="demo-proj-1",
            gcs_bucket="demo-bench-bucket",
            gcs_prefix="sweeps/sweep_20261213_01",
            sweep_id="sweep_20261213_01",
            finalizer_image="us-central1-docker.pkg.dev/demo-proj-1/swe-ai-bench/harness-claude@sha256:" + ("a" * 64),
        )
        self.assertEqual(fin_cfg["options"]["machineType"], "E2_MEDIUM")
        fin_secrets = fin_cfg["availableSecrets"]["secretManager"]
        self.assertEqual(len(fin_secrets), 1)
        self.assertEqual(fin_secrets[0]["env"], "SWE_AI_BENCH_GH_DISPATCH_TOKEN")
        self.assertEqual(
            fin_secrets[0]["versionName"],
            "projects/demo-proj-1/secrets/swe-ai-bench-gh-dispatch/versions/latest",
        )
        fin_yaml = render_cloudbuild_yaml(fin_cfg)
        self.assertNotIn("swe-ai-bench-auth-", fin_yaml)
        self.assertEqual(
            fin_cfg["steps"][0]["args"][:3],
            ["python3", "-m", "swe_ai_bench.cloud_finalizer"],
        )
        self.assertNotIn("serviceAccount", fin_cfg)

        sa_fin_cfg = build_finalizer_cloudbuild_config(
            cloud_project="demo-proj-1",
            gcs_bucket="demo-bench-bucket",
            gcs_prefix="sweeps/sweep_20261213_01",
            sweep_id="sweep_20261213_01",
            finalizer_image="us-central1-docker.pkg.dev/demo-proj-1/swe-ai-bench/harness-claude@sha256:" + ("a" * 64),
            cloud_service_account="custom-cb@demo-proj-1.iam.gserviceaccount.com",
        )
        self.assertEqual(
            sa_fin_cfg["serviceAccount"],
            "projects/demo-proj-1/serviceAccounts/custom-cb@demo-proj-1.iam.gserviceaccount.com",
        )

    def test_build_truncated_git_bundle_anti_contamination_and_tag_ancestry(self) -> None:
        from swe_ai_bench.cloud import build_truncated_git_bundle
        from swe_ai_bench.models import TaskSpec

        repo = self.tmp_dir / "source_repo"
        repo.mkdir()
        _git_run(repo, "init")
        _git_run(repo, "config", "user.email", "bench@example.com")
        _git_run(repo, "config", "user.name", "Bench")

        (repo / "f.py").write_text("v = 1\n", encoding="utf-8")
        _git_run(repo, "add", "f.py")
        _git_run(repo, "commit", "-m", "c1")
        _git_run(repo, "tag", "v1.0-ancestor")

        (repo / "f.py").write_text("v = 2\n", encoding="utf-8")
        _git_run(repo, "add", "f.py")
        _git_run(repo, "commit", "-m", "c2 base")
        base_sha = _git_run(repo, "rev-parse", "HEAD")

        (repo / "f.py").write_text("v = 3\n", encoding="utf-8")
        _git_run(repo, "add", "f.py")
        _git_run(repo, "commit", "-m", "c3 future")
        future_sha = _git_run(repo, "rev-parse", "HEAD")
        _git_run(repo, "tag", "v2.0-future")

        branch_before = _git_run(repo, "rev-parse", "--abbrev-ref", "HEAD")
        head_before = _git_run(repo, "rev-parse", "HEAD")

        bundle_path = self.tmp_dir / "repo.bundle"
        tasks = [TaskSpec(task_id="TASK-001", base_commit=base_sha, prompt="Fix")]
        build_truncated_git_bundle(repo, tasks, bundle_path)

        self.assertTrue(bundle_path.is_file())
        # Original repo untouched, ephemeral refs cleaned
        self.assertEqual(_git_run(repo, "rev-parse", "--abbrev-ref", "HEAD"), branch_before)
        self.assertEqual(_git_run(repo, "rev-parse", "HEAD"), head_before)
        remaining_refs = _git_run(repo, "for-each-ref", "refs/swe-ai-bench/")
        self.assertEqual(remaining_refs, "")

        # Verify bundle heads and cloned reachability
        heads_out = _git_run(repo, "bundle", "list-heads", str(bundle_path))
        self.assertIn("refs/swe-ai-bench/base/TASK-001", heads_out)
        self.assertIn("refs/tags/v1.0-ancestor", heads_out)
        self.assertNotIn("refs/tags/v2.0-future", heads_out)

        from swe_ai_bench.sandbox import _clean_git_env

        clean_env = _clean_git_env()
        cloned = self.tmp_dir / "cloned_from_bundle"
        subprocess.run(
            ["git", "clone", "--no-checkout", str(bundle_path), str(cloned)],
            env=clean_env,
            check=True,
            capture_output=True,
        )
        # Base commit exists; future commit MUST NOT exist
        self.assertEqual(
            subprocess.run(
                ["git", "cat-file", "-e", f"{base_sha}^{{commit}}"],
                cwd=cloned,
                env=clean_env,
                capture_output=True,
            ).returncode,
            0,
        )
        self.assertNotEqual(
            subprocess.run(
                ["git", "cat-file", "-e", f"{future_sha}^{{commit}}"],
                cwd=cloned,
                env=clean_env,
                capture_output=True,
            ).returncode,
            0,
        )

    def test_run_cloud_build_preflight_dry_run_hybrid_local_and_custom_harness(self) -> None:
        from swe_ai_bench.cli import main as cli_main

        repo = self.tmp_dir / "app_repo"
        repo.mkdir()
        _git_run(repo, "init")
        _git_run(repo, "config", "user.email", "bench@example.com")
        _git_run(repo, "config", "user.name", "Bench")
        (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
        _git_run(repo, "add", "app.py")
        _git_run(repo, "commit", "-m", "c1")
        base_sha = _git_run(repo, "rev-parse", "HEAD")
        tasks_dir = _create_sample_tasks_dir(self.tmp_dir, base_sha, ("TASK-001", "TASK-002"))

        matrix_file = self.tmp_dir / "matrix.json"
        matrix_file.write_text(
            json.dumps(
                [
                    {"tool": "antigravity", "model": "opus-5.5-high"},
                    {"tool": "claude-code", "model": "claude-opus-5-5"},
                    {"tool": "codex", "model": "gpt-5.4"},
                ]
            ),
            encoding="utf-8",
        )

        # 1. Missing secret fails fast with exit 2 before GCS upload or Cloud Build submit
        calls_seen: list[list[str]] = []

        def fake_gcloud_missing_codex(cmd: list[str], **kwargs):
            calls_seen.append(list(cmd))
            if cmd[:3] == ["gcloud", "secrets", "describe"] and cmd[3] == "swe-ai-bench-auth-codex":
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="NOT_FOUND")
            if cmd[:3] == ["gcloud", "projects", "describe"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="12345\n", stderr="")
            if cmd[:3] == ["gcloud", "secrets", "describe"]:
                return subprocess.CompletedProcess(cmd, 0, stdout='{"name":"ok"}', stderr="")
            if cmd[:4] == ["gcloud", "secrets", "versions", "list"]:
                return subprocess.CompletedProcess(cmd, 0, stdout='[{"name":"1"}]', stderr="")
            if cmd[:3] == ["gcloud", "secrets", "get-iam-policy"]:
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=json.dumps({"bindings": [{"role": "roles/secretmanager.secretAccessor", "members": ["serviceAccount:12345@cloudbuild.gserviceaccount.com"]}]}),
                    stderr="",
                )
            if cmd[:4] == ["gcloud", "secrets", "versions", "access"]:
                return subprocess.CompletedProcess(cmd, 0, stdout='{"schema_version":"1","harness":"claude","mode":"oauth-token"}', stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        err_buf = io.StringIO()
        with patch("swe_ai_bench.cloud._run_gcloud", side_effect=fake_gcloud_missing_codex), patch("sys.stderr", err_buf):
            rc = cli_main(
                [
                    "run",
                    "--backend",
                    "cloud-build",
                    "--cloud-project",
                    "demo-proj-1",
                    "--cloud-bucket",
                    "demo-bkt-1",
                    "--repo",
                    str(repo),
                    "--tasks-dir",
                    str(tasks_dir),
                    "--matrix",
                    str(matrix_file),
                ]
            )
        self.assertEqual(rc, 2)
        self.assertIn("swe-ai-bench cloud auth set codex", err_buf.getvalue())
        self.assertFalse(any("storage" in c or "builds" in c for c in calls_seen))

        # 2. Custom harness without image / --cloud-base-image exits 2
        custom_matrix = self.tmp_dir / "custom_matrix.json"
        custom_matrix.write_text(
            json.dumps([{"tool": "my-custom-tool", "model": "m1", "argv": ["echo", "{prompt}"]}]),
            encoding="utf-8",
        )
        with patch("swe_ai_bench.cloud._run_gcloud", side_effect=fake_gcloud_missing_codex):
            rc = cli_main(
                [
                    "run",
                    "--backend",
                    "cloud-build",
                    "--cloud-project",
                    "demo-proj-1",
                    "--cloud-bucket",
                    "demo-bkt-1",
                    "--repo",
                    str(repo),
                    "--tasks-dir",
                    str(tasks_dir),
                    "--matrix",
                    str(custom_matrix),
                    "--cloud-dry-run",
                ]
            )
        self.assertEqual(rc, 2)

        # Custom harness WITH explicit image and no cloud_secret succeeds in dry-run
        custom_matrix_with_img = self.tmp_dir / "custom_matrix_ok.json"
        custom_matrix_with_img.write_text(
            json.dumps(
                [
                    {
                        "tool": "my-custom-tool",
                        "model": "m1",
                        "argv": ["echo", "{prompt}"],
                        "image": "us-central1-docker.pkg.dev/demo-proj-1/swe-ai-bench/custom@sha256:" + ("f" * 64),
                    }
                ]
            ),
            encoding="utf-8",
        )
        with patch("swe_ai_bench.cloud._run_gcloud", side_effect=fake_gcloud_missing_codex):
            rc_custom_ok = cli_main(
                [
                    "run",
                    "--backend",
                    "cloud-build",
                    "--cloud-project",
                    "demo-proj-1",
                    "--cloud-bucket",
                    "demo-bkt-1",
                    "--repo",
                    str(repo),
                    "--tasks-dir",
                    str(tasks_dir),
                    "--matrix",
                    str(custom_matrix_with_img),
                    "--cloud-dry-run",
                ]
            )
        self.assertEqual(rc_custom_ok, 0)

        # 3. --cloud-dry-run + --cloud-hybrid-local antigravity + --cloud-image-tag java21
        digest_map = {
            "claude": "1" * 64,
            "codex": "2" * 64,
        }
        dry_calls: list[list[str]] = []

        def fake_gcloud_ok(cmd: list[str], **kwargs):
            dry_calls.append(list(cmd))
            if cmd[:5] == ["gcloud", "artifacts", "docker", "images", "describe"]:
                img = cmd[5]
                self.assertIn(":java21", img)
                h = "claude" if "harness-claude" in img else "codex"
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=json.dumps({"image_summary": {"digest": f"sha256:{digest_map[h]}"}}),
                    stderr="",
                )
            if cmd[:3] == ["gcloud", "builds", "submit"]:
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"id": f"build-{len(dry_calls)}"}), stderr="")
            return fake_gcloud_missing_codex(cmd, **kwargs)

        out_buf = io.StringIO()
        with (
            patch("swe_ai_bench.cloud._run_gcloud", side_effect=fake_gcloud_ok),
            patch("swe_ai_bench.cloud.BenchmarkOrchestrator") as mock_orch,
            patch("sys.stdout", out_buf),
        ):
            rc = cli_main(
                [
                    "run",
                    "--backend",
                    "cloud-build",
                    "--cloud-project",
                    "demo-proj-1",
                    "--cloud-bucket",
                    "gs://demo-bkt-1",
                    "--repo",
                    str(repo),
                    "--tasks-dir",
                    str(tasks_dir),
                    "--matrix",
                    str(matrix_file),
                    "--cloud-hybrid-local",
                    "antigravity",
                    "--cloud-image-tag",
                    "java21",
                    "--cloud-dry-run",
                ]
            )
        self.assertEqual(rc, 0)
        mock_orch.assert_not_called()  # dry-run does not execute local runs
        self.assertFalse(any(c[:3] == ["gcloud", "storage", "cp"] or c[:3] == ["gcloud", "builds", "submit"] for c in dry_calls))
        self.assertIn("gcloud builds submit --no-source", out_buf.getvalue())
        self.assertIn("hybrid-local", out_buf.getvalue().lower())

        # 4. Live async (--cloud-no-wait) + --cloud-hybrid-local + --cloud-finalize-dispatch
        live_calls: list[list[str]] = []
        uploaded_files: dict[str, bytes] = {}

        def fake_gcloud_submit(cmd: list[str], **kwargs):
            live_calls.append(list(cmd))
            if cmd[:3] == ["gcloud", "storage", "cp"]:
                src, dst = cmd[3], cmd[4]
                if not src.startswith("gs://"):
                    uploaded_files[dst] = Path(src).read_bytes()
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            if cmd[:3] == ["gcloud", "secrets", "describe"]:
                return subprocess.CompletedProcess(cmd, 0, stdout='{"name":"ok"}', stderr="")
            return fake_gcloud_ok(cmd, **kwargs)

        local_out = self.tmp_dir / "hybrid_out"
        with (
            patch("swe_ai_bench.cloud._run_gcloud", side_effect=fake_gcloud_submit),
            patch("swe_ai_bench.cloud.BenchmarkOrchestrator") as mock_orch,
        ):
            mock_orch.return_value.run_all.return_value = []
            rc = cli_main(
                [
                    "run",
                    "--backend",
                    "cloud-build",
                    "--cloud-project",
                    "demo-proj-1",
                    "--cloud-bucket",
                    "demo-bkt-1",
                    "--repo",
                    str(repo),
                    "--tasks-dir",
                    str(tasks_dir),
                    "--output-dir",
                    str(local_out),
                    "--matrix",
                    str(matrix_file),
                    "--cloud-hybrid-local",
                    "antigravity",
                    "--cloud-image-tag",
                    "java21",
                    "--cloud-finalize-dispatch",
                    "example-org/swe-ai-bench",
                    "--cloud-artifacts",
                    "minimal",
                    "--cloud-max-parallel",
                    "2",
                    "--cloud-no-wait",
                ]
            )
        self.assertEqual(rc, 0)
        # Hybrid-local ran antigravity with isolate_global_config=True
        mock_orch.assert_called_once()
        orch_kwargs = mock_orch.call_args.kwargs
        self.assertEqual([e.tool for e in orch_kwargs["matrix"]], ["antigravity"])
        self.assertTrue(orch_kwargs["isolate_global_config"])
        # Cloud Build submitted 2 worker shards (claude, codex; max-parallel=2) + 1 finalizer = 3
        submit_cmds = [c for c in live_calls if c[:3] == ["gcloud", "builds", "submit"]]
        self.assertEqual(len(submit_cmds), 3)
        self.assertTrue(any(k.endswith("/inputs/finalizer.json") for k in uploaded_files))
        queued_statuses = [
            json.loads(v.decode("utf-8"))
            for k, v in uploaded_files.items()
            if "/status/" in k and k.endswith(".json")
        ]
        self.assertEqual(len(queued_statuses), 2)
        self.assertTrue(all(st["state"] == "QUEUED" and st["cloud_build_id"] for st in queued_statuses))

        # 5. --cloud-wait polls cloud_status and runs cloud_merge automatically
        with (
            patch("swe_ai_bench.cloud._run_gcloud", side_effect=fake_gcloud_submit),
            patch("swe_ai_bench.cloud.cloud_status", return_value=0) as mock_st,
            patch("swe_ai_bench.cloud.cloud_merge", return_value=0) as mock_mg,
        ):
            rc_wait = cli_main(
                [
                    "run",
                    "--backend",
                    "cloud-build",
                    "--cloud-project",
                    "demo-proj-1",
                    "--cloud-bucket",
                    "demo-bkt-1",
                    "--repo",
                    str(repo),
                    "--tasks-dir",
                    str(tasks_dir),
                    "--output-dir",
                    str(local_out),
                    "--matrix",
                    str(custom_matrix_with_img),
                    "--cloud-wait",
                ]
            )
        self.assertEqual(rc_wait, 0)
        mock_st.assert_called_once()
        mock_mg.assert_called_once()

    def test_cloud_prebake_status_merge_and_leaderboard_run(self) -> None:
        from swe_ai_bench.cli import main as cli_main
        from swe_ai_bench.cloud_schemas import FinalizerManifest, ShardManifest
        from swe_ai_bench.models import (
            BenchmarkRunRecord,
            CorrectnessMetrics,
            EconomicsMetrics,
            EfficiencyMetrics,
            HygieneMetrics,
            RunMeta,
        )

        # 1. cloud prebake --cloud-bucket --target-dockerfile --image-tag java21
        overlay_df = self.tmp_dir / "bench.Dockerfile"
        overlay_df.write_text("ARG BASE_IMAGE=swe-ai-bench-base:latest\nFROM ${BASE_IMAGE}\nRUN true\n", encoding="utf-8")
        prebake_calls: list[list[str]] = []
        prebake_cfgs: list[str] = []
        staged_ctx_entries: list[set[str]] = []

        def fake_prebake_gcloud(cmd: list[str], **kwargs):
            prebake_calls.append(list(cmd))
            if cmd[:3] == ["gcloud", "builds", "submit"]:
                cfg_idx = cmd.index("--config") + 1
                prebake_cfgs.append(Path(cmd[cfg_idx]).read_text(encoding="utf-8"))
                src_dir = Path(cmd[-1])
                staged_ctx_entries.append({p.name for p in src_dir.iterdir()})
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"id": "pb-1"}), stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with patch("swe_ai_bench.cloud._run_gcloud", side_effect=fake_prebake_gcloud):
            rc = cli_main(
                [
                    "cloud",
                    "prebake",
                    "--cloud-project",
                    "demo-proj-1",
                    "--cloud-bucket",
                    "demo-bkt-1",
                    "--harness",
                    "all",
                    "--target-dockerfile",
                    str(overlay_df),
                    "--image-tag",
                    "java21",
                    "--no-promote-latest",
                ]
            )
        self.assertEqual(rc, 0)
        submits = [c for c in prebake_calls if c[:3] == ["gcloud", "builds", "submit"]]
        self.assertEqual(len(submits), 4)
        self.assertTrue(all("--gcs-source-staging-dir=gs://demo-bkt-1/prebake-staging" in c for c in submits))
        self.assertFalse(any(c[:4] == ["gcloud", "artifacts", "docker", "tags"] for c in prebake_calls))
        for ctx_names in staged_ctx_entries:
            self.assertIn("pyproject.toml", ctx_names)
            self.assertIn("src", ctx_names)
            self.assertIn("docker", ctx_names)
            self.assertNotIn(".git", ctx_names)
            self.assertNotIn("bench-results", ctx_names)
        for cfg_txt in prebake_cfgs:
            self.assertIn('"E2_HIGHCPU_8"', cfg_txt)
        harness_cfgs_txt = "\n".join(prebake_cfgs[1:])
        self.assertIn("id -u | grep -qx 1000", harness_cfgs_txt)
        self.assertNotIn("$(id -u)", harness_cfgs_txt)
        for tool_bin in ("command -v lsof >/dev/null", "rg --version", "fd --version", "jq --version", "make --version", "go version", "uv --version", "mise --version"):
            self.assertIn(tool_bin, harness_cfgs_txt)
        self.assertIn("SWE_AI_BENCH_CREDENTIAL_ENVELOPE_JSON", harness_cfgs_txt)
        self.assertIn("/dev/shm/swe-ai-bench-creds", harness_cfgs_txt)
        self.assertIn("test ! -d /dev/shm/swe-ai-bench-creds", harness_cfgs_txt)
        self.assertIn("SMOKE_CRED_CHECK", harness_cfgs_txt)

        # 2. cloud status --shard requires --cloud-project (exit 2)
        self.assertEqual(
            cli_main(["cloud", "status", "--sweep-id", "sweep_20261213_01", "--cloud-bucket", "demo-bkt-1", "--shard", "s0"]),
            2,
        )

        status_payload = {
            "sweep_id": "sweep_20261213_01",
            "shard_id": "claude:m1:s0",
            "config_id": "claude:m1",
            "harness": "claude",
            "cloud_build_id": "cb-shard-0",
            "state": "COMPLETE",
            "tasks_total": 1,
            "tasks_completed": 1,
            "tasks_passed": 1,
            "harness_image": "harness-claude@sha256:" + ("a" * 64),
            "harness_version": "1.2.3",
            "updated_at": "2026-12-13T02:00:00Z",
            "error": None,
        }

        def fake_status_gcloud(cmd: list[str], **kwargs):
            if cmd[:3] == ["gcloud", "storage", "ls"]:
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout="gs://demo-bkt-1/sweeps/sweep_20261213_01/status/claude:m1:s0.json\n",
                    stderr="",
                )
            if cmd[:3] == ["gcloud", "storage", "cat"]:
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(status_payload), stderr="")
            if cmd[:3] == ["gcloud", "builds", "log"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="build log line\n", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        status_out = io.StringIO()
        with patch("swe_ai_bench.cloud._run_gcloud", side_effect=fake_status_gcloud), patch("sys.stdout", status_out):
            rc = cli_main(
                [
                    "cloud",
                    "status",
                    "--sweep-id",
                    "sweep_20261213_01",
                    "--cloud-bucket",
                    "demo-bkt-1",
                    "--shard",
                    "claude:m1:s0",
                    "--cloud-project",
                    "demo-proj-1",
                ]
            )
        self.assertEqual(rc, 0)
        self.assertIn("COMPLETE", status_out.getvalue())
        self.assertIn("build log line", status_out.getvalue())

        # 2b. cloud status --follow reconciles QUEUED GCS status with failed/timed-out Cloud Build and exits 1 without hanging
        for cb_term_status, expected_shard_state in (("FAILURE", "FAILED"), ("TIMEOUT", "TIMEOUT")):
            queued_payload = {
                **status_payload,
                "state": "QUEUED",
                "tasks_completed": 0,
                "tasks_passed": 0,
            }

            def fake_reconcile_gcloud(cmd: list[str], *, _cb_st: str = cb_term_status, _qp: dict = queued_payload, **kwargs):
                if cmd[:3] == ["gcloud", "storage", "ls"]:
                    return subprocess.CompletedProcess(
                        cmd,
                        0,
                        stdout="gs://demo-bkt-1/sweeps/sweep_20261213_01/status/claude:m1:s0.json\n",
                        stderr="",
                    )
                if cmd[:3] == ["gcloud", "storage", "cat"]:
                    return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(_qp), stderr="")
                if cmd[:3] == ["gcloud", "builds", "describe"]:
                    return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"status": _cb_st}), stderr="")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            rec_out = io.StringIO()
            with (
                patch("swe_ai_bench.cloud._run_gcloud", side_effect=fake_reconcile_gcloud),
                patch("swe_ai_bench.cloud.time.sleep", side_effect=AssertionError("must not hang polling terminal build")),
                patch("sys.stdout", rec_out),
            ):
                rc_term = cli_main(
                    [
                        "cloud",
                        "status",
                        "--sweep-id",
                        "sweep_20261213_01",
                        "--cloud-bucket",
                        "demo-bkt-1",
                        "--cloud-project",
                        "demo-proj-1",
                        "--follow",
                    ]
                )
            self.assertEqual(rc_term, 1)
            self.assertIn(expected_shard_state, rec_out.getvalue())

        # 2c. cloud status retries transient 404 from gcloud storage cat during GCS object overwrite
        cat_attempts = {"n": 0}

        def fake_transient_cat_gcloud(cmd: list[str], **kwargs):
            if cmd[:3] == ["gcloud", "storage", "ls"]:
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout="gs://demo-bkt-1/sweeps/sweep_20261213_01/status/claude:m1:s0.json\n",
                    stderr="",
                )
            if cmd[:3] == ["gcloud", "storage", "cat"]:
                cat_attempts["n"] += 1
                if cat_attempts["n"] == 1:
                    return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="ERROR: (gcloud.storage.cat) not found: 404.")
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(status_payload), stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        retry_out = io.StringIO()
        with (
            patch("swe_ai_bench.cloud._run_gcloud", side_effect=fake_transient_cat_gcloud),
            patch("swe_ai_bench.cloud.time.sleep", return_value=None),
            patch("sys.stdout", retry_out),
        ):
            rc_retry = cli_main(
                [
                    "cloud",
                    "status",
                    "--sweep-id",
                    "sweep_20261213_01",
                    "--cloud-bucket",
                    "demo-bkt-1",
                ]
            )
        self.assertEqual(rc_retry, 0)
        self.assertEqual(cat_attempts["n"], 2)
        self.assertIn("COMPLETE", retry_out.getvalue())

        # 3. cloud merge --include-artifacts path confinement & (task, config_id, trial_index) dedup
        def _make_rec(task: str, cfg: str, tool: str, backend: str = "cloud-build") -> BenchmarkRunRecord:
            return BenchmarkRunRecord(
                benchmark_run_id=f"{cfg}-{task}",
                timestamp="2026-12-13T02:00:00Z",
                meta=RunMeta(
                    repo_path="/workspace/repo",
                    base_commit="abc",
                    task=task,
                    tool=tool,
                    model="m1",
                    config_id=cfg,
                    execution_backend=backend,
                ),
                correctness=CorrectnessMetrics(True, 1, 0, 0, 0),
                efficiency=EfficiencyMetrics(2, 0, 2, 1, 0.5, 1.0),
                economics=EconomicsMetrics(100, 50, 2.0, 3.0, False, 0.01),
                hygiene=HygieneMetrics(2, 1, 3, 1.0, 0, 0),
            )

        merge_out = self.tmp_dir / "merge_out"
        merge_out.mkdir()
        # Local hybrid record already in merge_out/results.jsonl
        local_rec = _make_rec("TASK-001", "antigravity:m1", "antigravity", backend="local")
        (merge_out / "results.jsonl").write_text(local_rec.to_json() + "\n", encoding="utf-8")

        remote_rec_1 = replace(
            _make_rec("TASK-001", "claude:m1", "claude"),
            meta=replace(_make_rec("TASK-001", "claude:m1", "claude").meta, artifact_dir="runs/run-1"),
        )
        remote_rec_dup = replace(
            _make_rec("TASK-001", "claude:m1", "claude"),
            meta=replace(_make_rec("TASK-001", "claude:m1", "claude").meta, artifact_dir="runs/run-1"),
        )

        merge_calls: list[list[str]] = []

        def fake_merge_gcloud(cmd: list[str], **kwargs):
            merge_calls.append(list(cmd))
            if cmd[:3] == ["gcloud", "storage", "ls"] and "/results/" in cmd[-1]:
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=(
                        "gs://demo-bkt-1/sweeps/sweep_20261213_01/results/shard-0.jsonl\n"
                        "gs://demo-bkt-1/sweeps/sweep_20261213_01/results/shard-dup.jsonl\n"
                    ),
                    stderr="",
                )
            if cmd[:4] == ["gcloud", "storage", "ls", "-r"] and "/artifacts/" in cmd[4]:
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=(
                        "gs://demo-bkt-1/sweeps/sweep_20261213_01/artifacts/:\n"
                        "gs://demo-bkt-1/sweeps/sweep_20261213_01/artifacts/shard-0/run-1/:\n"
                        "\n"
                        "gs://demo-bkt-1/sweeps/sweep_20261213_01/artifacts/shard-0/run-1/stdout.log\n"
                    ),
                    stderr="",
                )
            if cmd[:3] == ["gcloud", "storage", "cp"]:
                src, dst = cmd[3], Path(cmd[4])
                dst.parent.mkdir(parents=True, exist_ok=True)
                if src.endswith("shard-0.jsonl"):
                    dst.write_text(remote_rec_1.to_json() + "\n", encoding="utf-8")
                elif src.endswith("shard-dup.jsonl"):
                    dst.write_text(remote_rec_dup.to_json() + "\n", encoding="utf-8")
                elif src.endswith("stdout.log"):
                    dst.write_text("agent log", encoding="utf-8")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with patch("swe_ai_bench.cloud._run_gcloud", side_effect=fake_merge_gcloud):
            rc = cli_main(
                [
                    "cloud",
                    "merge",
                    "--sweep-id",
                    "sweep_20261213_01",
                    "--cloud-bucket",
                    "demo-bkt-1",
                    "--output-dir",
                    str(merge_out),
                    "--include-artifacts",
                ]
            )
        self.assertEqual(rc, 0)
        self.assertTrue(any(c[:4] == ["gcloud", "storage", "ls", "-r"] for c in merge_calls))
        self.assertTrue((merge_out / "report.md").is_file())
        self.assertTrue((merge_out / "report.html").is_file())
        merged_lines = [ln for ln in (merge_out / "results.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual(len(merged_lines), 2)  # deduped remote + 1 local hybrid
        self.assertTrue((merge_out / "runs" / "shard-0" / "run-1" / "stdout.log").is_file())
        merged_recs = {json.loads(ln)["meta"]["config_id"]: json.loads(ln) for ln in merged_lines}
        self.assertEqual(merged_recs["claude:m1"]["meta"]["artifact_dir"], "runs/shard-0/run-1")
        self.assertTrue((merge_out / merged_recs["claude:m1"]["meta"]["artifact_dir"] / "stdout.log").is_file())

        # Path traversal in GCS artifact object name must be rejected
        def fake_traversal_gcloud(cmd: list[str], **kwargs):
            if cmd[:4] == ["gcloud", "storage", "ls", "-r"] and "/artifacts/" in cmd[4]:
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout="gs://demo-bkt-1/sweeps/sweep_20261213_01/artifacts/../../etc/passwd\n",
                    stderr="",
                )
            return fake_merge_gcloud(cmd, **kwargs)

        with patch("swe_ai_bench.cloud._run_gcloud", side_effect=fake_traversal_gcloud):
            rc_trav = cli_main(
                [
                    "cloud",
                    "merge",
                    "--sweep-id",
                    "sweep_20261213_01",
                    "--cloud-bucket",
                    "demo-bkt-1",
                    "--output-dir",
                    str(merge_out),
                    "--include-artifacts",
                ]
            )
        self.assertEqual(rc_trav, 2)

        # 4. cloud leaderboard-run packages Python + Go suites into inputs/suites/<lang>/ + ShardManifest + FinalizerManifest
        py_repo = self.tmp_dir / "py_repo"
        go_repo = self.tmp_dir / "go_repo"
        for rdir, fname in ((py_repo, "m.py"), (go_repo, "m.go")):
            rdir.mkdir()
            _git_run(rdir, "init")
            _git_run(rdir, "config", "user.email", "bench@example.com")
            _git_run(rdir, "config", "user.name", "Bench")
            (rdir / fname).write_text("// code\n", encoding="utf-8")
            _git_run(rdir, "add", fname)
            _git_run(rdir, "commit", "-m", "init")

        py_sha = _git_run(py_repo, "rev-parse", "HEAD")
        go_sha = _git_run(go_repo, "rev-parse", "HEAD")
        py_tasks = _create_sample_tasks_dir(self.tmp_dir / "py", py_sha, ("PY-001",))
        go_tasks = _create_sample_tasks_dir(self.tmp_dir / "go", go_sha, ("GO-001",))

        suite_manifest = self.tmp_dir / "suites.json"
        suite_manifest.write_text(
            json.dumps(
                {
                    "suites": [
                        {"language": "python", "repo_slug": "org/py-repo", "repo_path": str(py_repo), "tasks_dir": str(py_tasks)},
                        {"language": "go", "repo_slug": "org/go-repo", "repo_path": str(go_repo), "tasks_dir": str(go_tasks)},
                    ]
                }
            ),
            encoding="utf-8",
        )
        lb_matrix = self.tmp_dir / "lb_matrix.json"
        lb_matrix.write_text(
            json.dumps(
                [
                    {"tool": "agy", "model": "gemini-4-neon-medium"},
                    {"tool": "claude-code", "model": "opus-5.5-high"},
                ]
            ),
            encoding="utf-8",
        )
        lt_cfg = self.tmp_dir / "litellm-models.yaml"
        lt_cfg.write_text("model_list: []\n", encoding="utf-8")

        lb_uploads: dict[str, bytes] = {}
        lb_submits: list[list[str]] = []

        def fake_lb_gcloud(cmd: list[str], **kwargs):
            if cmd[:3] == ["gcloud", "storage", "cp"]:
                src, dst = cmd[3], cmd[4]
                if not src.startswith("gs://"):
                    lb_uploads[dst] = Path(src).read_bytes()
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            if cmd[:4] == ["gcloud", "artifacts", "docker", "images"]:
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=json.dumps({"image_summary": {"digest": "sha256:" + ("e" * 64)}}),
                    stderr="",
                )
            if cmd[:3] == ["gcloud", "builds", "submit"]:
                lb_submits.append(list(cmd))
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"id": f"lb-build-{len(lb_submits)}"}), stderr="")
            if cmd[:3] == ["gcloud", "projects", "describe"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="12345\n", stderr="")
            if cmd[:3] == ["gcloud", "secrets", "describe"]:
                return subprocess.CompletedProcess(cmd, 0, stdout='{"name":"ok"}', stderr="")
            if cmd[:4] == ["gcloud", "secrets", "versions", "list"]:
                return subprocess.CompletedProcess(cmd, 0, stdout='[{"name":"1"}]', stderr="")
            if cmd[:3] == ["gcloud", "secrets", "get-iam-policy"]:
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=json.dumps({"bindings": [{"role": "roles/secretmanager.secretAccessor", "members": ["serviceAccount:12345@cloudbuild.gserviceaccount.com"]}]}),
                    stderr="",
                )
            if cmd[:4] == ["gcloud", "secrets", "versions", "access"]:
                return subprocess.CompletedProcess(cmd, 0, stdout='{"schema_version":"1","harness":"claude","mode":"litellm"}', stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with patch("swe_ai_bench.cloud._run_gcloud", side_effect=fake_lb_gcloud):
            rc = cli_main(
                [
                    "cloud",
                    "leaderboard-run",
                    "--suite-manifest",
                    str(suite_manifest),
                    "--matrix",
                    str(lb_matrix),
                    "--cloud-project",
                    "demo-proj-1",
                    "--cloud-bucket",
                    "demo-bkt-1",
                    "--trigger-reason",
                    "cli_upgrade",
                    "--cloud-finalize-dispatch",
                    "example-org/swe-ai-bench",
                    "--litellm-config",
                    str(lt_cfg),
                    "--sweep-id",
                    "sweep_20261213_lb1",
                ]
            )
        self.assertEqual(rc, 0)
        # 4 worker shards (2 suites x 2 configs) + 1 finalizer = 5
        self.assertEqual(len(lb_submits), 5)
        self.assertIn("gs://demo-bkt-1/sweeps/sweep_20261213_lb1/inputs/suites/python/repo.bundle", lb_uploads)
        self.assertIn("gs://demo-bkt-1/sweeps/sweep_20261213_lb1/inputs/suites/go/repo.bundle", lb_uploads)
        self.assertIn("gs://demo-bkt-1/sweeps/sweep_20261213_lb1/inputs/litellm-models.yaml", lb_uploads)
        fin_bytes = lb_uploads["gs://demo-bkt-1/sweeps/sweep_20261213_lb1/inputs/finalizer.json"]
        fin_obj = FinalizerManifest.from_dict(json.loads(fin_bytes.decode("utf-8")))
        self.assertEqual(len(fin_obj.worker_build_ids), 4)
        self.assertEqual({s.language for s in fin_obj.suites}, {"python", "go"})
        shard_manifests = [
            ShardManifest.from_dict(json.loads(v.decode("utf-8")))
            for k, v in lb_uploads.items()
            if "/inputs/shards/" in k
        ]
        self.assertEqual(len(shard_manifests), 4)
        self.assertTrue(any(m.litellm_config_rel == "inputs/litellm-models.yaml" for m in shard_manifests))
        lb_queued = [
            json.loads(v.decode("utf-8"))
            for k, v in lb_uploads.items()
            if "/status/" in k and k.endswith(".json")
        ]
        self.assertEqual(len(lb_queued), 4)
        self.assertTrue(all(st["state"] == "QUEUED" and st["cloud_build_id"] for st in lb_queued))

        # 5. cloud leaderboard-run rejects non-https://github.com repo_url (SEC-11) and cleans GIT_* on clone
        for bad_url in (
            "https://evil.example/org/repo.git",
            "https://user:pass@github.com/org/repo.git",
            "https://github.com/org/repo.git\n--upload-pack=evil",
        ):
            bad_manifest = self.tmp_dir / "bad_suites.json"
            bad_manifest.write_text(
                json.dumps({"suites": [{"language": "python", "repo_slug": "org/repo", "repo_url": bad_url, "tasks_dir": str(py_tasks)}]}),
                encoding="utf-8",
            )
            self.assertEqual(
                cli_main(
                    [
                        "cloud",
                        "leaderboard-run",
                        "--suite-manifest",
                        str(bad_manifest),
                        "--matrix",
                        str(lb_matrix),
                        "--cloud-project",
                        "demo-proj-1",
                        "--cloud-bucket",
                        "demo-bkt-1",
                        "--cloud-finalize-dispatch",
                        "example-org/swe-ai-bench",
                        "--cloud-dry-run",
                    ]
                ),
                2,
            )

        valid_url_manifest = self.tmp_dir / "url_suites.json"
        valid_url_manifest.write_text(
            json.dumps(
                {
                    "suites": [
                        {
                            "language": "python",
                            "repo_slug": "org/py-repo",
                            "repo_url": "https://github.com/org/py-repo.git",
                            "tasks_dir": str(py_tasks),
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        clone_calls: list[tuple[list[str], dict[str, str]]] = []

        real_subproc_run = subprocess.run

        def fake_clone_subproc(cmd: list[str], **kwargs):
            if cmd[:2] == ["git", "clone"]:
                clone_calls.append((list(cmd), dict(kwargs.get("env") or {})))
                dst = Path(cmd[-1])
                shutil.copytree(py_repo, dst)
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            return real_subproc_run(cmd, **kwargs)

        with (
            patch.dict(os.environ, {"GIT_DIR": "/bogus/gitdir"}),
            patch("swe_ai_bench.cloud._run_gcloud", side_effect=fake_lb_gcloud),
            patch("swe_ai_bench.cloud.subprocess.run", side_effect=fake_clone_subproc),
        ):
            rc_url = cli_main(
                [
                    "cloud",
                    "leaderboard-run",
                    "--suite-manifest",
                    str(valid_url_manifest),
                    "--matrix",
                    str(lb_matrix),
                    "--cloud-project",
                    "demo-proj-1",
                    "--cloud-bucket",
                    "demo-bkt-1",
                    "--cloud-finalize-dispatch",
                    "example-org/swe-ai-bench",
                    "--cloud-dry-run",
                ]
            )
        self.assertEqual(rc_url, 0)
        self.assertEqual(len(clone_calls), 1)
        self.assertEqual(clone_calls[0][0][:3], ["git", "clone", "--"])
        self.assertNotIn("GIT_DIR", clone_calls[0][1])



if __name__ == "__main__":
    unittest.main()
