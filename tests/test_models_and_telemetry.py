import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from swe_ai_bench.adapters import (
    DEFAULT_BRAIN_PARTS,
    AntigravityAdapter,
    ClaudeCodeAdapter,
    CommandTemplateAdapter,
    create_adapter,
    resolve_brain_dir,
)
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
from swe_ai_bench.telemetry import (
    MODEL_PRICING_PER_1M,
    calculate_diff_churn_score,
    calculate_error_self_correction_ratio,
    calculate_file_relevance_precision,
    detect_dependency_hallucinations,
    estimate_cost_usd,
    parse_agent_telemetry,
    parse_test_runner_output,
)


class TestModelsAndTelemetry(unittest.TestCase):
    def test_benchmark_run_record_serialization(self):
        record = BenchmarkRunRecord(
            benchmark_run_id="agy-opus-task-01",
            timestamp="2026-09-21T12:00:00Z",
            meta=RunMeta(
                repo_path="/tmp/demo-repo",
                base_commit="abc1234",
                task="TASK-001",
                tool="antigravity",
                model="claude-opus-5-5",
            ),
            correctness=CorrectnessMetrics(
                pass_at_1=True,
                tests_passed=14,
                tests_failed=0,
                regression_delta=0,
                verification_exit_code=0,
            ),
            efficiency=EfficiencyMetrics(
                total_turns=6,
                patch_application_failures=0,
                files_inspected=4,
                files_edited=2,
                file_relevance_precision=0.5,
                error_self_correction_ratio=1.0,
            ),
            economics=EconomicsMetrics(
                prompt_tokens=128400,
                completion_tokens=3120,
                token_in_out_ratio=41.15,
                wall_clock_seconds=64.2,
                timed_out=False,
                estimated_cost_usd=0.42,
            ),
            hygiene=HygieneMetrics(
                lines_added=18,
                lines_deleted=7,
                ground_truth_lines_changed=20,
                diff_churn_score=1.25,
                dependency_hallucination_count=0,
                new_linter_warnings=0,
            ),
        )
        payload = record.to_dict()
        self.assertEqual(payload["benchmark_run_id"], "agy-opus-task-01")
        self.assertEqual(payload["meta"]["tool"], "antigravity")
        self.assertTrue(payload["correctness"]["pass_at_1"])
        self.assertEqual(payload["hygiene"]["diff_churn_score"], 1.25)

        roundtrip = BenchmarkRunRecord.from_dict(json.loads(record.to_json()))
        self.assertEqual(roundtrip.meta.model, "claude-opus-5-5")
        self.assertEqual(roundtrip.economics.prompt_tokens, 128400)

    def test_diff_churn_calculation(self):
        # Ideal churn: 18 added + 7 deleted = 25 / 20 ground truth = 1.25
        self.assertAlmostEqual(calculate_diff_churn_score(18, 7, 20), 1.25)
        # Lazy rewrite: 400 added + 400 deleted = 800 / 10 ground truth = 80.0
        self.assertAlmostEqual(calculate_diff_churn_score(400, 400, 10), 80.0)
        # Zero ground truth fallback
        self.assertAlmostEqual(calculate_diff_churn_score(10, 5, 0), 15.0)
        self.assertAlmostEqual(calculate_diff_churn_score(0, 0, 10), 0.0)

    def test_precision_and_self_correction_ratios(self):
        self.assertAlmostEqual(
            calculate_file_relevance_precision(relevant_count=2, total_inspected=4),
            0.5,
        )
        self.assertAlmostEqual(
            calculate_file_relevance_precision(relevant_count=0, total_inspected=0),
            1.0,
        )
        self.assertAlmostEqual(
            calculate_error_self_correction_ratio(errors_resolved=3, errors_triggered=4),
            0.75,
        )
        self.assertAlmostEqual(
            calculate_error_self_correction_ratio(errors_resolved=0, errors_triggered=0),
            1.0,
        )

    def test_cost_estimation(self):
        # Opus should be significantly more expensive than Gemini Flash for identical token counts
        opus_cost = estimate_cost_usd("claude-opus-5-5", prompt_tokens=100_000, completion_tokens=5_000)
        flash_cost = estimate_cost_usd("gemini-3.8-flash", prompt_tokens=100_000, completion_tokens=5_000)
        self.assertGreater(opus_cost, flash_cost)
        self.assertGreater(flash_cost, 0.0)

    def test_verified_model_pricing_catalog_keys_and_precedence(self):
        expected_keys = [
            "claude-opus-5-5",
            "claude-opus-5.5",
            "claude-sonnet-5-5",
            "claude-sonnet-5.5",
            "claude-haiku-5-5",
            "claude-haiku-5.5",
            "claude-opus-4-6",
            "claude-sonnet-4-6",
            "claude-opus",
            "claude-sonnet",
            "claude-haiku",
            "gemini-4-carbon",
            "gemini-4-neon",
            "gemini-4-hydrogen",
            "gemini-3.8-flash",
            "gemini-3.5-flash-lite",
            "gemini-3.1-pro",
            "gemini-pro",
            "gemini-flash",
            "gpt-5.4",
            "gpt-5.2-pro",
            "gpt-5.2",
            "gpt-5",
            "gpt-4.1",
            "default",
        ]
        self.assertEqual(list(MODEL_PRICING_PER_1M.keys()), expected_keys)
        # Specific keys must match before family prefixes
        self.assertAlmostEqual(estimate_cost_usd("gpt-5.2-pro", 1_000_000, 1_000_000), 189.0)
        self.assertAlmostEqual(estimate_cost_usd("gpt-5.2", 1_000_000, 1_000_000), 15.75)
        self.assertAlmostEqual(estimate_cost_usd("gpt-5", 1_000_000, 1_000_000), 11.25)
        self.assertAlmostEqual(estimate_cost_usd("claude-opus-4-6", 1_000_000, 1_000_000), 30.0)
        self.assertAlmostEqual(estimate_cost_usd("claude-opus-5-5", 1_000_000, 1_000_000), 24.0)
        self.assertAlmostEqual(estimate_cost_usd("gemini-3.5-flash-lite", 1_000_000, 1_000_000), 2.8)
        self.assertAlmostEqual(estimate_cost_usd("gemini-4-neon", 1_000_000, 1_000_000), 18.0)
        self.assertAlmostEqual(estimate_cost_usd("unknown-model", 1_000_000, 1_000_000), 12.5)

    def test_parse_agent_telemetry_from_json_and_text_logs(self):
        sample_stdout = """
        {"type": "turn", "tool": "view_file", "file": "src/auth.py"}
        {"type": "turn", "tool": "view_file", "file": "src/utils.py"}
        {"type": "turn", "tool": "replace_file_content", "file": "src/auth.py", "status": "error", "message": "patch mismatch"}
        {"type": "turn", "tool": "replace_file_content", "file": "src/auth.py", "status": "ok"}
        {"usage": {"input_tokens": 24000, "output_tokens": 1200}, "turns": 4}
        """
        telemetry = parse_agent_telemetry(
            stdout=sample_stdout,
            stderr="",
            edited_files=["src/auth.py"],
            relevant_files=["src/auth.py"],
            model="claude-opus-5-5",
            prompt_text="Fix the auth bug",
        )
        self.assertEqual(telemetry["prompt_tokens"], 24000)
        self.assertEqual(telemetry["completion_tokens"], 1200)
        self.assertEqual(telemetry["total_turns"], 4)
        self.assertEqual(telemetry["patch_application_failures"], 1)
        self.assertEqual(telemetry["files_inspected"], 2)
        self.assertEqual(telemetry["files_edited"], 1)
        self.assertAlmostEqual(telemetry["file_relevance_precision"], 0.5)
        self.assertGreater(telemetry["estimated_cost_usd"], 0.0)

    def test_parse_test_runner_output_and_dependency_hallucinations(self):
        pytest_out = "12 passed, 2 failed in 0.41s"
        passed, failed = parse_test_runner_output(pytest_out, exit_code=1)
        self.assertEqual(passed, 12)
        self.assertEqual(failed, 2)

        unittest_out = "Ran 8 tests in 0.012s\n\nOK"
        u_passed, u_failed = parse_test_runner_output(unittest_out, exit_code=0)
        self.assertEqual(u_passed, 8)
        self.assertEqual(u_failed, 0)

        diff_with_deps = """
diff --git a/pyproject.toml b/pyproject.toml
+dependencies = ["nonexistent-magic-jwt-pkg>=1.0.0"]
"""
        self.assertEqual(
            detect_dependency_hallucinations(diff_with_deps, stdout="pip install nonexistent-magic-jwt-pkg"),
            2,
        )

    def test_resolve_brain_dir_precedence_and_telemetry_lookup(self):
        explicit = Path("/tmp/custom-brain")
        self.assertEqual(resolve_brain_dir(explicit), explicit)

        with patch.dict(os.environ, {"ANTIGRAVITY_BRAIN_DIR": "~/env-brain"}, clear=False):
            resolved = resolve_brain_dir()
            self.assertEqual(resolved, Path("~/env-brain").expanduser())

        with patch.dict(os.environ, {"ANTIGRAVITY_BRAIN_DIR": ""}, clear=False):
            resolved_default = resolve_brain_dir()
            self.assertEqual(resolved_default, Path.home().joinpath(*DEFAULT_BRAIN_PARTS))
            self.assertEqual(DEFAULT_BRAIN_PARTS, ("." + "gemini", "antigravity", "brain"))

        with tempfile.TemporaryDirectory() as tmp:
            brain_root = Path(tmp)
            conv_id = "conv-abc-123"
            logs_dir = brain_root / conv_id / ".system_generated" / "logs"
            logs_dir.mkdir(parents=True)
            (logs_dir / "transcript.jsonl").write_text(
                json.dumps(
                    {
                        "status": "DONE",
                        "tool_calls": [
                            {"name": "view_file", "arguments": {"AbsolutePath": "src/extra.py"}}
                        ],
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            with patch.dict(os.environ, {"ANTIGRAVITY_BRAIN_DIR": str(brain_root)}, clear=False):
                tel = parse_agent_telemetry(
                    stdout=json.dumps({"conversation_id": conv_id, "usage": {"input_tokens": 100, "output_tokens": 50}}),
                    stderr="",
                    edited_files=["src/main.py"],
                    relevant_files=["src/main.py"],
                    model="claude-opus-5-5",
                )
            self.assertEqual(tel["files_inspected"], 2)

    def test_create_adapter_public_surface_only(self):
        import swe_ai_bench.adapters as adapters_mod

        adapter_classes = {name for name in dir(adapters_mod) if name.endswith("Adapter")}
        self.assertEqual(
            adapter_classes,
            {
                "BaseToolAdapter",
                "AntigravityAdapter",
                "ClaudeCodeAdapter",
                "CommandTemplateAdapter",
            },
        )
        self.assertIsInstance(
            create_adapter(MatrixEntry(tool="antigravity", model="claude-opus-5-5")),
            AntigravityAdapter,
        )
        self.assertIsInstance(
            create_adapter(MatrixEntry(tool="agy", model="gemini-4-neon")),
            AntigravityAdapter,
        )
        self.assertIsInstance(
            create_adapter(MatrixEntry(tool="claude-code", model="claude-opus-5-5")),
            ClaudeCodeAdapter,
        )
        self.assertIsInstance(
            create_adapter(MatrixEntry(tool="custom", model="gpt-5.2", command_template="echo {model}")),
            CommandTemplateAdapter,
        )
        with self.assertRaises(ValueError) as ctx:
            create_adapter(MatrixEntry(tool="unknown-cli", model="claude-opus-5-5"))
        self.assertEqual(
            str(ctx.exception),
            "Unsupported tool 'unknown-cli'. Use 'antigravity', 'claude-code', or provide a command_template.",
        )

    def test_benchmark_full_transcript_env_flag(self):
        adapter = CommandTemplateAdapter(
            'python3 -c "import os, time; time.sleep(0.05); print(os.environ.get(\'BENCHMARK_FULL_TRANSCRIPT\', \'\'))"'
        )
        with tempfile.TemporaryDirectory() as tmp:
            brain_root = Path(tmp) / "brain"
            conv_logs = brain_root / "conv-1" / ".system_generated" / "logs"
            conv_logs.mkdir(parents=True)
            long_think = "A" * 300
            step_cb_lines: list[str] = []

            def _cb(line, _elapsed, _steps):
                if line:
                    step_cb_lines.append(line)

            # Write step right after execute starts via background writer or pre-check:
            # Instead test execute with a script that writes transcript into brain_dir
            writer_script = (
                "python3 -c \"import json, pathlib, time; "
                f"p = pathlib.Path('{conv_logs / 'transcript.jsonl'}'); "
                "p.write_text(json.dumps({'step_index': 1, 'type': 'PLANNER_RESPONSE', 'status': 'DONE', 'thinking': 'X' * 300}) + '\\n'); "
                "time.sleep(0.35)\""
            )
            adapter_w = CommandTemplateAdapter(writer_script)
            res = adapter_w.execute(
                worktree_path=Path(tmp),
                prompt="p",
                model="m",
                timeout_seconds=5,
                extra_env={"BENCHMARK_FULL_TRANSCRIPT": "1"},
                stream_progress=True,
                brain_dir=brain_root,
                step_callback=_cb,
            )
            self.assertEqual(res["tool_exit_code"], 0)
            self.assertTrue(any("X" * 300 in line for line in step_cb_lines))


if __name__ == "__main__":
    unittest.main()
