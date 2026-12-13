"""TDD tests for v1.6.0 runner integration, CLI contracts, non-destructive --rescore, and diagnostics."""

from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from swe_ai_bench.cli import main as cli_main
from swe_ai_bench.models import (
    BenchmarkRunRecord,
    CorrectnessMetrics,
    EconomicsMetrics,
    EfficiencyMetrics,
    HygieneMetrics,
    MatrixEntry,
    RunMeta,
    TaskSpec,
)
from swe_ai_bench.report import load_records_from_jsonl
from swe_ai_bench.runner import BenchmarkOrchestrator, HARNESS_SCHEMA_VERSION


def _git(cwd: Path, *args: str) -> str:
    clean_env = {
        k: v
        for k, v in os.environ.items()
        if k
        not in {
            "GIT_DIR",
            "GIT_WORK_TREE",
            "GIT_INDEX_FILE",
            "GIT_OBJECT_DIRECTORY",
            "GIT_ALTERNATE_OBJECT_DIRECTORIES",
            "GIT_COMMON_DIR",
            "GIT_PREFIX",
        }
    }
    res = subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=clean_env,
        check=True,
        capture_output=True,
        text=True,
    )
    return res.stdout.strip()


class TestV16RunnerCliAndRescore(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="swe_bench_v16_g3_"))
        self.repo_dir = self.tmp_dir / "repo"
        self.repo_dir.mkdir()
        _git(self.repo_dir, "init")
        _git(self.repo_dir, "config", "user.email", "bench@example.com")
        _git(self.repo_dir, "config", "user.name", "Bench")
        (self.repo_dir / "app.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
        (self.repo_dir / "test_app.py").write_text(
            "import unittest\nfrom app import add\nclass T(unittest.TestCase):\n    def test_add(self):\n        self.assertEqual(add(1, 2), 3)\n",
            encoding="utf-8",
        )
        _git(self.repo_dir, "add", ".")
        _git(self.repo_dir, "commit", "-m", "initial")
        self.base_sha = _git(self.repo_dir, "rev-parse", "HEAD")

        self.tasks_dir = self.tmp_dir / "tasks"
        tdir = self.tasks_dir / "TASK-001"
        tdir.mkdir(parents=True)
        (tdir / "base_commit.txt").write_text(f"{self.base_sha}\n", encoding="utf-8")
        (tdir / "prompt.md").write_text("# Fix add\nMake add return a + b.\n", encoding="utf-8")
        (tdir / "test_patch.diff").write_text("", encoding="utf-8")
        (tdir / "ground_truth.diff").write_text("", encoding="utf-8")
        self.task = TaskSpec(
            task_id="TASK-001",
            base_commit=self.base_sha,
            prompt="Make add return a + b.",
            test_patch_path=tdir / "test_patch.diff",
            ground_truth_patch_path=tdir / "ground_truth.diff",
            relevant_files=["app.py"],
            ground_truth_lines_changed=2,
        )

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_runner_schema_content_hash_warning_suppression_and_transcript_persistence(self) -> None:
        self.assertEqual(HARNESS_SCHEMA_VERSION, "2026-12-12.v1.6")

        entry = MatrixEntry(id="cfg-iso", tool="antigravity", model="opus-5.5-high")
        orch_plain = BenchmarkOrchestrator(
            repo_path=self.repo_dir,
            tasks=[self.task],
            matrix=[entry],
            output_dir=self.tmp_dir / "out_plain",
            test_cmd=[sys.executable, "-m", "unittest", "test_app.py"],
            tasks_dir=self.tasks_dir,
            isolate_global_config=False,
        )
        orch_iso = BenchmarkOrchestrator(
            repo_path=self.repo_dir,
            tasks=[self.task],
            matrix=[entry],
            output_dir=self.tmp_dir / "out_iso",
            test_cmd=[sys.executable, "-m", "unittest", "test_app.py"],
            tasks_dir=self.tasks_dir,
            isolate_global_config=True,
        )
        self.assertNotEqual(
            orch_plain._compute_run_content_hash(self.task, entry),
            orch_iso._compute_run_content_hash(self.task, entry),
        )

        # 1h cache-write pricing override alters content_hash
        orch_1h = BenchmarkOrchestrator(
            repo_path=self.repo_dir,
            tasks=[self.task],
            matrix=[entry],
            output_dir=self.tmp_dir / "out_1h",
            test_cmd=[sys.executable, "-m", "unittest", "test_app.py"],
            tasks_dir=self.tasks_dir,
            pricing_overrides={"opus-5.5-high": {"input": 4.0, "output": 20.0, "cache_write_1h": 12.0}},
            isolate_global_config=True,
        )
        self.assertNotEqual(
            orch_iso._compute_run_content_hash(self.task, entry),
            orch_1h._compute_run_content_hash(self.task, entry),
        )

        # User-global hook warning suppressed when isolate_global_config=True, emitted when False
        class _FakeAdapter:
            def execute(self, *, worktree_path, prompt, model, timeout_seconds, extra_env=None, step_callback=None, concurrent_mode=False, isolate_global_config=False, sandbox_isolation="hooks", mcp_config_path=None):
                # Write transcript inside isolated brain dir (which __exit__ deletes!)
                brain = Path(extra_env["ANTIGRAVITY_BRAIN_DIR"])
                conv = brain / "conv-test"
                conv.mkdir(parents=True, exist_ok=True)
                tfile = conv / "transcript.jsonl"
                tfile.write_text(
                    "\n".join(
                        [
                            json.dumps(
                                {
                                    "type": "PLANNER_RESPONSE",
                                    "input_tokens": 10_000,
                                    "cache_read_tokens": 20_000,
                                    "output_tokens": 400,
                                    "thinking_tokens": 150,
                                    "tool_calls": [{"name": "view_file", "arguments": {"path": "app.py"}}],
                                }
                            ),
                            json.dumps(
                                {
                                    "type": "PLANNER_RESPONSE",
                                    "input_tokens": 12_000,
                                    "cache_read_tokens": 50_000,
                                    "output_tokens": 600,
                                    "thinking_tokens": 250,
                                    "tool_calls": [{"name": "replace_file_content", "arguments": {"path": "app.py"}}],
                                }
                            ),
                        ]
                    )
                    + "\n",
                    encoding="utf-8",
                )
                (worktree_path / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
                return {
                    "stdout": json.dumps(
                        {
                            "conversation_id": "conv-test",
                            "usage": {
                                "input_tokens": 22_000,
                                "cache_read_tokens": 70_000,
                                "output_tokens": 1_000,
                                "thinking_tokens": 400,
                                "total_tokens": 93_000,
                            },
                        }
                    ),
                    "stderr": "",
                    "wall_clock_seconds": 5.0,
                    "timed_out": False,
                    "tool_exit_code": 0,
                    "transcript_path": tfile,
                }

        fake_hook_path = "/".join(("~", ".gemini", "config", "hooks.json"))
        out_buf_iso = io.StringIO()
        with patch("swe_ai_bench.runner.detect_active_user_hooks", return_value=[fake_hook_path]), patch(
            "swe_ai_bench.runner.create_adapter", return_value=_FakeAdapter()
        ), patch("sys.stdout", out_buf_iso):
            recs_iso = orch_iso.run_all()

        self.assertNotIn("Active user-global hooks detected", out_buf_iso.getvalue())
        self.assertEqual(len(recs_iso), 1)
        rec = recs_iso[0]
        self.assertTrue(rec.meta.isolate_global_config)
        self.assertTrue(rec.correctness.pass_at_1)
        self.assertEqual(rec.economics.thinking_tokens, 400)
        self.assertEqual(rec.economics.turn1_prompt_tokens, 30_000)
        self.assertEqual(rec.economics.peak_prompt_tokens, 62_000)
        self.assertTrue(rec.economics.cache_write_unmeasured)
        self.assertEqual(rec.economics.estimated_cache_write_tokens, 22_000)
        self.assertEqual(rec.efficiency.tool_calls_read, 1)
        self.assertEqual(rec.efficiency.tool_calls_edit, 1)

        # Persisted transcript survived WorktreeSandbox.__exit__()
        persisted_tp = orch_iso.output_dir / rec.meta.artifact_dir / "transcript.jsonl"
        self.assertTrue(persisted_tp.is_file())
        self.assertIn("PLANNER_RESPONSE", persisted_tp.read_text(encoding="utf-8"))

        # Non-isolated run DOES emit user-global hooks warning
        out_buf_plain = io.StringIO()
        with patch("swe_ai_bench.runner.detect_active_user_hooks", return_value=[fake_hook_path]), patch(
            "swe_ai_bench.runner.create_adapter",
            return_value=type(
                "_NoOp",
                (),
                {
                    "execute": lambda self, **kw: {
                        "stdout": "",
                        "stderr": "",
                        "wall_clock_seconds": 1.0,
                        "timed_out": False,
                        "tool_exit_code": 1,
                        "transcript_path": None,
                    }
                },
            )(),
        ), patch("sys.stdout", out_buf_plain):
            orch_plain.run_all()
        self.assertIn("[Warning] Active user-global hooks detected", out_buf_plain.getvalue())

    def test_cli_run_isolate_flag_and_report_rescore_fail_fast_guards(self) -> None:
        captured: dict[str, object] = {}

        class _FakeOrch:
            def __init__(self, **kwargs):
                captured.update(kwargs)

            def run_all(self):
                return []

        with patch("swe_ai_bench.cli.BenchmarkOrchestrator", _FakeOrch), patch(
            "swe_ai_bench.cli.TaskLoader.load_tasks", return_value=[self.task]
        ):
            rc = cli_main(
                [
                    "run",
                    "--repo",
                    str(self.repo_dir),
                    "--tasks-dir",
                    str(self.tasks_dir),
                    "--output-dir",
                    str(self.tmp_dir / "cli_run_out"),
                    "--isolate-global-config",
                ]
            )
        self.assertEqual(rc, 0)
        self.assertIs(captured.get("isolate_global_config"), True)

        archive_dir = self.tmp_dir / "archive_src"
        archive_dir.mkdir()
        in_jsonl = archive_dir / "results.jsonl"
        in_jsonl.write_text("", encoding="utf-8")

        # 1. Fail fast exit 2 when output_dir/results.jsonl resolves to input results.jsonl under --rescore
        err1 = io.StringIO()
        with patch("sys.stderr", err1):
            rc1 = cli_main(["report", "--input", str(in_jsonl), "--output-dir", str(archive_dir), "--rescore"])
        self.assertEqual(rc1, 2)
        self.assertIn("Error:", err1.getvalue())

        # 2. Fail fast exit 2 when output_dir/results.jsonl resolves to input under --estimate-unmeasured-cache-writes
        err2 = io.StringIO()
        with patch("sys.stderr", err2):
            rc2 = cli_main(
                [
                    "report",
                    "--input",
                    str(in_jsonl),
                    "--output-dir",
                    str(archive_dir),
                    "--estimate-unmeasured-cache-writes",
                ]
            )
        self.assertEqual(rc2, 2)

        # 3. Fail fast exit 2 when --pricing passed without --rescore
        pricing_p = self.tmp_dir / "pricing.json"
        pricing_p.write_text(json.dumps({"opus-5.5-high": {"input": 4.0, "output": 20.0}}), encoding="utf-8")
        err3 = io.StringIO()
        with patch("sys.stderr", err3):
            rc3 = cli_main(
                [
                    "report",
                    "--input",
                    str(in_jsonl),
                    "--output-dir",
                    str(self.tmp_dir / "rep_out"),
                    "--pricing",
                    str(pricing_p),
                ]
            )
        self.assertEqual(rc3, 2)
        self.assertIn("Error:", err3.getvalue())

        # 4. Fail fast exit 2 on unknown pricing key or negative cache_write_1h
        bad_pricing_1 = self.tmp_dir / "bad_p1.json"
        bad_pricing_1.write_text(
            json.dumps({"claude-opus-5-5": {"input": 4.0, "output": 20.0, "bad_key": 1.0}}),
            encoding="utf-8",
        )
        bad_pricing_2 = self.tmp_dir / "bad_p2.json"
        bad_pricing_2.write_text(
            json.dumps({"claude-opus-5-5": {"input": 4.0, "output": 20.0, "cache_write_1h": -1.0}}),
            encoding="utf-8",
        )
        for bad_p in (bad_pricing_1, bad_pricing_2):
            err_p = io.StringIO()
            with patch("sys.stderr", err_p):
                rc_p = cli_main(
                    [
                        "report",
                        "--input",
                        str(in_jsonl),
                        "--output-dir",
                        str(self.tmp_dir / "rep_bad"),
                        "--rescore",
                        "--pricing",
                        str(bad_p),
                    ]
                )
            self.assertEqual(rc_p, 2)
            self.assertIn("Error:", err_p.getvalue())

    def test_rescore_records_archive_reparse_containment_pricing_sensitivity_and_missing_preserve(self) -> None:
        from swe_ai_bench.report import rescore_records

        archive_dir = self.tmp_dir / "archive_v15"
        run1_dir = archive_dir / "runs" / "agy_opus-T1-t1-11111111"
        run1_dir.mkdir(parents=True)
        run1_dir.joinpath("stdout.log").write_text(
            json.dumps(
                {
                    "usage": {
                        "input_tokens": 140_000,
                        "cache_read_tokens": 2_000_000,
                        "output_tokens": 20_000,
                        "thinking_tokens": 15_000,
                        "total_tokens": 2_160_000,
                    }
                }
            ),
            encoding="utf-8",
        )
        run1_dir.joinpath("stderr.log").write_text("", encoding="utf-8")
        run1_dir.joinpath("transcript.jsonl").write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "type": "PLANNER_RESPONSE",
                            "input_tokens": 50_000,
                            "cache_read_tokens": 0,
                            "output_tokens": 5_000,
                            "tool_calls": [{"name": "view_file", "arguments": {"path": "app.py"}}],
                        }
                    ),
                    json.dumps(
                        {
                            "type": "PLANNER_RESPONSE",
                            "input_tokens": 90_000,
                            "cache_read_tokens": 115_000,
                            "output_tokens": 15_000,
                            "tool_calls": [{"name": "write_to_file", "arguments": {"path": "app.py"}}],
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )

        # Outside secret file that path traversal / symlink attempts must NEVER read
        outside_dir = self.tmp_dir / "outside"
        outside_dir.mkdir()
        outside_secret = outside_dir / "stdout.log"
        outside_secret.write_text(
            json.dumps({"usage": {"input_tokens": 999_999, "output_tokens": 999}}),
            encoding="utf-8",
        )
        symlink_dir = archive_dir / "runs" / "sym_run"
        symlink_dir.mkdir(parents=True)
        (symlink_dir / "stdout.log").symlink_to(outside_secret)

        rec_archive = BenchmarkRunRecord(
            benchmark_run_id="agy-opus-T1",
            timestamp="2026-12-11T00:00:00Z",
            meta=RunMeta(
                repo_path="/tmp/repo",
                base_commit="abc",
                task="T1",
                tool="antigravity",
                model="opus-5.5-high",
                artifact_dir="runs/agy_opus-T1-t1-11111111",
            ),
            correctness=CorrectnessMetrics(
                pass_at_1=False,
                tests_passed=3,
                tests_failed=0,
                regression_delta=0,
                verification_exit_code=0,
                failure_reason="timeout",
            ),
            efficiency=EfficiencyMetrics(
                total_turns=7,
                patch_application_failures=1,
                files_inspected=9,
                files_edited=2,
                file_relevance_precision=0.75,
                error_self_correction_ratio=0.5,
                hook_denials=1,
            ),
            economics=EconomicsMetrics(
                prompt_tokens=2_140_000,
                completion_tokens=35_000,  # old v1.5 double-counted thinking_tokens
                token_in_out_ratio=61.14,
                wall_clock_seconds=600.5,
                timed_out=True,
                estimated_cost_usd=1.99,
                uncached_input_tokens=140_000,
                cache_read_tokens=2_000_000,
                telemetry_source="native",
                cost_source="pricing_table",
            ),
            hygiene=HygieneMetrics(
                lines_added=10,
                lines_deleted=2,
                ground_truth_lines_changed=12,
                diff_churn_score=1.0,
                dependency_hallucination_count=0,
                new_linter_warnings=0,
            ),
        )
        rec_traversal = BenchmarkRunRecord(
            benchmark_run_id="trav-T2",
            timestamp="2026-12-11T00:00:00Z",
            meta=RunMeta(
                repo_path="/tmp/repo",
                base_commit="abc",
                task="T2",
                tool="claude-code",
                model="claude-opus-5-5",
                artifact_dir="../../outside",
            ),
            correctness=CorrectnessMetrics(
                pass_at_1=True, tests_passed=1, tests_failed=0, regression_delta=0, verification_exit_code=0
            ),
            efficiency=EfficiencyMetrics(2, 0, 1, 1, 1.0, 1.0),
            economics=EconomicsMetrics(
                prompt_tokens=100_000,
                completion_tokens=1_000,
                token_in_out_ratio=100.0,
                wall_clock_seconds=10.0,
                timed_out=False,
                estimated_cost_usd=0.095,
                uncached_input_tokens=20_000,
                cache_read_tokens=80_000,
                telemetry_source="native",
                cost_source="provider",
            ),
            hygiene=HygieneMetrics(1, 0, 1, 1.0, 0, 0),
        )
        rec_symlink = BenchmarkRunRecord(
            benchmark_run_id="sym-T3",
            timestamp="2026-12-11T00:00:00Z",
            meta=RunMeta(
                repo_path="/tmp/repo",
                base_commit="abc",
                task="T3",
                tool="antigravity",
                model="opus-5.5-high",
                artifact_dir="runs/sym_run",
            ),
            correctness=CorrectnessMetrics(
                pass_at_1=True, tests_passed=1, tests_failed=0, regression_delta=0, verification_exit_code=0
            ),
            efficiency=EfficiencyMetrics(2, 0, 1, 1, 1.0, 1.0),
            economics=EconomicsMetrics(
                prompt_tokens=50_000,
                completion_tokens=500,
                token_in_out_ratio=100.0,
                wall_clock_seconds=8.0,
                timed_out=False,
                estimated_cost_usd=0.05,
                uncached_input_tokens=10_000,
                cache_read_tokens=40_000,
                telemetry_source="native",
                cost_source="pricing_table",
            ),
            hygiene=HygieneMetrics(1, 0, 1, 1.0, 0, 0),
        )
        rec_missing = BenchmarkRunRecord(
            benchmark_run_id="miss-T4",
            timestamp="2026-12-11T00:00:00Z",
            meta=RunMeta(
                repo_path="/tmp/repo",
                base_commit="abc",
                task="T4",
                tool="codex",
                model="gpt-5.2",
            ),
            correctness=CorrectnessMetrics(
                pass_at_1=False,
                tests_passed=0,
                tests_failed=0,
                regression_delta=0,
                verification_exit_code=127,
                failure_reason="cli_missing",
            ),
            efficiency=EfficiencyMetrics(0, 0, 0, 0, 1.0, 1.0),
            economics=EconomicsMetrics(
                prompt_tokens=0,
                completion_tokens=0,
                token_in_out_ratio=0.0,
                wall_clock_seconds=0.1,
                timed_out=False,
                estimated_cost_usd=0.0,
                telemetry_source="missing",
                cost_source="missing",
            ),
            hygiene=HygieneMetrics(0, 0, 0, 0.0, 0, 0),
        )

        in_jsonl = archive_dir / "results.jsonl"
        in_jsonl.write_text(
            "".join(r.to_json() + "\n" for r in (rec_archive, rec_traversal, rec_symlink, rec_missing)),
            encoding="utf-8",
        )
        orig_sha = hashlib.sha256(in_jsonl.read_bytes()).hexdigest()

        # Verify allow_host_transcript_lookup=False is enforced on rescore
        with patch(
            "swe_ai_bench.telemetry.resolve_brain_dirs",
            side_effect=AssertionError("Must not scan host brain dirs during rescore"),
        ):
            rescored_out = self.tmp_dir / "rescored_v16"
            rc = cli_main(
                [
                    "report",
                    "--input",
                    str(in_jsonl),
                    "--output-dir",
                    str(rescored_out),
                    "--rescore",
                ]
            )
        self.assertEqual(rc, 0)
        self.assertEqual(hashlib.sha256(in_jsonl.read_bytes()).hexdigest(), orig_sha)

        loaded = {r.benchmark_run_id: r for r in load_records_from_jsonl(rescored_out / "results.jsonl")}
        r1 = loaded["agy-opus-T1"]
        # Preserved fields
        self.assertEqual(r1.correctness, rec_archive.correctness)
        self.assertEqual(r1.hygiene, rec_archive.hygiene)
        self.assertEqual(r1.economics.wall_clock_seconds, 600.5)
        self.assertTrue(r1.economics.timed_out)
        self.assertEqual(r1.efficiency.total_turns, 7)
        self.assertEqual(r1.efficiency.patch_application_failures, 1)
        self.assertEqual(r1.efficiency.files_inspected, 9)
        self.assertEqual(r1.efficiency.files_edited, 2)
        self.assertEqual(r1.efficiency.file_relevance_precision, 0.75)
        self.assertEqual(r1.efficiency.error_self_correction_ratio, 0.5)
        self.assertEqual(r1.efficiency.hook_denials, 1)
        # Updated v1.6.0 fields
        self.assertEqual(r1.efficiency.tool_calls_read, 1)
        self.assertEqual(r1.efficiency.tool_calls_edit, 1)
        self.assertEqual(r1.economics.completion_tokens, 20_000)
        self.assertEqual(r1.economics.thinking_tokens, 15_000)
        self.assertEqual(r1.economics.turn1_prompt_tokens, 50_000)
        self.assertEqual(r1.economics.peak_prompt_tokens, 205_000)
        self.assertTrue(r1.economics.cache_write_unmeasured)
        self.assertEqual(r1.economics.estimated_cache_write_tokens, 115_000)
        # 140k*4/1M + 2M*0.2/1M + 20k*20/1M = 0.56 + 0.40 + 0.40 = 1.36
        self.assertAlmostEqual(r1.economics.estimated_cost_usd, 1.36, places=5)

        # Tier 2.2 shows unmeasured CW warning & Tier 2.1 shows (+1 verified on timeout)
        rep_md = (rescored_out / "report.md").read_text(encoding="utf-8")
        self.assertIn("(+1 verified on timeout)", rep_md)
        self.assertIn("⚠ CW unmeasured", rep_md)

        # Traversal & symlink did NOT read outside_secret (999_999); provider cost kept when no --pricing
        r2 = loaded["trav-T2"]
        self.assertEqual(r2.economics.prompt_tokens, 100_000)
        self.assertEqual(r2.economics.estimated_cost_usd, 0.095)
        self.assertEqual(r2.economics.cost_source, "provider")

        r3 = loaded["sym-T3"]
        self.assertEqual(r3.economics.prompt_tokens, 50_000)
        # Re-priced with v1.6.0 5% cache_read: 10k*4/1M + 40k*0.2/1M + 500*20/1M = 0.04 + 0.008 + 0.01 = 0.058
        self.assertAlmostEqual(r3.economics.estimated_cost_usd, 0.058, places=5)

        r4 = loaded["miss-T4"]
        self.assertEqual(r4, rec_missing)

        # Sensitivity run with --estimate-unmeasured-cache-writes --cache-write-ttl 1h
        sens_out = self.tmp_dir / "rescored_cw1h"
        rc_sens = cli_main(
            [
                "report",
                "--input",
                str(in_jsonl),
                "--output-dir",
                str(sens_out),
                "--estimate-unmeasured-cache-writes",
                "--cache-write-ttl",
                "1h",
            ]
        )
        self.assertEqual(rc_sens, 0)
        s_loaded = {r.benchmark_run_id: r for r in load_records_from_jsonl(sens_out / "results.jsonl")}
        sr1 = s_loaded["agy-opus-T1"]
        self.assertEqual(sr1.economics.prompt_tokens, 2_140_000)
        self.assertEqual(sr1.economics.uncached_input_tokens, 25_000)
        self.assertEqual(sr1.economics.cache_creation_tokens, 115_000)
        self.assertEqual(sr1.economics.cache_creation_1h_tokens, 115_000)
        self.assertFalse(sr1.economics.cache_write_unmeasured)
        self.assertEqual(sr1.economics.estimated_cache_write_tokens, 115_000)
        # Incremental surcharge = (8.00 - 4.00) * 115_000 / 1M = 0.46 -> 1.36 + 0.46 = 1.82
        self.assertAlmostEqual(sr1.economics.estimated_cost_usd, 1.82, places=5)
        self.assertIn("+cache_write_est", sr1.economics.cost_source)

        # Custom --pricing overrides prior provider cost and supports cache_write_1h
        pricing_file = self.tmp_dir / "custom_pricing.json"
        pricing_file.write_text(
            json.dumps(
                {
                    "claude-opus-5-5": {
                        "input": 10.0,
                        "output": 40.0,
                        "cache_read": 1.0,
                        "cache_write": 12.5,
                        "cache_write_1h": 20.0,
                    }
                }
            ),
            encoding="utf-8",
        )
        custom_out = self.tmp_dir / "rescored_custom"
        rc_cust = cli_main(
            [
                "report",
                "--input",
                str(in_jsonl),
                "--output-dir",
                str(custom_out),
                "--rescore",
                "--pricing",
                str(pricing_file),
            ]
        )
        self.assertEqual(rc_cust, 0)
        c_loaded = {r.benchmark_run_id: r for r in load_records_from_jsonl(custom_out / "results.jsonl")}
        cr2 = c_loaded["trav-T2"]
        self.assertEqual(cr2.economics.cost_source, "custom_pricing")
        # 20k*10/1M + 80k*1/1M + 1k*40/1M = 0.20 + 0.08 + 0.04 = 0.32
        self.assertAlmostEqual(cr2.economics.estimated_cost_usd, 0.32, places=5)

    def test_persist_run_artifacts_clears_stale_transcript_on_rerun(self) -> None:
        entry = MatrixEntry(id="cfg-iso", tool="antigravity", model="opus-5.5-high")
        out_dir = self.tmp_dir / "out_rerun"
        orch = BenchmarkOrchestrator(
            repo_path=self.repo_dir,
            tasks=[self.task],
            matrix=[entry],
            output_dir=out_dir,
            test_cmd=[sys.executable, "-m", "unittest", "test_app.py"],
            tasks_dir=self.tasks_dir,
        )
        safe_id = "cfg-iso-TASK-001-t1-deadbeef"
        src_tp = self.tmp_dir / "initial_transcript.jsonl"
        src_tp.write_text('{"step_index": 1, "input_tokens": 10}\n', encoding="utf-8")

        rel = orch._persist_run_artifacts(
            safe_id,
            raw_diff="diff",
            verify_log="ok",
            stdout="{}",
            stderr="",
            transcript_path=src_tp,
        )
        dst_tp = out_dir / rel / "transcript.jsonl"
        self.assertTrue(dst_tp.is_file())

        # Re-passing the persisted dst_tp itself must keep the file intact
        orch._persist_run_artifacts(
            safe_id,
            raw_diff="diff2",
            verify_log="ok",
            stdout="{}",
            stderr="",
            transcript_path=dst_tp,
        )
        self.assertTrue(dst_tp.is_file())
        self.assertIn("input_tokens", dst_tp.read_text(encoding="utf-8"))

        # Re-running the same slot with transcript_path=None must remove stale transcript.jsonl
        orch._persist_run_artifacts(
            safe_id,
            raw_diff="",
            verify_log="fail",
            stdout="",
            stderr="cli missing",
            transcript_path=None,
        )
        self.assertFalse(dst_tp.exists())
        self.assertFalse(os.path.islink(dst_tp))

        # Recreate and re-run with a symlinked transcript_path -> must reject & unlink stale artifact
        orch._persist_run_artifacts(
            safe_id,
            raw_diff="diff",
            verify_log="ok",
            stdout="{}",
            stderr="",
            transcript_path=src_tp,
        )
        self.assertTrue(dst_tp.is_file())
        sym_tp = self.tmp_dir / "sym_transcript.jsonl"
        sym_tp.symlink_to(src_tp)
        orch._persist_run_artifacts(
            safe_id,
            raw_diff="",
            verify_log="fail",
            stdout="",
            stderr="bad link",
            transcript_path=sym_tp,
        )
        self.assertFalse(dst_tp.exists())
        self.assertFalse(os.path.islink(dst_tp))


if __name__ == "__main__":
    unittest.main()
