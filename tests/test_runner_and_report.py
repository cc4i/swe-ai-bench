import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from swe_ai_bench.adapters import (
    AntigravityAdapter,
    ClaudeCodeAdapter,
    CommandTemplateAdapter,
    create_adapter,
)
from swe_ai_bench.cli import DEFAULT_MATRIX, build_parser, main as cli_main
from swe_ai_bench.miner import GitTaskMiner
from swe_ai_bench.models import (
    BenchmarkRunRecord,
    CorrectnessMetrics,
    EconomicsMetrics,
    EfficiencyMetrics,
    HygieneMetrics,
    MatrixEntry,
    RunMeta,
)
from swe_ai_bench.report import DEFAULT_TASK_CATALOG, generate_reports, load_task_catalog
from swe_ai_bench.runner import BenchmarkOrchestrator
from tests.test_sandbox_and_miner import _init_demo_git_repo


class TestRunnerAndReport(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="swe_bench_e2e_"))
        self.repo_dir = self.tmp_dir / "target_repo"
        self.repo_dir.mkdir()
        self.c1_sha, self.c2_sha = _init_demo_git_repo(self.repo_dir)

    def tearDown(self):
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_adapter_command_construction(self):
        agy = AntigravityAdapter()
        cmd, env = agy.build_command_and_env(prompt="Fix bug", model="gemini-4-neon")
        self.assertEqual(
            cmd,
            ["agy", "-p", "Fix bug", "--model", "gemini-4-neon", "--dangerously-skip-permissions"],
        )

        claude = ClaudeCodeAdapter()
        c_cmd, c_env = claude.build_command_and_env(prompt="Fix bug", model="claude-opus-5-5")
        self.assertEqual(c_cmd, ["claude", "-p", "Fix bug", "--dangerously-skip-permissions"])
        self.assertEqual(c_env["ANTHROPIC_MODEL"], "claude-opus-5-5")
        self.assertEqual(c_env["CLAUDE_MODEL"], "claude-opus-5-5")

        tmpl = CommandTemplateAdapter("codex exec --model {model} {prompt}")
        t_cmd, t_env = tmpl.build_command_and_env(prompt="Fix bug", model="gpt-5.2")
        self.assertEqual(t_cmd, ["codex", "exec", "--model", "gpt-5.2", "Fix", "bug"])
        self.assertEqual(t_env["BENCHMARK_MODEL"], "gpt-5.2")
        self.assertEqual(t_env["BENCHMARK_PROMPT"], "Fix bug")

    def test_end_to_end_matrix_benchmark_and_reports(self):
        tasks_dir = self.tmp_dir / "tasks"
        output_dir = self.tmp_dir / "results"
        tasks = GitTaskMiner(self.repo_dir).mine_tasks(output_dir=tasks_dir, max_tasks=1)
        self.assertEqual(len(tasks), 1)
        (tasks_dir / tasks[0].task_id / "meta.json").write_text(
            json.dumps({"title": "E2E Discount Rounding Fix", "difficulty": "Easy"}),
            encoding="utf-8",
        )

        # Simulate 3 matrix entries:
        # 1. antigravity + claude-opus-5-5 (solves surgical patch cleanly)
        # 2. antigravity + gemini-4-neon (solves cleanly & fast)
        # 3. claude-code + claude-opus-5-5 (solves with slightly higher diff churn)
        fix_script_surgical = (
            "python3 -c \""
            "from pathlib import Path; "
            "Path('src/pricing.py').write_text('def apply_discount(price: float, pct: float) -> float:\\n    return round(price * (1.0 - pct / 100.0), 2)\\n'); "
            "print('{\\\"usage\\\": {\\\"input_tokens\\\": 18500, \\\"output_tokens\\\": 620}, \\\"turns\\\": 3}')"
            "\""
        )
        fix_script_flash = (
            "python3 -c \""
            "from pathlib import Path; "
            "Path('src/pricing.py').write_text('def apply_discount(price: float, pct: float) -> float:\\n    return round(price * (1.0 - pct / 100.0), 2)\\n'); "
            "print('{\\\"usage\\\": {\\\"input_tokens\\\": 22000, \\\"output_tokens\\\": 850}, \\\"turns\\\": 4}')"
            "\""
        )
        fix_script_churn = (
            "python3 -c \""
            "from pathlib import Path; "
            "Path('src/pricing.py').write_text('# Refactored module\\n# Helper comment\\ndef apply_discount(price: float, pct: float) -> float:\\n    factor = 1.0 - (pct / 100.0)\\n    return round(price * factor, 2)\\n'); "
            "print('{\\\"usage\\\": {\\\"input_tokens\\\": 14200, \\\"output_tokens\\\": 510}, \\\"turns\\\": 2}')"
            "\""
        )

        matrix = [
            MatrixEntry(tool="antigravity", model="claude-opus-5-5", command_template=fix_script_surgical),
            MatrixEntry(tool="antigravity", model="gemini-4-neon", command_template=fix_script_flash),
            MatrixEntry(tool="claude-code", model="claude-opus-5-5", command_template=fix_script_churn),
        ]

        orchestrator = BenchmarkOrchestrator(
            repo_path=self.repo_dir,
            tasks=tasks,
            matrix=matrix,
            output_dir=output_dir,
            test_cmd=["python3", "-m", "unittest", "discover", "tests", "-v"],
            timeout_seconds=30,
            tasks_dir=tasks_dir,
        )
        records = orchestrator.run_all()
        self.assertEqual(len(records), 3)
        self.assertTrue(all(r.correctness.pass_at_1 for r in records))

        # Check all 3 report artifacts exist
        jsonl_path = output_dir / "results.jsonl"
        md_path = output_dir / "report.md"
        html_path = output_dir / "report.html"
        self.assertTrue(jsonl_path.exists())
        self.assertTrue(md_path.exists())
        self.assertTrue(html_path.exists())

        md_text = md_path.read_text(encoding="utf-8")
        self.assertIn("Model-vs-Model (Same Tool)", md_text)
        self.assertIn("Cross-Tool (Same Model)", md_text)
        self.assertIn("claude-opus-5-5", md_text)
        self.assertIn("gemini-4-neon", md_text)
        self.assertIn("E2E Discount Rounding Fix", md_text)
        self.assertIn("CPRT", md_text)

        html_text = html_path.read_text(encoding="utf-8")
        self.assertIn("<!DOCTYPE html>", html_text)
        self.assertIn("claude-opus-5-5", html_text)
        self.assertIn("gemini-4-neon", html_text)
        self.assertIn("E2E Discount Rounding Fix", html_text)
        self.assertNotIn("Cost ROI", html_text)

    def test_live_transcript_monitoring_and_cli_monitor(self):
        from swe_ai_bench.adapters import (
            format_transcript_step_line,
            summarize_brain_conversations,
        )
        from swe_ai_bench.cli import main as cli_main

        fake_brain = self.tmp_dir / "brain"
        conv_dir = fake_brain / "12345678-aaaa-bbbb-cccc-1234567890ab" / ".system_generated" / "logs"
        conv_dir.mkdir(parents=True)
        transcript_file = conv_dir / "transcript.jsonl"
        step_line = json.dumps(
            {
                "step_index": 3,
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "thinking": "Let me inspect pricing_calculator.py to check the rounding precision.",
                "content": "I have identified the floating-point rounding issue.",
                "tool_calls": [
                    {
                        "name": "view_file",
                        "args": {
                            "AbsolutePath": "/tmp/worktree/src/pricing_calculator.py",
                            "toolAction": "Viewing pricing_calculator.py",
                        },
                    },
                    {"name": "replace_file_content", "args": {"TargetFile": "/tmp/worktree/a.py"}},
                ],
            }
        )
        transcript_file.write_text(step_line + "\n", encoding="utf-8")

        formatted = format_transcript_step_line(
            step_line, conv_id="12345678-aaaa-bbbb-cccc-1234567890ab", elapsed=12.4
        )
        self.assertIsNotNone(formatted)
        self.assertIn("12345678", formatted)
        self.assertIn("Step #3", formatted)
        self.assertIn("PLANNER_RESPONSE", formatted)
        self.assertIn("view_file", formatted)
        self.assertIn("pricing_calculator.py", formatted)
        self.assertIn("floating-point rounding issue", formatted)

        summaries = summarize_brain_conversations(fake_brain, limit=5)
        self.assertEqual(len(summaries), 1)
        self.assertEqual(summaries[0]["conversation_id"], "12345678-aaaa-bbbb-cccc-1234567890ab")
        self.assertEqual(summaries[0]["total_steps"], 1)
        self.assertEqual(summaries[0]["last_type"], "PLANNER_RESPONSE")

        # Verify CLI monitor subcommand
        rc = cli_main(["monitor", "--brain-dir", str(fake_brain), "--no-follow"])
        self.assertEqual(rc, 0)

        # Verify CLI monitor with non-existent brain directory exits 0 cleanly
        missing_brain = self.tmp_dir / "missing_brain"
        rc_missing = cli_main(["monitor", "--brain-dir", str(missing_brain), "--no-follow"])
        self.assertEqual(rc_missing, 0)

    def test_default_matrix_and_cli_brain_help_and_report_tasks_dir(self):
        self.assertEqual(
            DEFAULT_MATRIX,
            [
                MatrixEntry(tool="antigravity", model="claude-opus-5-5"),
                MatrixEntry(tool="antigravity", model="gemini-4-neon"),
                MatrixEntry(tool="claude-code", model="claude-opus-5-5"),
            ],
        )
        parser = build_parser()
        help_text = parser.format_help()
        self.assertIn("swe-ai-bench", help_text)
        # Check monitor --brain-dir help
        mon_actions = [a for a in parser._subparsers._group_actions[0].choices["monitor"]._actions if a.dest == "brain_dir"]
        self.assertEqual(len(mon_actions), 1)
        self.assertEqual(
            mon_actions[0].help,
            "Path to Antigravity brain directory (defaults to $ANTIGRAVITY_BRAIN_DIR or standard Antigravity brain directory)",
        )

    def test_load_task_catalog_valid_partial_malformed_and_missing(self):
        self.assertEqual(DEFAULT_TASK_CATALOG, {})
        self.assertEqual(load_task_catalog(None), {})
        self.assertEqual(load_task_catalog(self.tmp_dir / "does_not_exist"), {})

        tasks_dir = self.tmp_dir / "catalog_tasks"
        (tasks_dir / "TASK-001-fix").mkdir(parents=True)
        (tasks_dir / "TASK-001-fix" / "meta.json").write_text(
            json.dumps(
                {
                    "short_id": "T-001",
                    "title": "Fix Discount Rounding",
                    "difficulty": "Easy",
                    "summary": "Round to 2 decimals.",
                    "criteria": "2/2 unittest pass",
                    "files": "src/pricing.py",
                    "ignored_extra": 123,
                }
            ),
            encoding="utf-8",
        )
        (tasks_dir / "TASK-002-partial").mkdir(parents=True)
        (tasks_dir / "TASK-002-partial" / "meta.json").write_text(
            json.dumps({"title": "Custom Partial Title", "difficulty": "Hard", "summary": 999}),
            encoding="utf-8",
        )
        (tasks_dir / "TASK-003-badjson").mkdir(parents=True)
        (tasks_dir / "TASK-003-badjson" / "meta.json").write_text("{not valid json", encoding="utf-8")

        catalog = load_task_catalog(tasks_dir)
        self.assertEqual(catalog["TASK-001-fix"]["short_id"], "T-001")
        self.assertEqual(catalog["TASK-001-fix"]["title"], "Fix Discount Rounding")
        self.assertNotIn("ignored_extra", catalog["TASK-001-fix"])
        self.assertEqual(catalog["TASK-002-partial"]["title"], "Custom Partial Title")
        self.assertEqual(catalog["TASK-002-partial"]["difficulty"], "Hard")
        self.assertEqual(catalog["TASK-002-partial"]["short_id"], "TASK-002")
        self.assertNotIn("TASK-003-badjson", catalog)

    def _make_record(
        self,
        task: str,
        tool: str,
        model: str,
        passed: bool,
        latency: float,
        cost: float,
        churn: float,
        tokens_in: int = 1000,
        tokens_out: int = 200,
    ) -> BenchmarkRunRecord:
        return BenchmarkRunRecord(
            benchmark_run_id=f"{tool}-{model}-{task}",
            timestamp="2026-12-10T00:00:00Z",
            meta=RunMeta(
                repo_path="/tmp/repo",
                base_commit="abc",
                task=task,
                tool=tool,
                model=model,
            ),
            correctness=CorrectnessMetrics(
                pass_at_1=passed,
                tests_passed=1 if passed else 0,
                tests_failed=0 if passed else 1,
                regression_delta=0,
                verification_exit_code=0 if passed else 1,
            ),
            efficiency=EfficiencyMetrics(
                total_turns=2,
                patch_application_failures=0,
                files_inspected=2,
                files_edited=1,
                file_relevance_precision=1.0,
                error_self_correction_ratio=1.0,
            ),
            economics=EconomicsMetrics(
                prompt_tokens=tokens_in,
                completion_tokens=tokens_out,
                token_in_out_ratio=5.0,
                wall_clock_seconds=latency,
                timed_out=False,
                estimated_cost_usd=cost,
            ),
            hygiene=HygieneMetrics(
                lines_added=2,
                lines_deleted=1,
                ground_truth_lines_changed=3,
                diff_churn_score=churn,
                dependency_hallucination_count=0,
                new_linter_warnings=0,
            ),
        )

    def test_report_cross_tool_keying_dynamic_cprt_and_palette(self):
        # Same model 'claude-opus-5-5' across two tools plus a 3rd contender that wins neither A1 nor A2
        # and does not have lowest CPRT, and a 4th that wins lowest CPRT.
        records = [
            # antigravity + claude-opus-5-5: wins Angle 1 (fastest, low tokens)
            self._make_record("TASK-1", "antigravity", "claude-opus-5-5", True, latency=2.0, cost=0.50, churn=2.0, tokens_in=500, tokens_out=100),
            # claude-code + claude-opus-5-5: wins Angle 2 (tightest churn)
            self._make_record("TASK-1", "claude-code", "claude-opus-5-5", True, latency=20.0, cost=0.40, churn=1.0, tokens_in=5000, tokens_out=1000),
            # antigravity + gemini-4-neon: lowest CPRT ($0.0500/Pass)
            self._make_record("TASK-1", "antigravity", "gemini-4-neon", True, latency=10.0, cost=0.05, churn=3.0, tokens_in=3000, tokens_out=500),
            # codex + gpt-5.2: contender (wins nothing, higher CPRT $0.2500/Pass)
            self._make_record("TASK-1", "codex", "gpt-5.2", True, latency=15.0, cost=0.25, churn=2.5, tokens_in=4000, tokens_out=600),
        ]
        tasks_dir = self.tmp_dir / "rep_tasks"
        (tasks_dir / "TASK-1").mkdir(parents=True)
        (tasks_dir / "TASK-1" / "meta.json").write_text(
            json.dumps({"title": "Meta Loaded Title", "difficulty": "Medium"}),
            encoding="utf-8",
        )

        out_dir = self.tmp_dir / "rep_out"
        jsonl_path = out_dir / "tmp_results.jsonl"
        out_dir.mkdir(parents=True)
        jsonl_path.write_text("\n".join(r.to_json() for r in records) + "\n", encoding="utf-8")

        rc = cli_main(["report", "--input", str(jsonl_path), "--output-dir", str(out_dir), "--tasks-dir", str(tasks_dir)])
        self.assertEqual(rc, 0)
        html_text = (out_dir / "report.html").read_text(encoding="utf-8")
        md_text = (out_dir / "report.md").read_text(encoding="utf-8")

        self.assertIn("Meta Loaded Title", html_text)
        self.assertIn("Meta Loaded Title", md_text)
        # Only one card gets Speed & Eng, only one gets Pure Accuracy & Quality
        self.assertEqual(html_text.count("🏆 #1 Speed &amp; Eng"), 1)
        self.assertEqual(html_text.count("💎 #1 Pure Accuracy &amp; Quality"), 1)
        self.assertIn("💰 Lowest CPRT ($0.0500/Pass)", html_text)
        self.assertIn("⚖️ Contender", html_text)
        self.assertNotIn("Cost ROI", html_text)
        # Cross-tool per-task lookup should render BOTH tool runs (2.0s and 20.0s)
        self.assertIn("2.0s", html_text)
        self.assertIn("20.0s", html_text)
        # Deterministic fallback_palette colors applied
        self.assertIn("#38bdf8", html_text)
        self.assertIn("#a855f7", html_text)

    def test_report_zero_resolved_tasks_has_no_dollar_cprt_badge(self):
        records = [
            self._make_record("TASK-1", "antigravity", "claude-opus-5-5", False, latency=5.0, cost=0.30, churn=1.0),
            self._make_record("TASK-1", "claude-code", "gemini-4-neon", False, latency=8.0, cost=0.10, churn=2.0),
        ]
        out_dir = self.tmp_dir / "zero_out"
        paths = generate_reports(records, out_dir)
        html_text = paths["html"].read_text(encoding="utf-8")
        self.assertNotIn("Lowest CPRT", html_text)
        self.assertNotIn("Cost ROI", html_text)
        self.assertIn("⚖️ Contender", html_text)

    def test_runner_pythonpath_is_generic(self):
        orchestrator = BenchmarkOrchestrator(
            repo_path=self.repo_dir,
            tasks=[],
            matrix=[],
            output_dir=self.tmp_dir / "out",
        )
        wt = self.tmp_dir / "fake_wt"
        (wt / "src").mkdir(parents=True)
        with patch.dict(os.environ, {"PYTHONPATH": "/existing/pp"}, clear=False):
            code, out = orchestrator._run_command_in_worktree(
                wt,
                ["python3", "-c", "import os; print(os.environ['PYTHONPATH'])"],
            )
        self.assertEqual(code, 0)
        pp_parts = out.strip().split(":")
        self.assertEqual(pp_parts, [str(wt / "src"), str(wt), "/existing/pp"])

        wt_no_src = self.tmp_dir / "fake_wt_no_src"
        wt_no_src.mkdir(parents=True)
        with patch.dict(os.environ, {"PYTHONPATH": ""}, clear=False):
            code2, out2 = orchestrator._run_command_in_worktree(
                wt_no_src,
                ["python3", "-c", "import os; print(os.environ['PYTHONPATH'])"],
            )
        self.assertEqual(code2, 0)
        self.assertEqual(out2.strip(), str(wt_no_src))


if __name__ == "__main__":
    unittest.main()

