import io
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

from swe_ai_bench.adapters import (
    AntigravityAdapter,
    ClaudeCodeAdapter,
    CommandTemplateAdapter,
    create_adapter,
)
from swe_ai_bench.cli import DEFAULT_MATRIX, _load_matrix_file, _run_monitor, build_parser, main as cli_main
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
        cmd, env = agy.build_command_and_env(prompt="Fix bug", model="opus-5.5-high")
        self.assertEqual(
            cmd,
            [
                "agy",
                "-p",
                "Fix bug",
                "--model",
                "opus-5.5-high",
                "--output-format",
                "json",
                "--dangerously-skip-permissions",
            ],
        )

        claude = ClaudeCodeAdapter()
        c_cmd, c_env = claude.build_command_and_env(prompt="Fix bug", model="claude-opus-5-5")
        self.assertEqual(
            c_cmd,
            [
                "claude",
                "-p",
                "Fix bug",
                "--model",
                "claude-opus-5-5",
                "--output-format",
                "stream-json",
                "--verbose",
                "--dangerously-skip-permissions",
            ],
        )
        self.assertEqual(c_env["ANTHROPIC_MODEL"], "claude-opus-5-5")
        self.assertEqual(c_env["CLAUDE_MODEL"], "claude-opus-5-5")

        from swe_ai_bench.adapters import CodexAdapter

        codex = CodexAdapter()
        x_cmd, _x_env = codex.build_command_and_env(prompt="- Fix bug", model="gpt-5.2")
        self.assertEqual(
            x_cmd,
            [
                "codex",
                "exec",
                "--json",
                "--model",
                "gpt-5.2",
                "--sandbox",
                "workspace-write",
                "--",
                "- Fix bug",
            ],
        )

        tmpl = CommandTemplateAdapter("codex exec --model {model} {prompt}")
        t_cmd, t_env = tmpl.build_command_and_env(prompt="Fix bug", model="gpt-5.2")
        self.assertEqual(t_cmd, ["codex", "exec", "--model", "gpt-5.2", "Fix bug"])
        self.assertEqual(t_env["BENCHMARK_MODEL"], "gpt-5.2")
        self.assertEqual(t_env["BENCHMARK_PROMPT"], "Fix bug")

    def test_end_to_end_matrix_benchmark_and_reports(self):
        from swe_ai_bench.miner import MineConfig

        tasks_dir = self.tmp_dir / "tasks"
        output_dir = self.tmp_dir / "results"
        tasks = GitTaskMiner(self.repo_dir).mine_tasks(
            output_dir=tasks_dir, config=MineConfig(max_tasks=1, min_src_lines=1)
        )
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
                MatrixEntry(tool="antigravity", model="opus-5.5-high"),
                MatrixEntry(tool="antigravity", model="gemini-4-neon-high"),
                MatrixEntry(tool="claude-code", model="claude-opus-5-5"),
            ],
        )
        example_matrix = _load_matrix_file(Path("examples/matrix.example.json"))
        self.assertEqual(
            [(e.tool, e.model) for e in example_matrix],
            [
                ("antigravity", "opus-5.5-high"),
                ("antigravity", "gemini-4-neon-high"),
                ("claude-code", "claude-opus-5-5"),
                ("codex", "gpt-5.2"),
            ],
        )
        agy_only_matrix = _load_matrix_file(Path("examples/matrix.antigravity.example.json"))
        self.assertEqual(
            [(e.tool, e.model) for e in agy_only_matrix],
            [
                ("antigravity", "opus-5.5-high"),
                ("antigravity", "gemini-4-neon-high"),
                ("antigravity", "gemini-4-neon-medium"),
            ],
        )
        for entry in agy_only_matrix:
            self.assertIsNotNone(entry.argv)
            assert entry.argv is not None
            self.assertEqual(entry.argv[0], "agy")
            self.assertIn("## Tool & Turn Efficiency", entry.argv[2])
            self.assertTrue(create_adapter(entry).uses_antigravity_brain)
        python_template_adapter = create_adapter(
            MatrixEntry(tool="antigravity", model="opus-5.5-high", command_template='python3 -c "print(1)"')
        )
        self.assertFalse(python_template_adapter.uses_antigravity_brain)
        parser = build_parser()
        help_text = parser.format_help()
        self.assertIn("swe-ai-bench", help_text)
        # Check monitor --brain-dir help (Rule 8 compliant)
        mon_actions = [a for a in parser._subparsers._group_actions[0].choices["monitor"]._actions if a.dest == "brain_dir"]
        self.assertEqual(len(mon_actions), 1)
        self.assertEqual(
            mon_actions[0].help,
            "Path to Antigravity brain directory (defaults to $ANTIGRAVITY_BRAIN_DIR, or auto-scans Antigravity CLI and IDE brain directories)",
        )

    def test_cli_run_matrix_validation_fails_fast_before_mining(self):
        empty_tasks = self.tmp_dir / "empty_tasks"
        out_dir = self.tmp_dir / "out"
        missing_matrix = self.tmp_dir / "does-not-exist.json"

        err_buf = io.StringIO()
        with patch("sys.stderr", err_buf):
            rc = cli_main(
                [
                    "run",
                    "--repo",
                    str(self.repo_dir),
                    "--tasks-dir",
                    str(empty_tasks),
                    "--output-dir",
                    str(out_dir),
                    "--matrix",
                    str(missing_matrix),
                ]
            )
        self.assertEqual(rc, 2)
        self.assertIn("does-not-exist.json", err_buf.getvalue())
        self.assertFalse(empty_tasks.exists())

        invalid_payloads = [
            "{not valid json",
            json.dumps({"tool": "agy", "model": "opus-5.5-high"}),
            json.dumps([]),
            json.dumps([{"tool": "agy", "model": "opus-5.5-high", "extra": True}]),
            json.dumps([{"tool": "   ", "model": "opus-5.5-high"}]),
            json.dumps([{"tool": "agy", "model": "   "}]),
            json.dumps([{"tool": "agy", "model": "opus-5.5-high", "command_template": "  "}]),
            json.dumps([{"tool": "agy", "model": "opus-5.5-high", "env": None}]),
            json.dumps([{"tool": "agy", "model": "opus-5.5-high", "env": {"KEY": 123}}]),
        ]
        for idx, payload in enumerate(invalid_payloads):
            bad_path = self.tmp_dir / f"bad_matrix_{idx}.json"
            bad_path.write_text(payload, encoding="utf-8")
            err_buf = io.StringIO()
            with patch("sys.stderr", err_buf):
                rc_bad = cli_main(
                    [
                        "run",
                        "--repo",
                        str(self.repo_dir),
                        "--tasks-dir",
                        str(empty_tasks),
                        "--output-dir",
                        str(out_dir),
                        "--matrix",
                        str(bad_path),
                    ]
                )
            self.assertEqual(rc_bad, 2, f"Expected exit 2 for payload #{idx}: {payload}")
            self.assertTrue(err_buf.getvalue().strip())
            self.assertFalse(empty_tasks.exists())

    def test_cli_monitor_multi_dir_and_follow_seeds_beyond_limit(self):
        cli_brain = self.tmp_dir / "cli_brain"
        ide_brain = self.tmp_dir / "ide_brain"
        (ide_brain / "tempmediaStorage").mkdir(parents=True)

        for idx, (root, name, mtime) in enumerate(
            [
                (cli_brain, "conv-newest", 3000.0),
                (ide_brain, "conv-older-1", 2000.0),
                (ide_brain, "conv-older-2", 1000.0),
            ],
            start=1,
        ):
            logs = root / name / ".system_generated" / "logs"
            logs.mkdir(parents=True)
            tfile = logs / "transcript.jsonl"
            tfile.write_text(
                json.dumps({"step_index": idx, "type": "PLANNER_RESPONSE", "status": "DONE", "content": f"msg-{name}"})
                + "\n\n",
                encoding="utf-8",
            )
            os.utime(tfile, (mtime, mtime))

        out_snap = io.StringIO()
        with patch("swe_ai_bench.adapters.resolve_brain_dirs", return_value=[cli_brain, ide_brain]), patch(
            "sys.stdout", out_snap
        ):
            rc = _run_monitor(brain_dir=None, limit=1, follow=False)
        self.assertEqual(rc, 0)
        snap_text = out_snap.getvalue()
        self.assertIn(str(cli_brain), snap_text)
        self.assertIn(str(ide_brain), snap_text)
        self.assertIn("conv-newest", snap_text)
        self.assertNotIn("tempmediaStorage", snap_text)

        # Follow mode with limit=1 must seed seen_counts for conv-older-1 and conv-older-2 too (no replay!)
        out_follow = io.StringIO()
        with patch("swe_ai_bench.adapters.resolve_brain_dirs", return_value=[cli_brain, ide_brain]), patch(
            "time.sleep", side_effect=KeyboardInterrupt
        ), patch("sys.stdout", out_follow):
            rc_follow = _run_monitor(brain_dir=None, limit=1, follow=True)
        self.assertEqual(rc_follow, 0)
        follow_text = out_follow.getvalue()
        self.assertNotIn("msg-conv-older-1", follow_text)
        self.assertNotIn("msg-conv-older-2", follow_text)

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
        timed_out: bool = False,
        regression_delta: int = 0,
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
                regression_delta=regression_delta,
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
                timed_out=timed_out,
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

    def test_runner_venv_path_virtual_env_and_telemetry_forwarding(self):
        orchestrator = BenchmarkOrchestrator(
            repo_path=self.repo_dir,
            tasks=[],
            matrix=[],
            output_dir=self.tmp_dir / "out",
        )
        wt = self.tmp_dir / "wt_with_venv"
        venv_bin = wt / ".venv" / "bin"
        venv_bin.mkdir(parents=True)

        # Populated PATH
        with patch.dict(os.environ, {"PATH": "/usr/bin:/bin", "VIRTUAL_ENV": "/other/venv"}, clear=False):
            rc, out = orchestrator._run_command_in_worktree(
                wt,
                [sys.executable, "-c", "import os; print(os.environ['PATH']); print(os.environ['VIRTUAL_ENV'])"],
            )
        self.assertEqual(rc, 0)
        lines = out.strip().splitlines()
        self.assertEqual(lines[0], f"{venv_bin}{os.pathsep}/usr/bin:/bin")
        self.assertEqual(lines[1], str(wt / ".venv"))

        # Empty PATH must not gain trailing os.pathsep
        with patch.dict(os.environ, {"PATH": ""}, clear=False):
            rc_empty, out_empty = orchestrator._run_command_in_worktree(
                wt,
                [sys.executable, "-c", "import os; print(repr(os.environ['PATH']))"],
            )
        self.assertEqual(rc_empty, 0)
        self.assertEqual(out_empty.strip(), repr(str(venv_bin)))

        # Worktree WITHOUT .venv/bin must leave PATH and VIRTUAL_ENV untouched
        wt_no_venv = self.tmp_dir / "wt_without_venv"
        wt_no_venv.mkdir(parents=True)
        with patch.dict(os.environ, {"PATH": "/usr/bin:/bin", "VIRTUAL_ENV": "/existing/venv"}, clear=False):
            rc_novenv, out_novenv = orchestrator._run_command_in_worktree(
                wt_no_venv,
                [sys.executable, "-c", "import os; print(os.environ['PATH']); print(os.environ['VIRTUAL_ENV'])"],
            )
        self.assertEqual(rc_novenv, 0)
        novenv_lines = out_novenv.strip().splitlines()
        self.assertEqual(novenv_lines[0], "/usr/bin:/bin")
        self.assertEqual(novenv_lines[1], "/existing/venv")

        # Verify evaluate_single_run forwards transcript_path and worktree_path to parse_agent_telemetry
        from swe_ai_bench.miner import MineConfig

        tasks = GitTaskMiner(self.repo_dir).mine_tasks(
            output_dir=self.tmp_dir / "fwd_tasks", config=MineConfig(max_tasks=1, min_src_lines=1)
        )
        captured_kwargs: dict[str, object] = {}

        def _spy_parse(*args, **kwargs):
            captured_kwargs.update(kwargs)
            return {
                "total_turns": 1,
                "patch_application_failures": 0,
                "files_inspected": 1,
                "files_edited": 0,
                "file_relevance_precision": 1.0,
                "error_self_correction_ratio": 1.0,
                "prompt_tokens": 250,
                "completion_tokens": 80,
                "token_in_out_ratio": 3.12,
                "estimated_cost_usd": 0.001,
            }

        entry = MatrixEntry(
            tool="custom",
            model="opus-5.5-high",
            command_template='python3 -c "print(\'ok\')"',
        )
        with patch("swe_ai_bench.runner.parse_agent_telemetry", side_effect=_spy_parse):
            orchestrator.evaluate_single_run(task=tasks[0], entry=entry)
        self.assertIn("transcript_path", captured_kwargs)
        self.assertIn("worktree_path", captured_kwargs)
        self.assertIsInstance(captured_kwargs["worktree_path"], Path)

    def test_report_timeout_badges_dynamic_regressions_and_markdown_pipe_escaping(self):
        records = [
            # Winner A1 + A2 + Lowest CPRT, timed_out=True, 2 regressions
            self._make_record(
                "TASK-001-pipe",
                "agy",
                "gemini-4-neon-high",
                True,
                latency=300.1,
                cost=0.10,
                churn=1.0,
                timed_out=True,
                regression_delta=2,
            ),
            # Timed-out Contender (100% pass, 1 regression, neither A1/A2/Lowest CPRT)
            self._make_record(
                "TASK-001-pipe",
                "agy",
                "opus-5.5-high",
                True,
                latency=300.2,
                cost=0.50,
                churn=2.5,
                timed_out=True,
                regression_delta=1,
            ),
            # Non-timed-out run (must NOT get timeout badge)
            self._make_record(
                "TASK-001-pipe",
                "claude-code",
                "claude-opus-5-5",
                False,
                latency=20.0,
                cost=0.40,
                churn=3.0,
                timed_out=False,
                regression_delta=0,
            ),
        ]
        task_catalog = {
            "TASK-001-pipe": {
                "short_id": "TASK-001",
                "title": "Fix A | B pricing",
                "difficulty": "Standard",
                "summary": "Handles X | Y cases",
                "criteria": "Pass tests a | b",
                "files": "src/a.py | src/b.py",
            }
        }
        out_dir = self.tmp_dir / "timeout_rep"
        paths = generate_reports(records, out_dir, task_catalog=task_catalog)
        md_text = paths["markdown"].read_text(encoding="utf-8")
        html_text = paths["html"].read_text(encoding="utf-8")

        # Markdown checks
        self.assertEqual(md_text.count("**PASS** (⏱️ TIMEOUT)"), 2)
        self.assertNotIn("**FAIL** (⏱️ TIMEOUT)", md_text)
        # Appears once in Tier 1.1 Executive Leaderboard (P50 / P95 latency)
        self.assertEqual(md_text.count("300.1s / 300.1s (1 ⏱️)"), 1)
        self.assertEqual(md_text.count("300.2s / 300.2s (1 ⏱️)"), 1)
        self.assertNotIn("20.0s (0 ⏱️)", md_text)
        # Dynamic Angle 2 regression reporting in Tier 1 Winner & Tier 2.1 Outcome Pillar
        tier1_md = md_text.split("## 1. Executive Verdict")[1].split("## 2.")[0]
        self.assertIn("2 regressions", tier1_md)
        self.assertNotIn("0 regressions", tier1_md)
        tier2_md = md_text.split("## 2. Four-Pillar Breakdown")[1].split("## 3.")[0]
        self.assertIn("100.0% (1/1 · 2 P2P)", tier2_md)
        self.assertIn("100.0% (1/1 · 1 P2P)", tier2_md)
        # Markdown pipe escaping in ## 2 Task Catalog (title, summary, files, criteria) and ## 5 <abbr title>
        self.assertIn(r"Fix A \| B pricing", md_text)
        self.assertIn(r"Handles X \| Y cases", md_text)
        self.assertIn(r"src/a.py \| src/b.py", md_text)
        self.assertIn(r"Pass tests a \| b", md_text)
        self.assertIn("Fix A &#124; B pricing", md_text)

        # HTML checks
        self.assertEqual(html_text.count("<span class='status timeout'>⏱️ TIMEOUT</span>"), 2)
        self.assertEqual(html_text.count('<span class="timeout-pill">⏱️ 1/1 Timed Out</span>'), 2)
        # Per-task latency chart clock marker
        self.assertIn("<strong>300.1s ⏱️</strong>", html_text)
        # Contender badge must NOT be suppressed by timeout pill
        self.assertIn("⚖️ Contender", html_text)
        # HTML Leaderboard latency includes timeout count
        self.assertIn("300.1s (1 ⏱️)", html_text)
        # Dynamic Angle 2 hero callout regression count (not hardcoded 0 regressions)
        self.assertIn("<strong>2 regressions</strong>", html_text)
        self.assertNotIn("<strong>0 regressions</strong>", html_text)
        # Fallback CSS rule for legacy Standard difficulty badge
        self.assertIn(".diff-standard {", html_text)

    def test_runner_hard_fails_when_test_patch_apply_fails(self):
        bad_patch = self.tmp_dir / "bad_test.diff"
        bad_patch.write_text(
            "diff --git a/tests/test_pricing.py b/tests/test_pricing.py\n"
            "--- a/tests/test_pricing.py\n"
            "+++ b/tests/test_pricing.py\n"
            "@@ -99,1 +99,2 @@\n"
            "-nonexistent context line\n"
            "+broken patch line\n",
            encoding="utf-8",
        )
        from swe_ai_bench.models import TaskSpec

        task = TaskSpec(
            task_id="TASK-BAD-PATCH",
            base_commit=self.c1_sha,
            prompt="Fix pricing",
            test_patch_path=bad_patch,
        )
        orchestrator = BenchmarkOrchestrator(
            repo_path=self.repo_dir,
            tasks=[task],
            matrix=[],
            output_dir=self.tmp_dir / "bad_patch_out",
            test_cmd=["python3", "-m", "unittest", "discover", "tests", "-v"],
        )
        entry = MatrixEntry(
            tool="custom",
            model="opus-5.5-high",
            command_template='python3 -c "print(\'ok\')"',
        )
        with (
            patch.object(orchestrator, "_run_command_in_worktree") as mock_cmd,
            patch.object(orchestrator, "_run_command_with_timeout") as mock_cmd_to,
            patch.object(orchestrator, "_get_or_compute_baseline") as mock_base,
        ):
            rec = orchestrator.evaluate_single_run(task=task, entry=entry)
        mock_cmd.assert_not_called()
        mock_cmd_to.assert_not_called()
        mock_base.assert_not_called()
        self.assertFalse(rec.correctness.pass_at_1)
        self.assertEqual(rec.correctness.failure_reason, "patch_apply_failed")
        self.assertEqual(rec.correctness.tests_passed, 0)
        self.assertEqual(rec.correctness.tests_failed, 1)
        self.assertEqual(rec.correctness.verification_exit_code, 1)
        verify_log = (self.tmp_dir / "bad_patch_out" / rec.meta.artifact_dir / "verify.log").read_text(encoding="utf-8")
        self.assertTrue(bool(verify_log.strip()))

    def test_cli_mine_tasks_flags_summary_dry_run_and_fail_fast_exit_2(self):
        parser = build_parser()
        # Verify defaults for all 23 new flags
        ns_def = parser.parse_args(["mine-tasks", "--repo", str(self.repo_dir)])
        self.assertEqual(ns_def.max_tasks, 10)
        self.assertEqual(ns_def.max_commits, 500)
        self.assertIsNone(ns_def.rev_range)
        self.assertIsNone(ns_def.since)
        self.assertIsNone(ns_def.until)
        self.assertEqual(ns_def.history_mode, "auto")
        self.assertEqual(ns_def.strategy, "balanced")
        self.assertEqual(ns_def.min_lines, 5)
        self.assertEqual(ns_def.max_lines, 250)
        self.assertEqual(ns_def.max_files, 6)
        self.assertEqual(ns_def.max_hunks, 24)
        self.assertEqual(ns_def.min_test_lines, 1)
        self.assertEqual(ns_def.max_test_lines, 1000)
        self.assertEqual(ns_def.difficulty_mix, "30,50,20")
        self.assertTrue(ns_def.slice_on_shortfall)
        self.assertTrue(ns_def.refine_prompts)
        self.assertEqual(ns_def.refine_timeout, 180)
        self.assertEqual(ns_def.refine_max_retries, 1)
        self.assertEqual(ns_def.prompt_hints, "dir")
        self.assertEqual(ns_def.include_path, [])
        self.assertEqual(ns_def.exclude_path, [])
        self.assertEqual(ns_def.lang, [])
        self.assertFalse(ns_def.allow_mixed_stacks)
        self.assertFalse(ns_def.allow_manifest_changes)
        self.assertFalse(ns_def.include_noise)
        self.assertFalse(ns_def.auto_test_cmd)
        self.assertFalse(ns_def.verify)
        self.assertIsNone(ns_def.verify_cmd)
        self.assertEqual(ns_def.verify_timeout, 120)
        self.assertFalse(ns_def.dry_run)
        self.assertFalse(ns_def.overwrite)

        # Verify custom values across all 23 flags
        ns_full = parser.parse_args(
            [
                "mine-tasks",
                "--repo",
                str(self.repo_dir),
                "--output",
                str(self.tmp_dir / "out"),
                "--max-tasks",
                "4",
                "--max-commits",
                "200",
                "--rev-range",
                "HEAD~1..HEAD",
                "--since",
                "2026-01-01",
                "--until",
                "2026-12-31",
                "--history-mode",
                "merges",
                "--strategy",
                "recent",
                "--min-lines",
                "3",
                "--max-lines",
                "150",
                "--max-files",
                "5",
                "--min-test-lines",
                "2",
                "--prompt-hints",
                "none",
                "--include-path",
                "src/**",
                "--include-path",
                "tests/**",
                "--exclude-path",
                "tests/fixtures/**",
                "--lang",
                "python",
                "--allow-mixed-stacks",
                "--allow-manifest-changes",
                "--include-noise",
                "--auto-test-cmd",
                "--verify",
                "--verify-cmd",
                "pytest -q",
                "--verify-timeout",
                "45",
                "--dry-run",
                "--overwrite",
            ]
        )
        self.assertEqual(ns_full.max_commits, 200)
        self.assertEqual(ns_full.history_mode, "merges")
        self.assertEqual(ns_full.strategy, "recent")
        self.assertEqual(ns_full.prompt_hints, "none")
        self.assertEqual(ns_full.include_path, ["src/**", "tests/**"])
        self.assertEqual(ns_full.exclude_path, ["tests/fixtures/**"])
        self.assertEqual(ns_full.lang, ["python"])
        self.assertTrue(ns_full.allow_mixed_stacks)
        self.assertTrue(ns_full.allow_manifest_changes)
        self.assertTrue(ns_full.include_noise)
        self.assertTrue(ns_full.auto_test_cmd)
        self.assertTrue(ns_full.verify)
        self.assertEqual(ns_full.verify_cmd, "pytest -q")
        self.assertEqual(ns_full.verify_timeout, 45)
        self.assertTrue(ns_full.dry_run)
        self.assertTrue(ns_full.overwrite)

        # --dry-run exits 0, prints [DRY RUN] + candidate row + rejection count, writes 0 dirs
        dry_out = self.tmp_dir / "cli_dry_out"
        buf_out = io.StringIO()
        with patch("sys.stdout", buf_out):
            rc_dry = cli_main(
                ["mine-tasks", "--repo", str(self.repo_dir), "--output", str(dry_out), "--min-lines", "1", "--dry-run"]
            )
        self.assertEqual(rc_dry, 0)
        self.assertFalse(dry_out.exists())
        dry_txt = buf_out.getvalue()
        self.assertIn("[DRY RUN]", dry_txt)
        self.assertIn("TASK-001-", dry_txt)
        self.assertIn("bugfix", dry_txt)
        self.assertIn("root_commit", dry_txt)

        # --no-refine normal run exits 0, writes tasks without invoking TaskPromptRefiner, prints Mined summary table
        real_out = self.tmp_dir / "cli_real_out"
        buf_real = io.StringIO()
        with patch("swe_ai_bench.refiner.TaskPromptRefiner.refine_tasks") as mock_no_ref, patch("sys.stdout", buf_real):
            rc_real = cli_main(
                ["mine-tasks", "--repo", str(self.repo_dir), "--output", str(real_out), "--min-lines", "1", "--no-refine"]
            )
        self.assertEqual(rc_real, 0)
        mock_no_ref.assert_not_called()
        self.assertTrue(real_out.is_dir())
        real_txt = buf_real.getvalue()
        self.assertIn("Mined 1 benchmark tasks", real_txt)
        self.assertIn("TASK-001-", real_txt)

        # Default --refine ON invokes TaskPromptRefiner for non-sliced tasks and fails closed (exit 1) on refine error
        from swe_ai_bench.refiner import RefineSummary, TaskRefineResult

        ref_ok_out = self.tmp_dir / "cli_refine_ok_out"
        def _fake_refine_ok(tasks_dir, cfg):
            tids = list(cfg.task_ids)
            return RefineSummary(
                tasks_dir=tasks_dir,
                tool=cfg.tool,
                model=cfg.model,
                results=[
                    TaskRefineResult(task_id=tid, status="refined", attempts=1, prompt_quality="ready")
                    for tid in tids
                ],
            )
        buf_ref_ok = io.StringIO()
        with patch("swe_ai_bench.refiner.TaskPromptRefiner.refine_tasks", side_effect=_fake_refine_ok) as mock_ref_ok, patch(
            "sys.stdout", buf_ref_ok
        ):
            rc_ref_ok = cli_main(
                ["mine-tasks", "--repo", str(self.repo_dir), "--output", str(ref_ok_out), "--min-lines", "1"]
            )
        self.assertEqual(rc_ref_ok, 0)
        mock_ref_ok.assert_called_once()
        ref_cfg_passed = mock_ref_ok.call_args.args[1]
        self.assertFalse(ref_cfg_passed.only_needs_review)
        self.assertTrue(ref_cfg_passed.fail_on_error)
        self.assertEqual(len(ref_cfg_passed.task_ids), 1)
        self.assertIn("refined=1, skipped=0, failed=0", buf_ref_ok.getvalue())

        # Fail-closed exit 1 when any task fails refinement
        ref_fail_out = self.tmp_dir / "cli_refine_fail_out"
        def _fake_refine_fail(tasks_dir, cfg):
            return RefineSummary(
                tasks_dir=tasks_dir,
                tool=cfg.tool,
                model=cfg.model,
                results=[
                    TaskRefineResult(
                        task_id=cfg.task_ids[0],
                        status="failed",
                        attempts=1,
                        prompt_quality="needs_review",
                        error="synthesizer error",
                    )
                ],
            )
        buf_ref_fail = io.StringIO()
        err_ref_fail = io.StringIO()
        with patch("swe_ai_bench.refiner.TaskPromptRefiner.refine_tasks", side_effect=_fake_refine_fail), patch(
            "sys.stdout", buf_ref_fail
        ), patch("sys.stderr", err_ref_fail):
            rc_ref_fail = cli_main(
                ["mine-tasks", "--repo", str(self.repo_dir), "--output", str(ref_fail_out), "--min-lines", "1"]
            )
        self.assertEqual(rc_ref_fail, 1)
        self.assertIn("Error:", err_ref_fail.getvalue())

        # Exclude sliced_commit tasks from mandatory refine_tasks; skip refiner when all selected tasks are sliced
        from swe_ai_bench.miner import MinedCandidateSummary, MiningSummary

        mixed_summary = MiningSummary(
            scanned_commits=2,
            candidates_passed_static=2,
            selected_tasks=[],
            selected_summaries=[
                MinedCandidateSummary(
                    task_id="TASK-001-a",
                    commit_sha="a" * 40,
                    category="bugfix",
                    difficulty="Easy",
                    src_files_count=1,
                    src_lines=10,
                    test_added_lines=5,
                    verified=True,
                    warnings=(),
                    meta={},
                    task_origin="commit",
                ),
                MinedCandidateSummary(
                    task_id="TASK-002-b-s1",
                    commit_sha="b" * 40,
                    category="bugfix",
                    difficulty="Easy",
                    src_files_count=1,
                    src_lines=12,
                    test_added_lines=4,
                    verified=True,
                    warnings=(),
                    meta={},
                    task_origin="sliced_commit",
                ),
            ],
        )
        slice_only_summary = MiningSummary(
            scanned_commits=1,
            candidates_passed_static=1,
            selected_tasks=[],
            selected_summaries=[mixed_summary.selected_summaries[1]],
        )
        with patch("swe_ai_bench.miner.GitTaskMiner.mine_tasks_with_summary", return_value=mixed_summary), patch(
            "swe_ai_bench.refiner.TaskPromptRefiner.refine_tasks", side_effect=_fake_refine_ok
        ) as mock_mixed_ref, patch("sys.stdout", io.StringIO()):
            rc_mixed = cli_main(
                ["mine-tasks", "--repo", str(self.repo_dir), "--output", str(self.tmp_dir / "mixed_out")]
            )
        self.assertEqual(rc_mixed, 0)
        mock_mixed_ref.assert_called_once()
        self.assertEqual(mock_mixed_ref.call_args.args[1].task_ids, ("TASK-001-a",))

        with patch("swe_ai_bench.miner.GitTaskMiner.mine_tasks_with_summary", return_value=slice_only_summary), patch(
            "swe_ai_bench.refiner.TaskPromptRefiner.refine_tasks"
        ) as mock_slice_only_ref, patch("sys.stdout", io.StringIO()):
            rc_slice_only = cli_main(
                ["mine-tasks", "--repo", str(self.repo_dir), "--output", str(self.tmp_dir / "slice_only_out")]
            )
        self.assertEqual(rc_slice_only, 0)
        mock_slice_only_ref.assert_not_called()

        # Fail-fast exit code 2 on invalid CLI arguments, quotes, refs, missing/non-Git repo, or invalid --refine-*
        non_git = self.tmp_dir / "non_git_cli"
        non_git.mkdir()
        bad_invocations = [
            ["mine-tasks", "--repo", str(self.repo_dir), "--max-tasks", "0"],
            ["mine-tasks", "--repo", str(self.repo_dir), "--min-lines", "50", "--max-lines", "10"],
            ["mine-tasks", "--repo", str(self.repo_dir), "--verify-timeout", "0"],
            ["mine-tasks", "--repo", str(self.repo_dir), "--verify-cmd", ""],
            ["mine-tasks", "--repo", str(self.repo_dir), "--verify-cmd", "unterminated 'quote"],
            ["mine-tasks", "--repo", str(self.repo_dir), "--rev-range=--exec=id"],
            ["mine-tasks", "--repo", str(self.repo_dir), "--rev-range", "a b"],
            ["mine-tasks", "--repo", str(self.repo_dir), "--rev-range", "nonexistent_ref_xyz"],
            ["mine-tasks", "--repo", str(self.tmp_dir / "does_not_exist")],
            ["mine-tasks", "--repo", str(non_git)],
            ["mine-tasks", "--repo", str(self.repo_dir), "--refine-timeout", "0"],
            ["mine-tasks", "--repo", str(self.repo_dir), "--refine-max-retries", "9"],
            ["mine-tasks", "--repo", str(self.repo_dir), "--refine-command-template", ""],
            ["mine-tasks", "--repo", str(self.repo_dir), "--refine-tool", "nonexistent_tool_xyz", "--dry-run"],
        ]
        for idx, argv in enumerate(bad_invocations):
            fail_out = self.tmp_dir / f"fail_out_{idx}"
            err_buf = io.StringIO()
            with self.subTest(argv=argv), patch("sys.stderr", err_buf):
                rc = cli_main([*argv, "--output", str(fail_out)])
            self.assertEqual(rc, 2)
            self.assertIn("Error:", err_buf.getvalue())
            self.assertFalse(fail_out.exists())

        # run auto-mining fallback when --tasks-dir is empty invokes GitTaskMiner cleanly
        auto_repo = self.tmp_dir / "auto_run_repo"
        auto_repo.mkdir(parents=True, exist_ok=True)
        _init_demo_git_repo(auto_repo)
        import subprocess
        from swe_ai_bench.sandbox import _clean_git_env

        git_env_auto = _clean_git_env()
        (auto_repo / "src" / "extra_auto.py").write_text(
            "\n".join(f"AUTO_VAL_{i} = {i}" for i in range(6)) + "\n",
            encoding="utf-8",
        )
        (auto_repo / "tests" / "test_extra_auto.py").write_text(
            "def test_extra_auto():\n    assert True\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "add", "."], cwd=auto_repo, env=git_env_auto, check=True)
        subprocess.run(
            [
                "git",
                "commit",
                "-m",
                "feat: add scoped auto helper module\n\nAdds six constants for auto-mining test coverage.",
            ],
            cwd=auto_repo,
            env=git_env_auto,
            check=True,
            capture_output=True,
        )
        auto_tasks = self.tmp_dir / "auto_run_tasks"
        auto_out = self.tmp_dir / "auto_run_out"
        matrix_file = self.tmp_dir / "auto_matrix.json"
        matrix_file.write_text(
            json.dumps(
                [
                    {
                        "tool": "custom",
                        "model": "opus-5.5-high",
                        "command_template": 'python3 -c "print(\'ok\')"',
                    }
                ]
            ),
            encoding="utf-8",
        )
        run_out_buf = io.StringIO()
        with patch("sys.stdout", run_out_buf):
            rc_run = cli_main(
                [
                    "run",
                    "--repo",
                    str(auto_repo),
                    "--tasks-dir",
                    str(auto_tasks),
                    "--output-dir",
                    str(auto_out),
                    "--matrix",
                    str(matrix_file),
                ]
            )
        self.assertEqual(rc_run, 0)
        self.assertTrue(auto_tasks.is_dir())
        self.assertEqual(len(list(auto_tasks.glob("TASK-*"))), 1)

    def test_pyproject_python_314_floor_and_tool_pins(self):
        import tomllib

        repo_root = Path(__file__).resolve().parent.parent
        data = tomllib.loads((repo_root / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertEqual(data["project"]["requires-python"], ">=3.14")
        self.assertEqual(data["project"]["dependencies"], [])
        self.assertEqual(data["tool"]["ruff"]["target-version"], "py314")
        self.assertEqual(data["tool"]["mypy"]["python_version"], "3.14")


if __name__ == "__main__":
    unittest.main()

