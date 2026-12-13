"""Comprehensive TDD test suite for Benchmark Matrix Hardening (v1.3)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any
import unittest

from swe_ai_bench.models import (
    BenchmarkRunRecord,
    CorrectnessMetrics,
    EconomicsMetrics,
    EfficiencyMetrics,
    HygieneMetrics,
    MatrixEntry,
    RunMeta,
    TaskSpec,
    normalize_canonical_model,
)
from swe_ai_bench.sandbox import WorktreeSandbox, _clean_git_env, run_command_in_worktree
from tests.test_sandbox_and_miner import _init_demo_git_repo


class TestGroup1ModelsAndSandbox(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="swe_bench_hardening_g1_"))
        self.repo_dir = self.tmp_dir / "repo"
        self.repo_dir.mkdir()
        self.c1_sha, self.c2_sha = _init_demo_git_repo(self.repo_dir)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_normalize_canonical_model_and_matrix_entry_properties(self) -> None:
        cases = {
            "opus-5.5-high": "claude-opus-5-5",
            "claude-opus-5.5": "claude-opus-5-5",
            "claude-opus-5-5": "claude-opus-5-5",
            "sonnet-4.6-xhigh": "claude-sonnet-4-6",
            "haiku-5.5-low": "claude-haiku-5-5",
            "gemini-4-neon-high": "gemini-4-neon",
            "gpt-5.2-medium": "gpt-5.2",
            "  GPT-5.4-MAX  ": "gpt-5.4",
            "custom-model-none": "custom-model",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(normalize_canonical_model(raw), expected)

        default_entry = MatrixEntry(tool="antigravity", model="opus-5.5-high")
        self.assertEqual(default_entry.config_id, "antigravity:opus-5.5-high")
        self.assertEqual(default_entry.display_label, "antigravity / opus-5.5-high")
        self.assertEqual(default_entry.effective_canonical_model, "claude-opus-5-5")

        custom_entry = MatrixEntry(
            tool="antigravity",
            model="opus-5.5-high",
            id="agy-opus-custom",
            label="AGY Opus Custom",
            canonical_model="opus-canonical-override",
            argv=("my-cli", "--model", "{model}", "{prompt}"),
            timeout_seconds=900,
            pricing={"input": 4.0, "output": 20.0, "cache_read": 0.4, "cache_write": 5.0},
        )
        self.assertEqual(custom_entry.config_id, "agy-opus-custom")
        self.assertEqual(custom_entry.display_label, "AGY Opus Custom")
        self.assertEqual(custom_entry.effective_canonical_model, "opus-canonical-override")
        self.assertEqual(custom_entry.timeout_seconds, 900)
        self.assertEqual(custom_entry.argv, ("my-cli", "--model", "{model}", "{prompt}"))

    def test_run_meta_post_init_and_legacy_from_dict_backfills(self) -> None:
        meta = RunMeta(
            repo_path="/tmp/repo",
            base_commit="abc",
            task="TASK-001",
            tool="antigravity",
            model="opus-5.5-high",
        )
        self.assertEqual(meta.config_id, "antigravity:opus-5.5-high")
        self.assertEqual(meta.label, "antigravity / opus-5.5-high")
        self.assertEqual(meta.canonical_model, "claude-opus-5-5")
        self.assertEqual(meta.trial_index, 1)

        legacy_timeout_payload = {
            "benchmark_run_id": "agy-opus-TASK-001",
            "timestamp": "2026-12-10T00:00:00Z",
            "meta": {
                "repo_path": "/tmp/repo",
                "base_commit": "abc",
                "task": "TASK-001",
                "tool": "agy",
                "model": "opus-5.5-high",
                "future_extra_field": "ignored",
            },
            "correctness": {
                "pass_at_1": False,
                "tests_passed": 1,
                "tests_failed": 2,
                "regression_delta": 0,
                "verification_exit_code": 1,
                "future_corr_field": 42,
            },
            "efficiency": {
                "total_turns": 5,
                "patch_application_failures": 0,
                "files_inspected": 3,
                "files_edited": 1,
                "file_relevance_precision": 0.5,
                "error_self_correction_ratio": 1.0,
            },
            "economics": {
                "prompt_tokens": 10000,
                "completion_tokens": 500,
                "token_in_out_ratio": 20.0,
                "wall_clock_seconds": 300.1,
                "timed_out": True,
                "estimated_cost_usd": 0.05,
                "unknown_econ_key": True,
            },
            "hygiene": {
                "lines_added": 5,
                "lines_deleted": 2,
                "ground_truth_lines_changed": 7,
                "diff_churn_score": 1.0,
                "dependency_hallucination_count": 0,
                "new_linter_warnings": 0,
            },
        }
        rec = BenchmarkRunRecord.from_dict(legacy_timeout_payload)
        self.assertEqual(rec.meta.config_id, "agy:opus-5.5-high")
        self.assertEqual(rec.meta.canonical_model, "claude-opus-5-5")
        self.assertEqual(rec.correctness.failure_reason, "timeout")
        self.assertEqual(rec.economics.uncached_input_tokens, 10000)
        self.assertEqual(rec.economics.cache_read_tokens, 0)
        self.assertEqual(rec.economics.cache_hit_rate, 0.0)
        self.assertEqual(rec.economics.telemetry_source, "unknown")

        # Also test legacy non-timeout failure and legacy pass
        legacy_fail = dict(legacy_timeout_payload)
        legacy_fail["economics"] = dict(legacy_timeout_payload["economics"], timed_out=False)
        rec_fail = BenchmarkRunRecord.from_dict(legacy_fail)
        self.assertEqual(rec_fail.correctness.failure_reason, "test_failed")

        legacy_pass = dict(legacy_timeout_payload)
        legacy_pass["correctness"] = dict(legacy_timeout_payload["correctness"], pass_at_1=True)
        rec_pass = BenchmarkRunRecord.from_dict(legacy_pass)
        self.assertEqual(rec_pass.correctness.failure_reason, "passed")

    def test_isolated_sandbox_hides_future_history_preserves_export_ignore_and_handles_bare_repo(self) -> None:
        git_env = _clean_git_env()
        # Create a repo with .gitattributes marking tests/ export-ignore at C1, plus tag & future commit C2
        attr_repo = self.tmp_dir / "attr_repo"
        attr_repo.mkdir()
        subprocess.run(["git", "init", "-b", "main"], cwd=attr_repo, env=git_env, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=attr_repo, env=git_env, check=True)
        subprocess.run(["git", "config", "user.name", "T"], cwd=attr_repo, env=git_env, check=True)
        (attr_repo / ".gitattributes").write_text("tests/ export-ignore\n", encoding="utf-8")
        (attr_repo / "src").mkdir()
        (attr_repo / "tests").mkdir()
        (attr_repo / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
        (attr_repo / "tests" / "test_app.py").write_text("assert True\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=attr_repo, env=git_env, check=True)
        subprocess.run(["git", "commit", "-m", "base C1"], cwd=attr_repo, env=git_env, check=True, capture_output=True)
        base_sha = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=attr_repo, env=git_env, check=True, capture_output=True, text=True
        ).stdout.strip()

        (attr_repo / "src" / "app.py").write_text("x = 2\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=attr_repo, env=git_env, check=True)
        subprocess.run(["git", "commit", "-m", "future secret fix C2"], cwd=attr_repo, env=git_env, check=True, capture_output=True)
        future_sha = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=attr_repo, env=git_env, check=True, capture_output=True, text=True
        ).stdout.strip()
        subprocess.run(["git", "tag", "v2.0", future_sha], cwd=attr_repo, env=git_env, check=True)

        with WorktreeSandbox(attr_repo, base_sha) as sb:
            rev_count = subprocess.run(
                ["git", "rev-list", "--all", "--count"],
                cwd=sb.worktree_path,
                env=git_env,
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
            self.assertEqual(rev_count, "1")
            show_future = subprocess.run(
                ["git", "show", future_sha],
                cwd=sb.worktree_path,
                env=git_env,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(show_future.returncode, 0)
            tags = subprocess.run(
                ["git", "tag", "-l"], cwd=sb.worktree_path, env=git_env, check=True, capture_output=True, text=True
            ).stdout.strip()
            self.assertEqual(tags, "")
            remotes = subprocess.run(
                ["git", "remote", "-v"], cwd=sb.worktree_path, env=git_env, check=True, capture_output=True, text=True
            ).stdout.strip()
            self.assertEqual(remotes, "")
            # export-ignore file MUST still be present!
            self.assertTrue((sb.worktree_path / "tests" / "test_app.py").is_file())
            self.assertEqual((sb.worktree_path / "src" / "app.py").read_text(encoding="utf-8"), "x = 1\n")

        # Source repo .git/worktrees should never have been created
        self.assertFalse((attr_repo / ".git" / "worktrees").exists())

        # Bare source repo must also work cleanly
        bare_repo = self.tmp_dir / "bare.git"
        subprocess.run(
            ["git", "clone", "--bare", str(attr_repo), str(bare_repo)],
            env=git_env,
            check=True,
            capture_output=True,
        )
        with WorktreeSandbox(bare_repo, base_sha) as bare_sb:
            self.assertEqual((bare_sb.worktree_path / "src" / "app.py").read_text(encoding="utf-8"), "x = 1\n")
            self.assertTrue((bare_sb.worktree_path / "tests" / "test_app.py").is_file())

    def test_sandbox_invalid_base_commit_cleans_up_and_agent_commit_diff_and_patch_reset(self) -> None:
        git_env = _clean_git_env()
        for bad_ref in ("", "   ", "--exec=id", "bad\x00ref", "deadbeefdeadbeefdeadbeefdeadbeefdeadbeef"):
            with self.subTest(bad_ref=bad_ref):
                sb = WorktreeSandbox(self.repo_dir, bad_ref)
                with self.assertRaises((ValueError, subprocess.CalledProcessError)):
                    sb.__enter__()
                if sb._parent_tmp is not None:
                    self.assertFalse(sb._parent_tmp.exists())

        # Track uv.lock at C1 so we can verify uv.lock reset even if agent commits it!
        (self.repo_dir / "uv.lock").write_text("v1\n", encoding="utf-8")
        subprocess.run(["git", "add", "uv.lock"], cwd=self.repo_dir, env=git_env, check=True)
        subprocess.run(["git", "commit", "-m", "add uv.lock"], cwd=self.repo_dir, env=git_env, check=True, capture_output=True)
        head_sha = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=self.repo_dir, env=git_env, check=True, capture_output=True, text=True
        ).stdout.strip()

        patch_file = self.tmp_dir / "test_reset.diff"
        patch_file.write_text(
            "diff --git a/tests/test_pricing.py b/tests/test_pricing.py\n"
            "--- a/tests/test_pricing.py\n"
            "+++ b/tests/test_pricing.py\n"
            "@@ -7,3 +7,6 @@\n"
            " \n"
            "     def test_twenty_percent_discount(self):\n"
            "         self.assertEqual(apply_discount(200.0, 20.0), 160.0)\n"
            "+\n"
            "+    def test_extra(self):\n"
            "+        self.assertEqual(apply_discount(100.0, 10.0), 90.0)\n",
            encoding="utf-8",
        )
        bad_patch = self.tmp_dir / "bad.diff"
        bad_patch.write_text(
            "diff --git a/src/pricing.py b/src/pricing.py\n"
            "--- a/src/pricing.py\n"
            "+++ b/src/pricing.py\n"
            "@@ -99,1 +99,1 @@\n"
            "-nope\n"
            "+yes\n",
            encoding="utf-8",
        )

        with WorktreeSandbox(self.repo_dir, head_sha) as sb:
            # Agent edits src/pricing.py, mutates uv.lock AND mutates tests/test_pricing.py, then commits!
            (sb.worktree_path / "src" / "pricing.py").write_text(
                "def apply_discount(price: float, pct: float) -> float:\n    return round(price * (1.0 - pct / 100.0), 3)\n",
                encoding="utf-8",
            )
            (sb.worktree_path / "uv.lock").write_text("mutated_v2\n", encoding="utf-8")
            (sb.worktree_path / "tests" / "test_pricing.py").write_text("# tampered by agent\n", encoding="utf-8")
            subprocess.run(["git", "add", "-A"], cwd=sb.worktree_path, env=git_env, check=True)
            subprocess.run(["git", "commit", "-m", "agent commit"], cwd=sb.worktree_path, env=git_env, check=True, capture_output=True)

            stats = sb.capture_diff_stats()
            self.assertIn("src/pricing.py", stats["edited_files"])
            self.assertNotIn("uv.lock", stats["edited_files"])
            self.assertEqual((sb.worktree_path / "uv.lock").read_text(encoding="utf-8"), "v1\n")
            self.assertGreater(stats["lines_added"], 0)

            # apply_patch must reset tests/test_pricing.py to base snapshot (NOT agent's commit HEAD!)
            self.assertTrue(sb.apply_patch(patch_file))
            self.assertEqual(sb.last_patch_error, "")
            self.assertIn("test_extra", (sb.worktree_path / "tests" / "test_pricing.py").read_text(encoding="utf-8"))

            # Failing patch must populate last_patch_error
            self.assertFalse(sb.apply_patch(bad_patch))
            self.assertTrue(bool(sb.last_patch_error.strip()))

    def test_sandbox_restores_parent_venv_editable_pths_under_lock(self) -> None:
        from concurrent.futures import ThreadPoolExecutor
        import swe_ai_bench.sandbox as sb_mod

        sp_dir = self.repo_dir / ".venv" / "lib" / "python3.14" / "site-packages"
        sp_dir.mkdir(parents=True)
        pth_file = sp_dir / "_editable_impl_demo.pth"
        repo_resolved = str(self.repo_dir.resolve())
        pth_file.write_text(f"{repo_resolved}/src\n", encoding="utf-8")

        def _worker() -> None:
            with WorktreeSandbox(self.repo_dir, self.c1_sha) as sb:
                # Simulate an in-sandbox tool rewriting editable .pth to sandbox worktree
                with sb_mod._VENV_PTH_LOCK:
                    pth_file.write_text(f"{sb.worktree_path.resolve()}/src\n", encoding="utf-8")

        with ThreadPoolExecutor(max_workers=3) as pool:
            futs = [pool.submit(_worker) for _ in range(3)]
            for fut in futs:
                fut.result()

        self.assertEqual(pth_file.read_text(encoding="utf-8"), f"{repo_resolved}/src\n")

    @unittest.skipUnless(os.name == "posix", "POSIX process group test")
    def test_run_command_in_worktree_kills_grandchild_process_group_on_timeout(self) -> None:
        pid_file = self.tmp_dir / "grandchild.pid"
        script = (
            "import subprocess, sys, time; "
            f"child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
            f"open({str(pid_file)!r}, 'w').write(str(child.pid)); "
            "time.sleep(60)"
        )
        rc, _out, timed_out = run_command_in_worktree(
            self.tmp_dir, [sys.executable, "-c", script], timeout_seconds=1
        )
        self.assertTrue(timed_out)
        self.assertEqual(rc, 124)
        self.assertTrue(pid_file.exists())
        grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())
        # Give OS a tiny moment to reap if needed, then verify grandchild is dead
        deadline = time.monotonic() + 2.0
        alive = True
        while time.monotonic() < deadline:
            try:
                os.kill(grandchild_pid, 0)
            except ProcessLookupError:
                alive = False
                break
            time.sleep(0.05)
        self.assertFalse(alive, f"Orphaned grandchild PID {grandchild_pid} survived timeout")


class TestGroup2AdaptersTelemetryAndParsers(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="swe_bench_hardening_g2_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_command_template_single_pass_quotes_argv_and_constructor_validation(self) -> None:
        from swe_ai_bench.adapters import CommandTemplateAdapter

        tmpl = CommandTemplateAdapter("codex exec --model {model} {prompt}")
        prompt_tricky = "Fix don't-crash bug\nHandle `backticks` and \"quotes\" safely"
        cmd, _env = tmpl.build_command_and_env(prompt=prompt_tricky, model="gpt-5.2")
        self.assertEqual(cmd, ["codex", "exec", "--model", "gpt-5.2", prompt_tricky])

        # Single-pass substitution: model containing "{prompt}" must NOT double-expand!
        cmd2, _ = tmpl.build_command_and_env(prompt="SECRET_PROMPT", model="{prompt}")
        self.assertEqual(cmd2, ["codex", "exec", "--model", "{prompt}", "SECRET_PROMPT"])

        # Explicit argv without shell tokenization
        argv_adapter = CommandTemplateAdapter(argv=("my-cli", "--model", "{model}", "--msg", "{prompt}"))
        cmd3, _ = argv_adapter.build_command_and_env(prompt=prompt_tricky, model="opus-5.5")
        self.assertEqual(cmd3, ["my-cli", "--model", "opus-5.5", "--msg", prompt_tricky])

        # Validation errors: neither, both, empty executable, invalid shell syntax
        with self.assertRaises(ValueError):
            CommandTemplateAdapter()
        with self.assertRaises(ValueError):
            CommandTemplateAdapter(command_template="echo {prompt}", argv=("echo", "{prompt}"))
        with self.assertRaises(ValueError):
            CommandTemplateAdapter(argv=("   ", "{prompt}"))
        with self.assertRaises(ValueError):
            CommandTemplateAdapter(command_template="unterminated 'quote")

    @unittest.skipUnless(os.name == "posix", "POSIX process group test")
    def test_adapter_execute_pgid_kill_concurrent_print_suppression_and_transcript_ownership(self) -> None:
        import io
        import json
        from unittest.mock import patch
        from swe_ai_bench.adapters import AntigravityAdapter, CommandTemplateAdapter

        # 1. PGID grandchild kill on adapter timeout
        pid_file = self.tmp_dir / "agent_grandchild.pid"
        script = (
            "import subprocess, sys, time; "
            f"child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
            f"open({str(pid_file)!r}, 'w').write(str(child.pid)); "
            "time.sleep(60)"
        )
        adapter = CommandTemplateAdapter(argv=(sys.executable, "-c", script))
        res = adapter.execute(worktree_path=self.tmp_dir, prompt="p", model="m", timeout_seconds=1, stream_progress=False)
        self.assertTrue(res["timed_out"])
        self.assertTrue(pid_file.exists())
        grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())
        deadline = time.monotonic() + 2.0
        alive = True
        while time.monotonic() < deadline:
            try:
                os.kill(grandchild_pid, 0)
            except ProcessLookupError:
                alive = False
                break
            time.sleep(0.05)
        self.assertFalse(alive, "Grandchild survived adapter timeout")

        # 2. Concurrent mode: suppress unlocked stdout print, claim own worktree_path transcript
        #    during live polling AND keep returning it on post-exit scan (no self-exclusion, no sibling theft)
        fake_brain = self.tmp_dir / "shared_brain"
        wt_a = self.tmp_dir / "wt_alpha"
        wt_b = self.tmp_dir / "wt_beta"
        wt_a.mkdir()
        wt_b.mkdir()
        # Sibling worker B already created a newer transcript referencing wt_b
        tr_b = fake_brain / "conv-beta" / ".system_generated" / "logs" / "transcript.jsonl"
        tr_b.parent.mkdir(parents=True)
        tr_b.write_text(
            json.dumps(
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "tool_calls": [{"name": "read_file", "args": {"Path": str(wt_b / "a.py")}}],
                }
            )
            + "\n",
            encoding="utf-8",
        )
        tr_a = fake_brain / "conv-alpha" / ".system_generated" / "logs" / "transcript.jsonl"
        # Worker A writes conv-alpha referencing wt_a, sleeps past live poll, then times out
        script_a = (
            "import json, pathlib, time; "
            f"p = pathlib.Path({str(tr_a)!r}); p.parent.mkdir(parents=True, exist_ok=True); "
            f"p.write_text(json.dumps({{'step_index': 1, 'type': 'PLANNER_RESPONSE', 'status': 'DONE', "
            f"'input_tokens': 1000, 'cache_read_tokens': 9000, 'output_tokens': 200, "
            f"'tool_calls': [{{'name': 'read_file', 'args': {{'Path': {str(wt_a / 'src/x.py')!r}}}}}]}}) + '\\n'); "
            "time.sleep(5)"
        )
        agy = AntigravityAdapter()
        cb_lines: list[str] = []
        captured_stdout = io.StringIO()
        with patch("swe_ai_bench.adapters.resolve_brain_dirs", return_value=[fake_brain]), patch.object(
            AntigravityAdapter,
            "build_command_and_env",
            return_value=([sys.executable, "-c", script_a], os.environ.copy()),
        ), patch("sys.stdout", captured_stdout):
            res_a = agy.execute(
                worktree_path=wt_a,
                prompt="p",
                model="opus-5.5-high",
                timeout_seconds=1,
                stream_progress=True,
                step_callback=lambda ln, _e, _s: cb_lines.append(ln) if ln else None,
                concurrent_mode=True,
            )
        self.assertTrue(res_a["timed_out"])
        # Unlocked stdout prints MUST be suppressed in concurrent_mode
        self.assertEqual(captured_stdout.getvalue(), "")
        # Live poll saw the step via step_callback AND post-exit scan did NOT self-exclude owned_conv_key!
        self.assertTrue(any("conv-alp" in ln for ln in cb_lines))
        self.assertEqual(res_a["transcript_path"], str(tr_a))

        # A second concurrent worker with a different worktree_path MUST NOT steal conv-alpha or conv-beta
        wt_c = self.tmp_dir / "wt_gamma"
        wt_c.mkdir()
        with patch("swe_ai_bench.adapters.resolve_brain_dirs", return_value=[fake_brain]), patch.object(
            AntigravityAdapter,
            "build_command_and_env",
            return_value=([sys.executable, "-c", "import time; time.sleep(0.1)"], os.environ.copy()),
        ):
            res_c = agy.execute(
                worktree_path=wt_c,
                prompt="p",
                model="opus-5.5-high",
                timeout_seconds=3,
                stream_progress=False,
                concurrent_mode=True,
            )
        self.assertIsNone(res_c["transcript_path"])

    def test_prompt_cache_normalization_double_count_guard_and_pricing_precedence(self) -> None:
        import json
        from unittest.mock import patch
        from swe_ai_bench.telemetry import (
            estimate_cost_usd,
            is_telemetry_measured,
            parse_agent_telemetry,
            resolve_model_pricing,
        )

        # is_telemetry_measured
        for src in ("native", "transcript", "regex", "unknown"):
            self.assertTrue(is_telemetry_measured(src))
        for src in ("estimated", "missing"):
            self.assertFalse(is_telemetry_measured(src))

        # 1. Antigravity transcript (disjoint)
        agy_t = self.tmp_dir / "agy_transcript.jsonl"
        agy_t.write_text(
            json.dumps({"type": "PLANNER_RESPONSE", "input_tokens": 10000, "cache_read_tokens": 90000, "output_tokens": 500})
            + "\n",
            encoding="utf-8",
        )
        t_agy = parse_agent_telemetry(
            stdout="", stderr="", edited_files=["a.py"], relevant_files=["a.py"], model="opus-5.5-high", transcript_path=agy_t
        )
        self.assertEqual(t_agy["uncached_input_tokens"], 10000)
        self.assertEqual(t_agy["cache_read_tokens"], 90000)
        self.assertEqual(t_agy["cache_creation_tokens"], 0)
        self.assertEqual(t_agy["prompt_tokens"], 100000)
        self.assertAlmostEqual(t_agy["cache_hit_rate"], 0.9)
        self.assertEqual(t_agy["telemetry_source"], "transcript")
        self.assertEqual(t_agy["cost_source"], "pricing_table")
        # Cost: 10k*4/1M + 90k*0.2/1M + 500*20/1M = 0.04 + 0.018 + 0.01 = 0.068
        self.assertAlmostEqual(t_agy["estimated_cost_usd"], 0.068, places=5)

        # 2. Claude Code JSON (disjoint + cache_creation + provider total_cost_usd)
        claude_stdout = json.dumps(
            {
                "type": "result",
                "num_turns": 4,
                "total_cost_usd": 0.095,
                "usage": {
                    "input_tokens": 5000,
                    "cache_creation_input_tokens": 15000,
                    "cache_read_input_tokens": 80000,
                    "output_tokens": 600,
                },
            }
        )
        t_claude = parse_agent_telemetry(
            stdout=claude_stdout, stderr="", edited_files=["a.py"], relevant_files=["a.py"], model="claude-opus-5-5"
        )
        self.assertEqual(t_claude["uncached_input_tokens"], 5000)
        self.assertEqual(t_claude["cache_creation_tokens"], 15000)
        self.assertEqual(t_claude["cache_read_tokens"], 80000)
        self.assertEqual(t_claude["prompt_tokens"], 100000)
        self.assertAlmostEqual(t_claude["cache_hit_rate"], 0.8)
        self.assertEqual(t_claude["estimated_cost_usd"], 0.095)
        self.assertEqual(t_claude["cost_source"], "provider")
        self.assertEqual(t_claude["telemetry_source"], "native")

        # 2b. Cold-cache Anthropic turn (cache_read == 0, cache_creation > 0)
        cold_stdout = json.dumps(
            {"usage": {"input_tokens": 5000, "cache_creation_input_tokens": 20000, "cache_read_input_tokens": 0, "output_tokens": 100}}
        )
        t_cold = parse_agent_telemetry(
            stdout=cold_stdout, stderr="", edited_files=["a.py"], relevant_files=["a.py"], model="claude-opus-5-5"
        )
        self.assertEqual(t_cold["uncached_input_tokens"], 5000)
        self.assertEqual(t_cold["cache_creation_tokens"], 20000)
        self.assertEqual(t_cold["prompt_tokens"], 25000)

        # 3. Codex JSONL (subset: cached_input_tokens is included in input_tokens)
        codex_stdout = (
            json.dumps({"type": "thread.started"}) + "\n"
            + json.dumps({"type": "turn.completed", "usage": {"input_tokens": 100000, "cached_input_tokens": 85000, "output_tokens": 700}})
            + "\n"
        )
        t_codex = parse_agent_telemetry(
            stdout=codex_stdout,
            stderr="",
            edited_files=["a.py"],
            relevant_files=["a.py"],
            model="gpt-5.2",
            custom_pricing_catalog={"gpt-5": {"input": 1.0, "output": 5.0}, "gpt-5.2": {"input": 2.0, "output": 10.0, "cache_read": 0.2, "cache_write": 2.5}},
        )
        self.assertEqual(t_codex["uncached_input_tokens"], 15000)
        self.assertEqual(t_codex["cache_read_tokens"], 85000)
        self.assertEqual(t_codex["prompt_tokens"], 100000)
        self.assertAlmostEqual(t_codex["cache_hit_rate"], 0.85)
        self.assertEqual(t_codex["telemetry_source"], "native")
        self.assertEqual(t_codex["cost_source"], "custom_pricing")
        # Longest-key match picked gpt-5.2 (not gpt-5): 15k*2/1M + 85k*0.2/1M + 700*10/1M = 0.03 + 0.017 + 0.007 = 0.054
        self.assertAlmostEqual(t_codex["estimated_cost_usd"], 0.054, places=6)

        # 4. Double-count guard + thinking_tokens preservation + empty usage fallback
        brain_root = self.tmp_dir / "dc_brain"
        conv_logs = brain_root / "conv-1" / ".system_generated" / "logs"
        conv_logs.mkdir(parents=True)
        (conv_logs / "transcript.jsonl").write_text(
            json.dumps({"type": "PLANNER_RESPONSE", "input_tokens": 10000, "cache_read_tokens": 40000, "output_tokens": 500})
            + "\n",
            encoding="utf-8",
        )
        agy_stdout = json.dumps(
            {"conversation_id": "conv-1", "usage": {"input_tokens": 10000, "output_tokens": 500, "thinking_tokens": 200}}
        )
        with patch("swe_ai_bench.telemetry.resolve_brain_dirs", return_value=[brain_root]):
            t_dc = parse_agent_telemetry(
                stdout=agy_stdout, stderr="", edited_files=["a.py"], relevant_files=["a.py"], model="opus-5.5-high"
            )
        self.assertEqual(t_dc["prompt_tokens"], 50000)
        self.assertEqual(t_dc["uncached_input_tokens"], 10000)
        self.assertEqual(t_dc["cache_read_tokens"], 40000)
        self.assertEqual(t_dc["completion_tokens"], 700)
        self.assertEqual(t_dc["telemetry_source"], "transcript")

        # Empty "usage": {} must NOT block transcript fallback
        t_empty_u = parse_agent_telemetry(
            stdout=json.dumps({"usage": {}}), stderr="", edited_files=["a.py"], relevant_files=["a.py"], model="opus-5.5-high", transcript_path=agy_t
        )
        self.assertEqual(t_empty_u["telemetry_source"], "transcript")
        self.assertEqual(t_empty_u["prompt_tokens"], 100000)

        # Missing CLI (exit 127) vs heuristic estimated fallback
        t_missing = parse_agent_telemetry(
            stdout="", stderr="not found", edited_files=[], relevant_files=["a.py"], model="opus-5.5-high", tool_exit_code=127
        )
        self.assertEqual(t_missing["prompt_tokens"], 0)
        self.assertEqual(t_missing["estimated_cost_usd"], 0.0)
        self.assertEqual(t_missing["telemetry_source"], "missing")
        self.assertEqual(t_missing["cost_source"], "missing")

        t_est = parse_agent_telemetry(
            stdout="plain text only", stderr="", edited_files=["a.py"], relevant_files=["a.py"], model="opus-5.5-high"
        )
        self.assertEqual(t_est["telemetry_source"], "estimated")
        self.assertEqual(t_est["cost_source"], "estimated")

        # resolve_model_pricing 5-tuple & default multipliers (Anthropic 1.25x, gpt-4.1 0.25x/1.0x, other 0.10x/1.0x)
        r_in, r_out, r_cr, r_cw, r_src = resolve_model_pricing("gpt-4.1")
        self.assertEqual((r_in, r_out, r_cr, r_cw, r_src), (2.0, 8.0, 0.5, 2.0, "pricing_table"))
        _, _, o_cr, o_cw, o_src = resolve_model_pricing("my-other-model", pricing_override={"input": 10.0, "output": 20.0})
        self.assertEqual((o_cr, o_cw, o_src), (1.0, 10.0, "custom_pricing"))
        self.assertAlmostEqual(
            estimate_cost_usd("gpt-5.2", 100_000, 10_000, cache_read_tokens=80_000, pricing_override={"input": 2.0, "output": 10.0, "cache_read": 0.2, "cache_write": 2.5}),
            0.156,
            places=6,
        )

    def test_polyglot_test_runner_details_across_frameworks(self) -> None:
        from swe_ai_bench.telemetry import parse_test_runner_details, parse_test_runner_output

        # 1. Strict JUnit XML (with skipped, failure, error)
        junit = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<testsuites><testsuite name="suite" tests="4">'
            '<testcase classname="pkg.A" name="test_ok"/>'
            '<testcase classname="pkg.A" name="test_skip"><skipped/></testcase>'
            '<testcase classname="pkg.A" name="test_fail"><failure message="boom"/></testcase>'
            '<testcase classname="pkg.B" name="test_err"><error message="err"/></testcase>'
            "</testsuite></testsuites>"
        )
        dj = parse_test_runner_details(junit, exit_code=1)
        self.assertEqual(dj["framework"], "junit_xml")
        self.assertEqual((dj["tests_passed"], dj["tests_failed"]), (1, 2))
        self.assertEqual(dj["passed_tests"], ["pkg.A::test_ok"])
        self.assertEqual(dj["failed_tests"], ["pkg.A::test_fail", "pkg.B::test_err"])

        # Malformed XML falls back cleanly; pytest trace containing "<testsuite" is NOT JUnit XML
        bad_xml = parse_test_runner_details("<testsuite><broken", exit_code=1)
        self.assertEqual(bad_xml["framework"], "generic")
        self.assertEqual((bad_xml["tests_passed"], bad_xml["tests_failed"]), (0, 1))
        py_with_xml = (
            "\x1b[32mtests/test_xml.py::test_a PASSED [ 50%]\x1b[0m\n"
            "tests/test_xml.py::test_b FAILED [100%]\n"
            "E       AssertionError: expected '<testsuite>' in output\n"
            "=== 5 passed, 2 failed, 1 error in 0.42s ===\n"
        )
        dp = parse_test_runner_details(py_with_xml, exit_code=1)
        self.assertEqual(dp["framework"], "pytest")
        self.assertEqual((dp["tests_passed"], dp["tests_failed"]), (5, 3))
        self.assertIn("tests/test_xml.py::test_a", dp["passed_tests"])
        self.assertIn("tests/test_xml.py::test_b", dp["failed_tests"])
        self.assertEqual(parse_test_runner_output(py_with_xml, exit_code=1), (5, 3))

        # 2. go test -json & go test -v
        go_json = "\n".join(
            [
                '{"Action":"pass","Package":"example/pkg","Test":"TestAdd"}',
                '{"Action":"fail","Package":"example/pkg","Test":"TestSub"}',
                '{"Action":"fail","Package":"example/pkg"}',
            ]
        )
        dgj = parse_test_runner_details(go_json, exit_code=1)
        self.assertEqual(dgj["framework"], "go_test")
        self.assertEqual((dgj["tests_passed"], dgj["tests_failed"]), (1, 1))
        self.assertEqual(dgj["passed_tests"], ["example/pkg::TestAdd"])
        self.assertEqual(dgj["failed_tests"], ["example/pkg::TestSub"])

        go_v = "=== RUN   TestOne\n--- PASS: TestOne (0.01s)\n=== RUN   TestTwo\n--- FAIL: TestTwo (0.04s)\nFAIL\n"
        dgv = parse_test_runner_details(go_v, exit_code=1)
        self.assertEqual(dgv["framework"], "go_test")
        self.assertEqual(dgv["passed_tests"], ["TestOne"])
        self.assertEqual(dgv["failed_tests"], ["TestTwo"])

        # 3. cargo test (multi-binary summing)
        cargo_out = (
            "running 2 tests\n"
            "test math::add_ok ... ok\n"
            "test math::div_zero ... FAILED\n"
            "test result: FAILED. 1 passed; 1 failed; 0 ignored; 0 measured\n"
            "running 1 test\n"
            "test cli::help_ok ... ok\n"
            "test result: ok. 1 passed; 0 failed; 0 ignored; 0 measured\n"
        )
        dc = parse_test_runner_details(cargo_out, exit_code=1)
        self.assertEqual(dc["framework"], "cargo_test")
        self.assertEqual((dc["tests_passed"], dc["tests_failed"]), (2, 1))
        self.assertEqual(dc["passed_tests"], ["cli::help_ok", "math::add_ok"])
        self.assertEqual(dc["failed_tests"], ["math::div_zero"])

        # 4. vitest / jest (strip duration & distinguish Tests from Test Files/Suites)
        vitest_out = (
            " ✓ src/calc.test.ts > adds numbers (4 ms)\n"
            " × src/calc.test.ts > handles overflow (12 ms)\n"
            " Test Files  1 failed (1)\n"
            "      Tests  1 failed | 5 passed (6)\n"
        )
        dv = parse_test_runner_details(vitest_out, exit_code=1)
        self.assertEqual(dv["framework"], "vitest")
        self.assertEqual((dv["tests_passed"], dv["tests_failed"]), (5, 1))
        self.assertEqual(dv["passed_tests"], ["src/calc.test.ts > adds numbers"])
        self.assertEqual(dv["failed_tests"], ["src/calc.test.ts > handles overflow"])

        jest_out = (
            "  √ parses date (3 ms)\n"
            "  ✕ rejects invalid date (9 ms)\n"
            "Test Suites: 1 failed, 1 total\n"
            "Tests:       1 failed, 2 passed, 3 total\n"
        )
        dje = parse_test_runner_details(jest_out, exit_code=1)
        self.assertEqual(dje["framework"], "jest")
        self.assertEqual((dje["tests_passed"], dje["tests_failed"]), (2, 1))
        self.assertEqual(dje["passed_tests"], ["parses date"])
        self.assertEqual(dje["failed_tests"], ["rejects invalid date"])

        # 5. unittest -v + non-zero exit floor
        u_out = (
            "test_zero (tests.test_pricing.TestPricing.test_zero) ... ok\n"
            "test_twenty (tests.test_pricing.TestPricing.test_twenty) ... FAIL\n"
            "Ran 2 tests in 0.002s\n\nFAILED (failures=1)\n"
        )
        du = parse_test_runner_details(u_out, exit_code=1)
        self.assertEqual(du["framework"], "unittest")
        self.assertEqual((du["tests_passed"], du["tests_failed"]), (1, 1))
        self.assertEqual(du["passed_tests"], ["tests.test_pricing.TestPricing.test_zero"])
        self.assertEqual(du["failed_tests"], ["tests.test_pricing.TestPricing.test_twenty"])

        # 5b. Parametrized pytest -v + short test summary info must preserve trailing ']' without duplicating node IDs
        pytest_param_out = (
            "tests/test_rag.py::TestGate::test_scale[cosine] PASSED [ 33%]\n"
            "tests/test_rag.py::TestGate::test_scale[unknown] FAILED [ 66%]\n"
            "tests/test_rag.py::TestGate::test_scale[a b] FAILED [100%]\n"
            "=========================== short test summary info ============================\n"
            "FAILED tests/test_rag.py::TestGate::test_scale[unknown]\n"
            "FAILED tests/test_rag.py::TestGate::test_scale[a b] - AssertionError: boom\n"
            "=================== 2 failed, 1 passed in 0.42s ====================\n"
        )
        dp_param = parse_test_runner_details(pytest_param_out, exit_code=1)
        self.assertEqual(dp_param["framework"], "pytest")
        self.assertEqual((dp_param["tests_passed"], dp_param["tests_failed"]), (1, 2))
        self.assertEqual(dp_param["passed_tests"], ["tests/test_rag.py::TestGate::test_scale[cosine]"])
        self.assertEqual(
            dp_param["failed_tests"],
            [
                "tests/test_rag.py::TestGate::test_scale[a b]",
                "tests/test_rag.py::TestGate::test_scale[unknown]",
            ],
        )

        # 5c. unittest output containing 'errors' prose must NOT be hijacked by pytest, and generic compiler errors must stay generic
        unittest_with_errors_prose = (
            "Found 2 errors in log buffer\n"
            "test_zero (tests.test_pricing.TestPricing.test_zero) ... ok\n"
            "test_twenty (tests.test_pricing.TestPricing.test_twenty) ... ok\n"
            "Ran 2 tests in 0.002s\n\nOK\n"
        )
        du_prose = parse_test_runner_details(unittest_with_errors_prose, exit_code=0)
        self.assertEqual(du_prose["framework"], "unittest")
        self.assertEqual((du_prose["tests_passed"], du_prose["tests_failed"]), (2, 0))
        self.assertEqual(len(du_prose["passed_tests"]), 2)

        generic_compiler_err = "Found 2 errors in 1 file (checked 10 source files)\n"
        dg = parse_test_runner_details(generic_compiler_err, exit_code=1)
        self.assertEqual(dg["framework"], "generic")
        self.assertEqual((dg["tests_passed"], dg["tests_failed"]), (0, 1))

        # Non-zero exit code floor when 0 failures parsed
        floor = parse_test_runner_details("1 passed in 0.10s", exit_code=1)
        self.assertEqual(floor["tests_failed"], 1)


class TestGroup3FairScoringAndParetoReports(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="swe_bench_hardening_g3_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def _rec(
        self,
        *,
        task: str = "TASK-1",
        tool: str = "antigravity",
        model: str = "opus-5.5-high",
        config_id: str = "",
        label: str = "",
        canonical_model: str = "",
        trial_index: int = 1,
        passed: bool = True,
        failure_reason: str | None = None,
        latency: float = 10.0,
        prompt_tokens: int = 50000,
        cache_read_tokens: int = 40000,
        completion_tokens: int = 1000,
        cost: float = 0.10,
        telemetry_source: str = "native",
        churn: float = 1.0,
        precision: float = 0.8,
        regressions: int = 0,
        timed_out: bool = False,
    ) -> BenchmarkRunRecord:
        fr = failure_reason if failure_reason is not None else ("passed" if passed else "test_failed")
        cid = config_id or f"{tool}:{model}"
        hit = round(cache_read_tokens / float(prompt_tokens), 4) if prompt_tokens > 0 else 0.0
        return BenchmarkRunRecord(
            benchmark_run_id=f"{cid}-{task}-t{trial_index}",
            timestamp="2026-12-10T00:00:00Z",
            meta=RunMeta(
                repo_path="/tmp/repo",
                base_commit="abc123",
                task=task,
                tool=tool,
                model=model,
                config_id=cid,
                label=label,
                canonical_model=canonical_model,
                trial_index=trial_index,
            ),
            correctness=CorrectnessMetrics(
                pass_at_1=passed,
                tests_passed=2 if passed else 0,
                tests_failed=0 if passed else 1,
                regression_delta=regressions,
                verification_exit_code=0 if passed else 1,
                failure_reason=fr,
            ),
            efficiency=EfficiencyMetrics(
                total_turns=3,
                patch_application_failures=0,
                files_inspected=2,
                files_edited=1 if passed else 0,
                file_relevance_precision=precision,
                error_self_correction_ratio=1.0,
            ),
            economics=EconomicsMetrics(
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                token_in_out_ratio=round(prompt_tokens / float(max(1, completion_tokens)), 2),
                wall_clock_seconds=latency,
                timed_out=timed_out,
                estimated_cost_usd=cost,
                uncached_input_tokens=max(0, prompt_tokens - cache_read_tokens),
                cache_read_tokens=cache_read_tokens,
                cache_creation_tokens=0,
                cache_hit_rate=hit,
                telemetry_source=telemetry_source,
                cost_source="pricing_table" if telemetry_source != "estimated" else "estimated",
            ),
            hygiene=HygieneMetrics(
                lines_added=10,
                lines_deleted=0,
                ground_truth_lines_changed=10,
                diff_churn_score=churn,
                dependency_hallucination_count=0,
                new_linter_warnings=0,
            ),
        )

    def test_resolved_only_scoring_symmetric_churn_split_eligibility_and_axis2_canonical(self) -> None:
        from swe_ai_bench.report import _aggregate_groups, compute_pareto_frontier, generate_reports

        records = [
            # Broken fast 0%-pass config with tiny churn 0.05x -> MUST NOT poison passing cohort!
            self._rec(
                task="T1",
                tool="custom",
                model="broken-fast",
                config_id="broken-0",
                passed=False,
                failure_reason="tool_error",
                latency=0.5,
                prompt_tokens=100,
                cache_read_tokens=0,
                completion_tokens=10,
                cost=0.001,
                churn=0.05,
            ),
            # Passing 1.0x surgical config (antigravity / opus-5.5-high)
            self._rec(
                task="T1",
                tool="antigravity",
                model="opus-5.5-high",
                config_id="agy-opus-a",
                label="AGY Opus A",
                passed=True,
                latency=20.0,
                prompt_tokens=50000,
                cache_read_tokens=40000,
                completion_tokens=1000,
                cost=0.12,
                churn=1.0,
            ),
            # Second A/B config with same (tool, model) + 0.3x under-edit churn (must score LOWER churn than 1.0x!)
            self._rec(
                task="T1",
                tool="antigravity",
                model="opus-5.5-high",
                config_id="agy-opus-b",
                label="AGY Opus B",
                passed=True,
                latency=20.0,
                prompt_tokens=60000,
                cache_read_tokens=30000,
                completion_tokens=1000,
                cost=0.20,
                churn=0.3,
            ),
            # Claude Code equivalent model with estimated telemetry -> excluded from min_tok, Lowest CPRT, Pareto!
            self._rec(
                task="T1",
                tool="claude-code",
                model="claude-opus-5-5",
                config_id="claude-est",
                passed=True,
                latency=15.0,
                prompt_tokens=250,
                cache_read_tokens=0,
                completion_tokens=80,
                cost=0.0014,
                telemetry_source="estimated",
                churn=2.0,
            ),
            # Partial estimated: 1 native resolved + 1 estimated fail -> tok_eligible=True, cprt_eligible=False
            self._rec(
                task="T1",
                tool="codex",
                model="gpt-5.2",
                config_id="codex-partial",
                passed=True,
                latency=25.0,
                prompt_tokens=50000,
                cache_read_tokens=45000,
                completion_tokens=1000,
                cost=0.08,
                telemetry_source="native",
                churn=0.5,
            ),
            self._rec(
                task="T2",
                tool="codex",
                model="gpt-5.2",
                config_id="codex-partial",
                passed=False,
                failure_reason="timeout",
                timed_out=True,
                latency=600.0,
                prompt_tokens=250,
                cache_read_tokens=0,
                completion_tokens=80,
                cost=0.001,
                telemetry_source="estimated",
                churn=0.0,
            ),
        ]

        summaries = {s["config_id"]: s for s in _aggregate_groups(records)}
        self.assertEqual(len(summaries), 5)

        # Broken config gets 0.0 & has_resolved_scores=False
        self.assertFalse(summaries["broken-0"]["has_resolved_scores"])
        self.assertEqual(summaries["broken-0"]["composite_score"], 0.0)
        self.assertEqual(summaries["broken-0"]["quality_score"], 0.0)

        # Symmetric 1.0x churn: 1.0x -> 100.0; 0.3x -> 45.4; 0.5x == 2.0x == 59.1
        self.assertAlmostEqual(summaries["agy-opus-a"]["churn_score"], 100.0, places=1)
        self.assertAlmostEqual(summaries["agy-opus-b"]["churn_score"], 45.4, places=1)
        self.assertAlmostEqual(summaries["claude-est"]["churn_score"], 59.1, places=1)
        self.assertAlmostEqual(summaries["codex-partial"]["churn_score"], 59.1, places=1)

        # Broken config's 0.5s latency did NOT poison cohort min_lat (min_lat is 15.0s from claude-est)
        self.assertAlmostEqual(summaries["agy-opus-a"]["speed_score"], 75.0, places=1)

        # Estimated telemetry excluded from min_tok, Lowest CPRT, and Pareto
        self.assertFalse(summaries["claude-est"]["tok_eligible"])
        self.assertFalse(summaries["claude-est"]["cprt_eligible"])
        self.assertEqual(summaries["claude-est"]["tok_score"], 0.0)
        # Split eligibility on codex-partial: resolved run was native -> tok_eligible=True; failed run estimated -> cprt_eligible=False
        self.assertTrue(summaries["codex-partial"]["tok_eligible"])
        self.assertFalse(summaries["codex-partial"]["cprt_eligible"])
        self.assertGreater(summaries["codex-partial"]["tok_score"], 0.0)

        # Pareto frontier returns config_id set containing agy-opus-a (dominates agy-opus-b; excludes claude-est & codex-partial)
        pareto = compute_pareto_frontier(list(summaries.values()))
        self.assertEqual(pareto, {"agy-opus-a"})

        out_dir = self.tmp_dir / "rep_fair"
        paths = generate_reports(records, out_dir)
        md_text = paths["markdown"].read_text(encoding="utf-8")
        html_text = paths["html"].read_text(encoding="utf-8")

        # Axis 2 pairs opus-5.5-high & claude-opus-5-5 under canonical claude-opus-5-5
        self.assertIn("Foundation Model: `claude-opus-5-5`", md_text)
        self.assertIn("N/A (est.)", md_text)
        self.assertIn("Cache Hit", md_text)
        self.assertIn("Failure Reason", md_text)
        self.assertIn("⭐ Pareto", md_text)
        self.assertIn("<svg", html_text)
        self.assertIn("Pareto", html_text)
        # Only 1 Speed & Eng winner pill (distinct A/B configs don't share winner badge)
        self.assertEqual(html_text.count("🏆 #1 Speed &amp; Eng"), 1)
        # Atomic writes leave no .tmp files behind
        self.assertEqual(list(out_dir.glob("*.tmp")), [])

    def test_multi_trial_ci_stratified_catalog_degenerate_pareto_zero_resolved_and_xss_escaping(self) -> None:
        import json
        from swe_ai_bench.report import _aggregate_groups, generate_reports, load_task_catalog

        tasks_dir = self.tmp_dir / "strat_tasks"
        for tid, meta in (
            ("T-PY", {"title": "Py Fix", "difficulty": "Easy", "category": "bugfix", "files": "src/a.py, src/b.py (+more)", "ignored_extra": "drop"}),
            ("T-GO", {"title": "Go Feat", "difficulty": "Hard", "category": "feature", "files": "pkg/a.go | pkg/b.go"}),
            ("T-EXPLICIT", {"title": "Explicit Lang", "difficulty": "Medium", "category": "refactor", "language": "rust", "files": "README.md"}),
        ):
            (tasks_dir / tid).mkdir(parents=True)
            (tasks_dir / tid / "meta.json").write_text(json.dumps(meta), encoding="utf-8")

        catalog = load_task_catalog(tasks_dir)
        self.assertEqual(catalog["T-PY"]["category"], "bugfix")
        self.assertEqual(catalog["T-PY"]["language"], "python")
        self.assertNotIn("ignored_extra", catalog["T-PY"])
        self.assertEqual(catalog["T-GO"]["language"], "go")
        self.assertEqual(catalog["T-EXPLICIT"]["language"], "rust")

        # Multi-trial records with XSS payloads in label & task ID, plus single eligible CPRT (degenerate SVG X range)
        xss_label = '<script>alert("xss")</script> | line1\nline2'
        records = [
            self._rec(task="T-PY", config_id="cfg-1", label=xss_label, trial_index=1, passed=True, cost=0.10, regressions=1),
            self._rec(task="T-PY", config_id="cfg-1", label=xss_label, trial_index=2, passed=False, cost=0.10, regressions=1),
            self._rec(task="T-GO", config_id="cfg-1", label=xss_label, trial_index=1, passed=True, cost=0.10, regressions=0),
            self._rec(task="T-GO", config_id="cfg-1", label=xss_label, trial_index=2, passed=True, cost=0.10, regressions=0),
        ]
        summaries = _aggregate_groups(records)
        s = summaries[0]
        self.assertEqual(s["repeats_observed"], 2)
        self.assertAlmostEqual(s["pass_rate_pct"], 75.0)
        # T-PY: 1/2 pass (pass@k=True, pass^k=False); T-GO: 2/2 pass (pass@k=True, pass^k=True)
        self.assertAlmostEqual(s["pass_at_k_pct"], 100.0)
        self.assertAlmostEqual(s["pass_pow_k_pct"], 50.0)
        self.assertGreater(s["pass_ci95_low_pct"], 0.0)
        self.assertLess(s["pass_ci95_high_pct"], 100.0)
        # Per-repeat hygiene: total_regressions=2 / repeats_observed=2 = 1.0 -> 100 - 15 = 85.0
        self.assertAlmostEqual(s["hygiene_clean_score"], 85.0)

        out_dir = self.tmp_dir / "rep_strat"
        paths = generate_reports(records, out_dir, task_catalog=catalog)
        md_text = paths["markdown"].read_text(encoding="utf-8")
        html_text = paths["html"].read_text(encoding="utf-8")
        self.assertIn("pass@k", md_text)
        self.assertIn("pass^k", md_text)
        self.assertIn("Stratified Breakdown", md_text)
        self.assertIn("bugfix", md_text)
        self.assertIn("python", md_text)
        self.assertIn("<svg", html_text)
        self.assertNotIn('<script>alert("xss")</script>', html_text)
        self.assertIn("&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;", html_text)

        # Zero-resolved cohort: neutral banner, Contender scorecards, 0 winner pills, empty-state Pareto
        zero_recs = [
            self._rec(task="T-PY", config_id="z1", passed=False, failure_reason="timeout", timed_out=True),
            self._rec(task="T-PY", config_id="z2", passed=False, failure_reason="no_edits"),
        ]
        out_zero = self.tmp_dir / "rep_zero"
        z_paths = generate_reports(zero_recs, out_zero, task_catalog=catalog)
        z_html = z_paths["html"].read_text(encoding="utf-8")
        z_md = z_paths["markdown"].read_text(encoding="utf-8")
        self.assertIn("No configuration resolved any task", z_html)
        self.assertIn("⚖️ Contender", z_html)
        self.assertNotIn("🏆 #1 Speed &amp; Eng", z_html)
        self.assertNotIn("💎 #1 Pure Accuracy &amp; Quality", z_html)
        self.assertIn("N/A", z_md)
        # Single-repeat reports also surface Wilson 95% CI, and pipes/newlines in task/meta never break Section 6 table rows
        self.assertIn("95% CI", z_md)
        self.assertIn("[0.0–", z_html)
        tricky_cat = {
            "T|PIPE\nNL": {
                "title": "Line1\nLine2 | Pipe",
                "summary": "Sum\nRow | Bad",
                "criteria": "Crit | One\nTwo",
                "difficulty": "Medium",
                "category": "bugfix",
                "language": "python",
                "files": "a.py",
            }
        }
        tricky_rec = self._rec(task="T|PIPE\nNL", config_id="t1", passed=True)
        out_tricky = self.tmp_dir / "rep_tricky"
        t_paths = generate_reports([tricky_rec], out_tricky, task_catalog=tricky_cat)
        t_md = t_paths["markdown"].read_text(encoding="utf-8")
        sec41 = t_md.split("### 4.1 Per-Task Run Matrix")[1].split("### 4.2")[0]
        sec6_lines = [ln for ln in sec41.splitlines() if ln.startswith("| `")]
        self.assertEqual(len(sec6_lines), 1)
        self.assertIn("T&#124;PIPE NL", sec6_lines[0])


class TestGroup4HardenedOrchestratorAndConcurrency(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="swe_bench_hardening_g4_"))
        self.repo_dir = self.tmp_dir / "repo"
        self.repo_dir.mkdir()
        self.c1_sha, self.c2_sha = _init_demo_git_repo(self.repo_dir)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_orchestrator_defaults_validation_baseline_f2p_p2p_and_strict_timeout(self) -> None:
        from unittest.mock import patch
        from swe_ai_bench.miner import GitTaskMiner, MineConfig
        from swe_ai_bench.models import TaskSpec
        from swe_ai_bench.runner import BenchmarkOrchestrator

        tasks_dir = self.tmp_dir / "tasks"
        tasks = GitTaskMiner(self.repo_dir).mine_tasks(
            output_dir=tasks_dir, config=MineConfig(max_tasks=1, min_src_lines=1)
        )
        task = tasks[0]

        # Default timeout_seconds is 600; matrix=[] allowed; invalid bounds / duplicate config_id rejected
        orch_def = BenchmarkOrchestrator(repo_path=self.repo_dir, tasks=[], matrix=[], output_dir=self.tmp_dir / "o0")
        self.assertEqual(orch_def.timeout_seconds, 600)
        with self.assertRaises(ValueError):
            BenchmarkOrchestrator(repo_path=self.repo_dir, tasks=[], matrix=[], output_dir=self.tmp_dir / "o1", repeats=0)
        with self.assertRaises(ValueError):
            BenchmarkOrchestrator(repo_path=self.repo_dir, tasks=[], matrix=[], output_dir=self.tmp_dir / "o2", concurrency=0)
        with self.assertRaises(ValueError):
            BenchmarkOrchestrator(
                repo_path=self.repo_dir,
                tasks=[],
                matrix=[
                    MatrixEntry(tool="antigravity", model="opus-5.5-high"),
                    MatrixEntry(tool="antigravity", model="opus-5.5-high"),
                ],
                output_dir=self.tmp_dir / "o3",
            )

        # 1. Exact baseline F2P/P2P + strict timeout-as-fail with post-kill diagnostics + failure reasons
        pass_script = (
            "from pathlib import Path; "
            "Path('src/pricing.py').write_text('def apply_discount(price: float, pct: float) -> float:\\n    return round(price * (1.0 - pct / 100.0), 2)\\n'); "
            "print('{\"usage\": {\"input_tokens\": 1000, \"cache_read_tokens\": 9000, \"output_tokens\": 100}}')"
        )
        # Timed-out agent that ALREADY wrote a valid fix before hanging -> strict FAIL ("timeout") + diagnostic tests_passed=2!
        timeout_passing_script = pass_script + "; import time; time.sleep(10)"
        # Regression agent: passes 20% discount, breaks 0% discount -> regression_delta=1!
        regress_script = (
            "from pathlib import Path; "
            "Path('src/pricing.py').write_text('def apply_discount(price: float, pct: float) -> float:\\n    return 160.0 if pct == 20.0 else 999.0\\n'); "
            "print('{\"usage\": {\"input_tokens\": 1000, \"output_tokens\": 100}}')"
        )
        # Loophole agent: deletes existing test_zero_discount? (test_patch resets tests/test_pricing.py, so test via custom task)
        no_edit_script = "print('{\"usage\": {\"input_tokens\": 500, \"output_tokens\": 50}}')"
        tool_err_script = "import sys; sys.stderr.write('crash'); sys.exit(3)"

        entries = [
            MatrixEntry(
                id="cfg-pass",
                tool="custom",
                model="gpt-5.2",
                argv=(sys.executable, "-c", pass_script),
                pricing={"input": 2.0, "output": 10.0, "cache_read": 0.2, "cache_write": 2.5},
            ),
            MatrixEntry(
                id="cfg-timeout-diag",
                tool="custom",
                model="gpt-5.2",
                argv=(sys.executable, "-c", timeout_passing_script),
                timeout_seconds=1,
            ),
            MatrixEntry(
                id="cfg-regress",
                tool="custom",
                model="gpt-5.2",
                argv=(sys.executable, "-c", regress_script),
            ),
            MatrixEntry(
                id="cfg-no-edits",
                tool="custom",
                model="gpt-5.2",
                argv=(sys.executable, "-c", no_edit_script),
            ),
            MatrixEntry(
                id="cfg-tool-err",
                tool="custom",
                model="gpt-5.2",
                argv=(sys.executable, "-c", tool_err_script),
            ),
            MatrixEntry(
                id="cfg-missing",
                tool="custom",
                model="gpt-5.2",
                argv=("nonexistent-binary-hardening-xyz",),
            ),
        ]

        out_dir = self.tmp_dir / "out_reasons"
        orch = BenchmarkOrchestrator(
            repo_path=self.repo_dir,
            tasks=[task],
            matrix=entries,
            output_dir=out_dir,
            test_cmd=[sys.executable, "-m", "unittest", "discover", "tests", "-v"],
            timeout_seconds=30,
            tasks_dir=tasks_dir,
        )

        # Count how many times baseline actually runs (must be EXACTLY 1 across all 6 configs!)
        baseline_calls = 0
        orig_compute = orch._compute_baseline_for_task

        def _counting_compute(t: TaskSpec):
            nonlocal baseline_calls
            baseline_calls += 1
            return orig_compute(t)

        with patch.object(orch, "_compute_baseline_for_task", side_effect=_counting_compute):
            records = orch.run_all()

        self.assertEqual(baseline_calls, 1)
        by_cid = {r.meta.config_id: r for r in records}

        # cfg-pass: passed with cache tokens + custom pricing + forensic artifacts + benchmark_run_id (repeats==1 -> no -t1)
        r_pass = by_cid["cfg-pass"]
        self.assertEqual(r_pass.benchmark_run_id, f"cfg-pass-{task.task_id}")
        self.assertTrue(r_pass.correctness.pass_at_1)
        self.assertEqual(r_pass.correctness.failure_reason, "passed")
        self.assertEqual(r_pass.correctness.regression_delta, 0)
        self.assertEqual(r_pass.correctness.fail_to_pass_total, 1)
        self.assertEqual(r_pass.correctness.fail_to_pass_passed, 1)
        self.assertEqual(r_pass.correctness.pass_to_pass_total, 1)
        self.assertEqual(r_pass.correctness.pass_to_pass_passed, 1)
        self.assertEqual(r_pass.economics.cache_read_tokens, 9000)
        self.assertEqual(r_pass.economics.cost_source, "custom_pricing")
        self.assertTrue(r_pass.meta.artifact_dir.startswith("runs/"))
        art_dir = out_dir / r_pass.meta.artifact_dir
        for fname in ("agent.patch", "verify.log", "stdout.log", "stderr.log"):
            self.assertTrue((art_dir / fname).is_file(), f"Missing artifact {fname}")
        self.assertIn("apply_discount", (art_dir / "agent.patch").read_text(encoding="utf-8"))

        # cfg-timeout-diag: strict FAIL ("timeout") even though partial patch passed 2/2 diagnostic tests!
        r_to = by_cid["cfg-timeout-diag"]
        self.assertFalse(r_to.correctness.pass_at_1)
        self.assertTrue(r_to.economics.timed_out)
        self.assertEqual(r_to.correctness.failure_reason, "timeout")
        self.assertEqual(r_to.correctness.tests_passed, 2)
        self.assertEqual(r_to.correctness.tests_failed, 0)

        # cfg-regress: P2P test_zero_discount broke -> regression_delta == 1!
        r_reg = by_cid["cfg-regress"]
        self.assertFalse(r_reg.correctness.pass_at_1)
        self.assertEqual(r_reg.correctness.failure_reason, "test_failed")
        self.assertEqual(r_reg.correctness.regression_delta, 1)

        # cfg-no-edits: no_edits + 0 regressions (F2P test still fails, P2P still passes!)
        r_ne = by_cid["cfg-no-edits"]
        self.assertEqual(r_ne.correctness.failure_reason, "no_edits")
        self.assertEqual(r_ne.correctness.regression_delta, 0)

        # cfg-tool-err & cfg-missing
        self.assertEqual(by_cid["cfg-tool-err"].correctness.failure_reason, "tool_error")
        r_miss = by_cid["cfg-missing"]
        self.assertEqual(r_miss.correctness.failure_reason, "cli_missing")
        self.assertEqual(r_miss.correctness.verification_exit_code, 127)
        self.assertEqual(r_miss.economics.telemetry_source, "missing")
        self.assertEqual(r_miss.economics.cost_source, "missing")

        # 2. Resume cache: cached configs skip, cli_missing auto-retries & supersedes without duplicating rows!
        fixed_entries = list(entries[:-1]) + [
            MatrixEntry(id="cfg-missing", tool="custom", model="gpt-5.2", argv=(sys.executable, "-c", pass_script))
        ]
        orch2 = BenchmarkOrchestrator(
            repo_path=self.repo_dir,
            tasks=[task],
            matrix=fixed_entries,
            output_dir=out_dir,
            test_cmd=[sys.executable, "-m", "unittest", "discover", "tests", "-v"],
            timeout_seconds=30,
            tasks_dir=tasks_dir,
        )
        run_cids: list[str] = []
        orig_eval = orch2.evaluate_single_run

        def _spy_eval(*args, **kwargs):
            entry_arg = kwargs.get("entry") or args[1]
            run_cids.append(entry_arg.config_id)
            return orig_eval(*args, **kwargs)

        with patch.object(orch2, "evaluate_single_run", side_effect=_spy_eval):
            records2 = orch2.run_all()
        self.assertEqual(run_cids, ["cfg-missing"])
        self.assertEqual(len(records2), 6)
        self.assertTrue({r.meta.config_id: r for r in records2}["cfg-missing"].correctness.pass_at_1)

        # 3. Changing timeout, prompt, test_patch.diff, or test_cmd invalidates content_hash, actually re-executes, and supersedes slot cleanly
        old_hash = {r.meta.config_id: r for r in records2}["cfg-pass"].meta.content_hash
        self.assertTrue(bool(old_hash))

        orch3 = BenchmarkOrchestrator(
            repo_path=self.repo_dir,
            tasks=[task],
            matrix=[fixed_entries[0]],
            output_dir=out_dir,
            test_cmd=[sys.executable, "-m", "unittest", "discover", "tests", "-v"],
            timeout_seconds=45,
            tasks_dir=tasks_dir,
        )
        rerun_timeout_cids: list[str] = []
        orig_eval3 = orch3.evaluate_single_run

        def _spy_eval3(*args, **kwargs):
            entry_arg = kwargs.get("entry") or args[1]
            rerun_timeout_cids.append(entry_arg.config_id)
            return orig_eval3(*args, **kwargs)

        with patch.object(orch3, "evaluate_single_run", side_effect=_spy_eval3):
            records3 = orch3.run_all()
        self.assertEqual(rerun_timeout_cids, ["cfg-pass"])
        # 1 current-matrix record + 5 preserved unrelated pre-existing records = 6 total (no duplicates!)
        self.assertEqual(len(records3), 6)
        new_hash_timeout = {r.meta.config_id: r for r in records3}["cfg-pass"].meta.content_hash
        self.assertNotEqual(new_hash_timeout, old_hash)

        # Verify prompt, test_patch.diff, and test_cmd each alter content_hash
        h_base = orch3._compute_run_content_hash(task, fixed_entries[0])
        from dataclasses import replace as _dc_replace

        h_prompt = orch3._compute_run_content_hash(_dc_replace(task, prompt=task.prompt + "\nExtra note"), fixed_entries[0])
        self.assertNotEqual(h_base, h_prompt)
        alt_patch = self.tmp_dir / "alt_test.diff"
        alt_patch.write_text("# different patch content\n", encoding="utf-8")
        h_patch = orch3._compute_run_content_hash(_dc_replace(task, test_patch_path=alt_patch), fixed_entries[0])
        self.assertNotEqual(h_base, h_patch)
        h_cmd = orch3._compute_run_content_hash(_dc_replace(task, test_cmd=["pytest", "-v"]), fixed_entries[0])
        self.assertNotEqual(h_base, h_cmd)

        # 4. Explicit patch_apply_failed skips baseline & test execution and persists last_patch_error in verify.log
        bad_patch = self.tmp_dir / "broken_eval.diff"
        bad_patch.write_text(
            "diff --git a/tests/test_pricing.py b/tests/test_pricing.py\n"
            "--- a/tests/test_pricing.py\n"
            "+++ b/tests/test_pricing.py\n"
            "@@ -99,1 +99,1 @@\n"
            "-nope\n"
            "+bad\n",
            encoding="utf-8",
        )
        bad_task = _dc_replace(task, task_id="TASK-PATCH-FAIL", test_patch_path=bad_patch)
        out_bad = self.tmp_dir / "out_patch_fail"
        orch_bad = BenchmarkOrchestrator(
            repo_path=self.repo_dir,
            tasks=[bad_task],
            matrix=[fixed_entries[0]],
            output_dir=out_bad,
            test_cmd=[sys.executable, "-m", "unittest", "discover", "tests", "-v"],
            timeout_seconds=30,
        )
        with (
            patch.object(orch_bad, "_get_or_compute_baseline") as mock_bl,
            patch.object(orch_bad, "_run_command_with_timeout") as mock_run_to,
        ):
            r_bad = orch_bad.evaluate_single_run(task=bad_task, entry=fixed_entries[0])
        mock_bl.assert_not_called()
        mock_run_to.assert_not_called()
        self.assertFalse(r_bad.correctness.pass_at_1)
        self.assertEqual(r_bad.correctness.failure_reason, "patch_apply_failed")
        bad_verify_log = (out_bad / r_bad.meta.artifact_dir / "verify.log").read_text(encoding="utf-8")
        self.assertTrue(bool(bad_verify_log.strip()))

    def test_parallel_concurrency_repeats_aggregate_pytest_q_fallback_and_v_timed_out(self) -> None:
        from swe_ai_bench.miner import GitTaskMiner, MineConfig
        from swe_ai_bench.report import load_records_from_jsonl
        from swe_ai_bench.runner import BenchmarkOrchestrator

        tasks_dir = self.tmp_dir / "par_tasks"
        tasks = GitTaskMiner(self.repo_dir).mine_tasks(
            output_dir=tasks_dir, config=MineConfig(max_tasks=1, min_src_lines=1)
        )
        task1 = tasks[0]
        # Duplicate task with second ID to test 2 tasks x 2 configs x 2 repeats = 8 concurrent runs
        from dataclasses import replace

        task2 = replace(task1, task_id="TASK-002-clone")

        pass_script = (
            "import time; from pathlib import Path; time.sleep(0.05); "
            "Path('src/pricing.py').write_text('def apply_discount(price: float, pct: float) -> float:\\n    return round(price * (1.0 - pct / 100.0), 2)\\n'); "
            "print('{\"usage\": {\"input_tokens\": 2000, \"cache_read_tokens\": 8000, \"output_tokens\": 200}}')"
        )
        matrix = [
            MatrixEntry(id="ab-1", label="AB One", tool="antigravity", model="opus-5.5-high", argv=(sys.executable, "-c", pass_script)),
            MatrixEntry(id="ab-2", label="AB Two", tool="antigravity", model="opus-5.5-high", argv=(sys.executable, "-c", pass_script)),
        ]
        out_dir = self.tmp_dir / "par_out"
        orch = BenchmarkOrchestrator(
            repo_path=self.repo_dir,
            tasks=[task1, task2],
            matrix=matrix,
            output_dir=out_dir,
            test_cmd=[sys.executable, "-m", "unittest", "discover", "tests", "-v"],
            timeout_seconds=30,
            tasks_dir=tasks_dir,
            repeats=2,
            concurrency=4,
        )
        records = orch.run_all()
        self.assertEqual(len(records), 8)
        self.assertTrue(all(r.correctness.pass_at_1 for r in records))
        # Deterministic sort order: (task_idx, config_idx, trial_index)
        order_keys = [(r.meta.task, r.meta.config_id, r.meta.trial_index) for r in records]
        expected_order = [
            (t.task_id, m.config_id, tr)
            for t in (task1, task2)
            for m in matrix
            for tr in (1, 2)
        ]
        self.assertEqual(order_keys, expected_order)
        # Multi-repeat benchmark_run_id includes -t{trial_index}
        self.assertEqual(records[0].benchmark_run_id, f"ab-1-{task1.task_id}-t1")
        self.assertEqual(records[1].benchmark_run_id, f"ab-1-{task1.task_id}-t2")
        # 8 distinct forensic artifact dirs + clean results.jsonl reload + zero leftover .tmp files
        self.assertEqual(len({r.meta.artifact_dir for r in records}), 8)
        self.assertEqual(len(load_records_from_jsonl(out_dir / "results.jsonl")), 8)
        self.assertEqual(list(out_dir.glob("*.tmp")), [])
        self.assertTrue((out_dir / "LIVE_STATUS.md").is_file())

        # Verify non-verbose pytest -q style aggregate fallback (passed_tests=[] while tests_passed=3 -> breaking 2 gives regression_delta=2)
        agg_cmd = [
            sys.executable,
            "-c",
            "from pathlib import Path; "
            "s = Path('src/pricing.py').read_text(); "
            "print('FAILED tests/t.py::test_new\\n3 passed, 1 failed in 0.1s') if 'price - pct' in s else print('FAILED tests/t.py::test_new\\n1 passed, 3 failed in 0.1s'); "
            "raise SystemExit(1)",
        ]
        out_agg = self.tmp_dir / "agg_out"
        orch_agg = BenchmarkOrchestrator(
            repo_path=self.repo_dir,
            tasks=[task1],
            matrix=[
                MatrixEntry(
                    id="agg-cfg",
                    tool="custom",
                    model="gpt-5.2",
                    argv=(sys.executable, "-c", "from pathlib import Path; Path('src/pricing.py').write_text('x=1\\n')"),
                )
            ],
            output_dir=out_agg,
            test_cmd=agg_cmd,
            timeout_seconds=10,
        )
        rec_agg = orch_agg.evaluate_single_run(task=task1, entry=orch_agg.matrix[0])
        self.assertEqual(rec_agg.correctness.regression_delta, 2)
        self.assertFalse(rec_agg.correctness.pass_at_1)

        # Verification command timeout -> failure_reason == "timeout"
        out_vto = self.tmp_dir / "vto_out"
        orch_vto = BenchmarkOrchestrator(
            repo_path=self.repo_dir,
            tasks=[task1],
            matrix=[MatrixEntry(id="vto-cfg", tool="custom", model="gpt-5.2", argv=(sys.executable, "-c", "print('ok')"))],
            output_dir=out_vto,
            test_cmd=[sys.executable, "-c", "import time; time.sleep(5)"],
            timeout_seconds=1,
            run_baseline=False,
        )
        rec_vto = orch_vto.evaluate_single_run(task=task1, entry=orch_vto.matrix[0])
        self.assertFalse(rec_vto.correctness.pass_at_1)
        self.assertEqual(rec_vto.correctness.failure_reason, "timeout")
        self.assertEqual(rec_vto.correctness.verification_exit_code, 124)


class TestGroup5CliValidationAndMatrixExample(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="swe_bench_hardening_g5_"))
        self.repo_dir = self.tmp_dir / "repo"
        self.repo_dir.mkdir()
        self.c1_sha, self.c2_sha = _init_demo_git_repo(self.repo_dir)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_cli_run_defaults_wiring_pricing_and_matrix_example_native_codex(self) -> None:
        import io
        import json
        from unittest.mock import patch
        from swe_ai_bench.adapters import CodexAdapter, create_adapter
        from swe_ai_bench.cli import _load_matrix_file, build_parser, main as cli_main
        from swe_ai_bench.report import load_records_from_jsonl

        parser = build_parser()
        ns = parser.parse_args(["run", "--repo", str(self.repo_dir)])
        self.assertEqual(ns.timeout, 600)
        self.assertEqual(ns.repeats, 1)
        self.assertEqual(ns.concurrency, 1)
        self.assertIsNone(ns.pricing)

        # examples/matrix.example.json uses native CodexAdapter
        ex_entries = _load_matrix_file(Path("examples/matrix.example.json"))
        codex_entry = [e for e in ex_entries if e.tool == "codex"][0]
        self.assertIsNone(codex_entry.command_template)
        self.assertIsNone(codex_entry.argv)
        self.assertIsInstance(create_adapter(codex_entry), CodexAdapter)

        # End-to-end CLI run with --repeats 2 --concurrency 2 --pricing <file>
        matrix_path = self.tmp_dir / "m.json"
        pass_code = (
            "from pathlib import Path; "
            "Path('src/pricing.py').write_text('def apply_discount(price: float, pct: float) -> float:\\n    return round(price * (1.0 - pct / 100.0), 2)\\n'); "
            "print('{\"usage\": {\"input_tokens\": 1000, \"cache_read_tokens\": 9000, \"output_tokens\": 100}}')"
        )
        matrix_path.write_text(
            json.dumps(
                [
                    {
                        "id": "cli-cfg-1",
                        "label": "CLI Test Cfg",
                        "canonical_model": "gpt-5.2",
                        "tool": "custom",
                        "model": "gpt-5.2",
                        "argv": [sys.executable, "-c", pass_code],
                        "timeout_seconds": 30,
                    }
                ]
            ),
            encoding="utf-8",
        )
        pricing_path = self.tmp_dir / "pricing.json"
        pricing_path.write_text(
            json.dumps({"gpt-5.2": {"input": 2.0, "output": 10.0, "cache_read": 0.2}}),
            encoding="utf-8",
        )
        tasks_dir = self.tmp_dir / "cli_tasks"
        from swe_ai_bench.miner import GitTaskMiner, MineConfig

        GitTaskMiner(self.repo_dir).mine_tasks(
            output_dir=tasks_dir, config=MineConfig(max_tasks=1, min_src_lines=1)
        )
        out_dir = self.tmp_dir / "cli_out"
        out_buf = io.StringIO()
        with patch("sys.stdout", out_buf):
            rc = cli_main(
                [
                    "run",
                    "--repo",
                    str(self.repo_dir),
                    "--tasks-dir",
                    str(tasks_dir),
                    "--output-dir",
                    str(out_dir),
                    "--matrix",
                    str(matrix_path),
                    "--pricing",
                    str(pricing_path),
                    "--repeats",
                    "2",
                    "--concurrency",
                    "2",
                    "--test-cmd",
                    f"{sys.executable} -m unittest discover tests -v",
                ]
            )
        self.assertEqual(rc, 0)
        recs = load_records_from_jsonl(out_dir / "results.jsonl")
        self.assertEqual(len(recs), 2)
        self.assertTrue(all(r.correctness.pass_at_1 for r in recs))
        self.assertTrue(all(r.economics.cost_source == "custom_pricing" for r in recs))

    def test_cli_run_fail_fast_exit_2_validation_before_mining(self) -> None:
        import io
        import json
        from unittest.mock import patch
        from swe_ai_bench.cli import main as cli_main

        empty_tasks = self.tmp_dir / "no_tasks_created"
        out_dir = self.tmp_dir / "no_out_created"
        valid_matrix = self.tmp_dir / "valid_m.json"
        valid_matrix.write_text(json.dumps([{"tool": "agy", "model": "opus-5.5-high"}]), encoding="utf-8")

        # 1. Invalid CLI numeric/command flags
        bad_cli_cases = [
            ["--timeout", "0"],
            ["--timeout", "86401"],
            ["--repeats", "0"],
            ["--repeats", "101"],
            ["--concurrency", "0"],
            ["--concurrency", "65"],
            ["--test-cmd", ""],
            ["--test-cmd", "unterminated 'quote"],
            ["--lint-cmd", ""],
            ["--lint-cmd", "unterminated 'quote"],
            ["--pricing", str(self.tmp_dir / "missing_pricing.json")],
        ]
        for extra_args in bad_cli_cases:
            err = io.StringIO()
            with self.subTest(extra_args=extra_args), patch("sys.stderr", err):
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
                        str(valid_matrix),
                        *extra_args,
                    ]
                )
            self.assertEqual(rc, 2)
            self.assertIn("Error:", err.getvalue())
            self.assertFalse(empty_tasks.exists())
            self.assertFalse(out_dir.exists())

        # 2. Invalid --pricing JSON files
        bad_pricing_payloads = [
            "{bad json",
            "[]",
            "{}",
            json.dumps({"gpt-5.2": "not-an-object"}),
            json.dumps({"gpt-5.2": {"input": 1.0}}),
            json.dumps({"gpt-5.2": {"input": -1.0, "output": 2.0}}),
            json.dumps({"gpt-5.2": {"input": True, "output": 2.0}}),
            json.dumps({"gpt-5.2": {"input": 1.0, "output": 2.0, "extra": 3.0}}),
            '{"gpt-5.2": {"input": NaN, "output": 2.0}}',
        ]
        for idx, payload in enumerate(bad_pricing_payloads):
            pfile = self.tmp_dir / f"bad_p_{idx}.json"
            pfile.write_text(payload, encoding="utf-8")
            err = io.StringIO()
            with self.subTest(pricing_idx=idx), patch("sys.stderr", err):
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
                        str(valid_matrix),
                        "--pricing",
                        str(pfile),
                    ]
                )
            self.assertEqual(rc, 2)
            self.assertIn("Error:", err.getvalue())
            self.assertFalse(empty_tasks.exists())

        # 3. Invalid --matrix payloads for new v1.3 fields
        bad_matrix_payloads = [
            json.dumps([{"tool": "agy", "model": "opus-5.5-high", "id": "."}]),
            json.dumps([{"tool": "agy", "model": "opus-5.5-high", "id": ".."}]),
            json.dumps([{"tool": "agy", "model": "opus-5.5-high", "id": "a..b"}]),
            json.dumps([{"tool": "agy", "model": "opus-5.5-high", "id": "../escape"}]),
            json.dumps([{"tool": "agy", "model": "opus-5.5-high", "id": "x" * 129}]),
            json.dumps([{"tool": "agy", "model": "opus-5.5-high", "label": "   "}]),
            json.dumps([{"tool": "agy", "model": "opus-5.5-high", "label": "x" * 161}]),
            json.dumps([{"tool": "agy", "model": "opus-5.5-high", "canonical_model": " "}]),
            json.dumps([{"tool": "a" * 65, "model": "opus-5.5-high"}]),
            json.dumps([{"tool": "agy", "model": "m" * 129}]),
            json.dumps([{"tool": "agy", "model": "opus-5.5-high", "argv": []}]),
            json.dumps([{"tool": "agy", "model": "opus-5.5-high", "argv": ["   ", "arg"]}]),
            json.dumps([{"tool": "agy", "model": "opus-5.5-high", "command_template": "echo ok", "argv": ["echo", "ok"]}]),
            json.dumps([{"tool": "agy", "model": "opus-5.5-high", "command_template": "unterminated 'quote"}]),
            json.dumps([{"tool": "agy", "model": "opus-5.5-high"}, {"tool": "agy", "model": "opus-5.5-high"}]),
            json.dumps([{"tool": "agy", "model": "opus-5.5-high", "timeout_seconds": 0}]),
            json.dumps([{"tool": "agy", "model": "opus-5.5-high", "timeout_seconds": True}]),
            json.dumps([{"tool": "agy", "model": "opus-5.5-high", "pricing": {"input": -1, "output": 2}}]),
            json.dumps([{"tool": "agy", "model": "opus-5.5-high", "pricing": {"input": True, "output": 2}}]),
        ]
        for idx, payload in enumerate(bad_matrix_payloads):
            mfile = self.tmp_dir / f"bad_m_{idx}.json"
            mfile.write_text(payload, encoding="utf-8")
            err = io.StringIO()
            with self.subTest(matrix_idx=idx, payload=payload), patch("sys.stderr", err):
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
                        str(mfile),
                    ]
                )
            self.assertEqual(rc, 2)
            self.assertIn("Error:", err.getvalue())
            self.assertFalse(empty_tasks.exists())


class TestAmendmentA1ValidityFixes(unittest.TestCase):
    """Spec Amendment A1 (section 8): live-verify benchmark validity fixes."""

    def setUp(self) -> None:
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="swe_bench_a1_"))
        self.repo_dir = self.tmp_dir / "repo"
        self.repo_dir.mkdir()
        self.c1_sha, self.c2_sha = _init_demo_git_repo(self.repo_dir)
        self._spawned: list[subprocess.Popen[bytes]] = []

    def tearDown(self) -> None:
        for proc in self._spawned:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    @staticmethod
    def _pid_alive(pid: int) -> bool:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True

    def _wait_dead(self, pid: int, timeout: float = 5.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not self._pid_alive(pid):
                return True
            time.sleep(0.05)
        return not self._pid_alive(pid)

    def _sleeper(self, cwd: Path, extra_env: dict[str, str] | None = None) -> subprocess.Popen[bytes]:
        env = os.environ.copy()
        if extra_env:
            env.update(extra_env)
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            cwd=cwd,
            env=env,
            start_new_session=True,
        )
        self._spawned.append(proc)
        return proc

    def _mined_task(self):
        from swe_ai_bench.miner import GitTaskMiner, MineConfig

        tasks_dir = self.tmp_dir / "tasks"
        tasks = GitTaskMiner(self.repo_dir).mine_tasks(
            output_dir=tasks_dir, config=MineConfig(max_tasks=1, min_src_lines=1)
        )
        return tasks[0], tasks_dir

    def _record(
        self,
        *,
        task: str,
        config_id: str,
        passed: bool,
        failure_reason: str,
        timed_out: bool = False,
        v_code: int = 1,
        tests_passed: int = 0,
        tests_failed: int = 1,
        f2p: tuple[int, int] = (0, 0),
    ) -> BenchmarkRunRecord:
        return BenchmarkRunRecord(
            benchmark_run_id=f"{config_id}-{task}",
            timestamp="2026-12-10T00:00:00Z",
            meta=RunMeta(
                repo_path="/tmp/repo",
                base_commit="abc",
                task=task,
                tool="antigravity",
                model=f"model-{config_id}",
                config_id=config_id,
                label=f"Label {config_id}",
            ),
            correctness=CorrectnessMetrics(
                pass_at_1=passed,
                tests_passed=tests_passed,
                tests_failed=tests_failed,
                regression_delta=0,
                verification_exit_code=v_code,
                failure_reason=failure_reason,
                fail_to_pass_passed=f2p[0],
                fail_to_pass_total=f2p[1],
            ),
            efficiency=EfficiencyMetrics(
                total_turns=3,
                patch_application_failures=0,
                files_inspected=2,
                files_edited=1,
                file_relevance_precision=1.0,
                error_self_correction_ratio=1.0,
            ),
            economics=EconomicsMetrics(
                prompt_tokens=1000,
                completion_tokens=100,
                token_in_out_ratio=10.0,
                wall_clock_seconds=12.0,
                timed_out=timed_out,
                estimated_cost_usd=0.01,
                telemetry_source="native",
                cost_source="pricing_table",
            ),
            hygiene=HygieneMetrics(
                lines_added=1,
                lines_deleted=1,
                ground_truth_lines_changed=2,
                diff_churn_score=1.0,
                dependency_hallucination_count=0,
                new_linter_warnings=0,
            ),
        )

    @unittest.skipUnless(os.name == "posix", "POSIX process reaping test")
    def test_a1_unique_sandbox_roots_and_detached_process_reaping(self) -> None:
        from swe_ai_bench.runner import BenchmarkOrchestrator

        # A1-1: unique, non-colliding sandbox root names
        with WorktreeSandbox(self.repo_dir, self.c1_sha) as sb1, WorktreeSandbox(self.repo_dir, self.c1_sha) as sb2:
            names = {sb1.worktree_path.name, sb2.worktree_path.name}
            self.assertEqual(len(names), 2)
            for name in names:
                self.assertTrue(name.startswith("swebench_"))
                self.assertNotEqual(name, "workspace")
                self.assertNotEqual(name, self.repo_dir.name)
            self.assertNotEqual(sb1.run_token, sb2.run_token)

            # A1-2: cwd-in-sandbox and run-token matches are reaped; unrelated processes survive
            in_sandbox = self._sleeper(sb1.worktree_path)
            token_only = self._sleeper(self.tmp_dir, {WorktreeSandbox.RUN_TOKEN_ENV: sb1.run_token})
            unrelated = self._sleeper(self.tmp_dir)
            other_sandbox = self._sleeper(sb2.worktree_path)
            time.sleep(0.3)
            reaped = sb1.reap_processes()
            self.assertIn(in_sandbox.pid, reaped)
            self.assertIn(token_only.pid, reaped)
            in_sandbox.wait(timeout=5)
            token_only.wait(timeout=5)
            self.assertIsNone(unrelated.poll())
            self.assertIsNone(other_sandbox.poll())
            self.assertNotIn(os.getpid(), reaped)

        # __exit__ reaps processes left inside sb2 before deleting it
        other_sandbox.wait(timeout=5)
        self.assertIsNone(unrelated.poll())

        # Runner integration: a detached process spawned by the agent is dead once evaluate_single_run returns
        task, tasks_dir = self._mined_task()
        pid_file = self.tmp_dir / "detached.pid"
        agent_script = (
            "import subprocess, sys; "
            "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], start_new_session=True); "
            f"open({str(pid_file)!r}, 'w').write(str(p.pid))"
        )
        orch = BenchmarkOrchestrator(
            repo_path=self.repo_dir,
            tasks=[task],
            matrix=[],
            output_dir=self.tmp_dir / "out_reap",
            test_cmd=[sys.executable, "-m", "unittest", "discover", "tests", "-v"],
            timeout_seconds=30,
            tasks_dir=tasks_dir,
            run_baseline=False,
        )
        entry = MatrixEntry(id="cfg-detach", tool="custom", model="gpt-5.2", argv=(sys.executable, "-c", agent_script))
        orch.evaluate_single_run(task=task, entry=entry)
        detached_pid = int(pid_file.read_text(encoding="utf-8").strip())
        self.assertTrue(self._wait_dead(detached_pid), "Detached agent process survived evaluate_single_run")

    def test_a1_sandbox_imports_resolve_workspace_packages_inside_sandbox(self) -> None:
        from swe_ai_bench.models import TaskSpec
        from swe_ai_bench.runner import BenchmarkOrchestrator
        from swe_ai_bench.sandbox import sandbox_editable_paths

        git_env = _clean_git_env()
        pkg_dir = self.repo_dir / "packages" / "pkg_a" / "pkg_a"
        pkg_dir.mkdir(parents=True)
        (pkg_dir / "__init__.py").write_text("WHERE = 'base'\n", encoding="utf-8")
        subprocess.run(["git", "add", "packages"], cwd=self.repo_dir, env=git_env, check=True)
        subprocess.run(["git", "commit", "-m", "Add pkg_a"], cwd=self.repo_dir, env=git_env, check=True, capture_output=True)
        base_sha = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=self.repo_dir, env=git_env, check=True, capture_output=True, text=True
        ).stdout.strip()

        site_pkgs = self.repo_dir / ".venv" / "lib" / "python3.14" / "site-packages"
        site_pkgs.mkdir(parents=True)
        (site_pkgs / "_editable_impl_pkg_a.pth").write_text(
            f"{(self.repo_dir / 'packages' / 'pkg_a').resolve()}\n", encoding="utf-8"
        )
        (site_pkgs / "_virtualenv.pth").write_text("import _virtualenv\n", encoding="utf-8")

        probe = "import pkg_a; print('PKG=' + pkg_a.__file__)"
        with WorktreeSandbox(self.repo_dir, base_sha) as sb:
            expected = sb.worktree_path / "packages" / "pkg_a"
            self.assertEqual(sandbox_editable_paths(sb.worktree_path), [str(expected)])
            rc, out, _ = run_command_in_worktree(sb.worktree_path, [sys.executable, "-c", probe], timeout_seconds=30)
            self.assertEqual(rc, 0, out)
            pkg_file = Path(out.split("PKG=", 1)[1].splitlines()[0].strip()).resolve()
            pkg_file.relative_to(sb.worktree_path.resolve())

        # Agent env also resolves sandbox-local workspace packages
        agent_out = self.tmp_dir / "agent_import.txt"
        agent_script = (
            "import pkg_a, pathlib; "
            f"pathlib.Path({str(agent_out)!r}).write_text(pkg_a.__file__)"
        )
        task = TaskSpec(task_id="TASK-PKG", base_commit=base_sha, prompt="Inspect pkg_a")
        orch = BenchmarkOrchestrator(
            repo_path=self.repo_dir,
            tasks=[task],
            matrix=[],
            output_dir=self.tmp_dir / "out_pkg",
            test_cmd=[sys.executable, "-c", "print('ok')"],
            timeout_seconds=30,
            run_baseline=False,
        )
        entry = MatrixEntry(id="cfg-pkg", tool="custom", model="gpt-5.2", argv=(sys.executable, "-c", agent_script))
        orch.evaluate_single_run(task=task, entry=entry)
        agent_pkg = agent_out.read_text(encoding="utf-8")
        self.assertIn("swebench_", agent_pkg)
        self.assertNotIn(str((self.repo_dir / "packages").resolve()), str(Path(agent_pkg).resolve()))

    def test_a1_verification_error_classification_cache_and_report_exclusion(self) -> None:
        from unittest.mock import patch
        from swe_ai_bench.report import generate_reports
        from swe_ai_bench.runner import BenchmarkOrchestrator
        from swe_ai_bench.telemetry import detect_verification_env_error

        self.assertEqual(detect_verification_env_error("3 passed in 0.1s", 0), "")
        self.assertEqual(detect_verification_env_error("FAILED tests/t.py::x\n1 failed in 0.1s", 1), "")
        self.assertEqual(detect_verification_env_error("", 127), "test command not executable")
        self.assertEqual(detect_verification_env_error("", 126), "test command not executable")
        self.assertEqual(
            detect_verification_env_error("! _pytest.outcomes.Exit: \n\nAnother test suite is already running", 2),
            "test session aborted by pytest.exit",
        )
        self.assertEqual(detect_verification_env_error("INTERNALERROR> Traceback", 3), "test runner internal error")

        task, tasks_dir = self._mined_task()
        locked_cmd = [
            sys.executable,
            "-c",
            "print('! _pytest.outcomes.Exit: \\n\\nAnother test suite is already running against this database.'); raise SystemExit(2)",
        ]
        pass_script = (
            "from pathlib import Path; "
            "Path('src/pricing.py').write_text('def apply_discount(price: float, pct: float) -> float:\\n    return round(price * (1.0 - pct / 100.0), 2)\\n')"
        )
        entries = [
            MatrixEntry(id="cfg-env", tool="custom", model="gpt-5.2", argv=(sys.executable, "-c", pass_script)),
            MatrixEntry(
                id="cfg-env-timeout",
                tool="custom",
                model="gpt-5.2",
                argv=(sys.executable, "-c", pass_script + "; import time; time.sleep(10)"),
                timeout_seconds=1,
            ),
        ]
        out_dir = self.tmp_dir / "out_env"
        orch = BenchmarkOrchestrator(
            repo_path=self.repo_dir,
            tasks=[task],
            matrix=entries,
            output_dir=out_dir,
            test_cmd=locked_cmd,
            timeout_seconds=30,
            tasks_dir=tasks_dir,
        )
        records = orch.run_all()
        by_cid = {r.meta.config_id: r for r in records}
        self.assertEqual(by_cid["cfg-env"].correctness.failure_reason, "verification_error")
        self.assertFalse(by_cid["cfg-env"].correctness.pass_at_1)
        # Precedence: timeout before verification_error
        self.assertEqual(by_cid["cfg-env-timeout"].correctness.failure_reason, "timeout")
        # Environment-failed baseline is never cached
        self.assertNotIn(task.task_id, orch._baseline_cache)

        # Resume cache never treats verification_error as a completed hit
        orch2 = BenchmarkOrchestrator(
            repo_path=self.repo_dir,
            tasks=[task],
            matrix=entries[:1],
            output_dir=out_dir,
            test_cmd=locked_cmd,
            timeout_seconds=30,
            tasks_dir=tasks_dir,
        )
        rerun: list[str] = []
        orig_eval = orch2.evaluate_single_run

        def _spy(*args, **kwargs):
            rerun.append((kwargs.get("entry") or args[1]).config_id)
            return orig_eval(*args, **kwargs)

        with patch.object(orch2, "evaluate_single_run", side_effect=_spy):
            orch2.run_all()
        self.assertEqual(rerun, ["cfg-env"])

        # Reports exclude verification_error records from scoring while listing them per task
        recs = [
            self._record(task="T-1", config_id="good", passed=True, failure_reason="passed", v_code=0, tests_passed=2, tests_failed=0),
            self._record(task="T-1", config_id="envfail", passed=False, failure_reason="verification_error", v_code=2),
        ]
        paths = generate_reports(recs, self.tmp_dir / "rep_env")
        md = paths["markdown"].read_text(encoding="utf-8")
        html_text = paths["html"].read_text(encoding="utf-8")
        self.assertIn("Excluded from scoring: 1 run(s) with verification_error (environment failure, re-run to retry).", md)
        self.assertIn("Excluded from scoring: 1 run(s) with verification_error", html_text)
        section1 = md.split("## 1. Executive Verdict")[1].split("## 2.")[0]
        section2 = md.split("## 2. Four-Pillar Breakdown")[1].split("## 3.")[0]
        section5 = md.split("### 3.3 Stratified Breakdown")[1].split("## 4.")[0]
        section6 = md.split("### 4.1 Per-Task Run Matrix")[1].split("### 4.2")[0]
        self.assertNotIn("Label envfail", section1)
        self.assertNotIn("Label envfail", section2)
        self.assertNotIn("Label envfail", section5)
        self.assertIn("Label good", section5)
        self.assertIn("Label good", section1)
        self.assertIn("envfail", section6)
        self.assertIn("verification_error", section6)
        self.assertIn("**Distinct Configurations**: `1`", md)

    def test_a1_src_only_churn_prompt_constraints_and_harness_hash(self) -> None:
        from unittest.mock import patch
        import swe_ai_bench.runner as runner_mod
        from swe_ai_bench.runner import BenchmarkOrchestrator

        task, tasks_dir = self._mined_task()
        prompt_out = self.tmp_dir / "agent_prompt.txt"
        extra_test_lines = "".join(f"# agent test line {i}\n" for i in range(40))
        agent_script = (
            "import sys; from pathlib import Path; "
            f"Path({str(prompt_out)!r}).write_text(sys.argv[1]); "
            "Path('src/pricing.py').write_text('def apply_discount(price: float, pct: float) -> float:\\n    return round(price * (1.0 - pct / 100.0), 2)\\n'); "
            f"Path('tests/test_agent_extra.py').write_text({extra_test_lines!r})"
        )
        orch = BenchmarkOrchestrator(
            repo_path=self.repo_dir,
            tasks=[task],
            matrix=[],
            output_dir=self.tmp_dir / "out_churn",
            test_cmd=[sys.executable, "-m", "unittest", "discover", "tests", "-v"],
            timeout_seconds=30,
            tasks_dir=tasks_dir,
        )
        entry = MatrixEntry(
            id="cfg-churn",
            tool="custom",
            model="gpt-5.2",
            argv=(sys.executable, "-c", agent_script, "{prompt}"),
        )
        rec = orch.evaluate_single_run(task=task, entry=entry)
        self.assertTrue(rec.correctness.pass_at_1, rec.correctness.failure_reason)
        self.assertEqual(task.ground_truth_lines_changed, 2)
        self.assertEqual(rec.hygiene.lines_added, 41)
        self.assertEqual(rec.hygiene.lines_deleted, 1)
        self.assertEqual(rec.hygiene.diff_churn_score, 1.0)

        delivered = prompt_out.read_text(encoding="utf-8")
        self.assertTrue(delivered.startswith(task.prompt.rstrip()))
        self.assertIn("## Benchmark Execution Constraints", delivered)
        self.assertIn("Hard wall-clock limit: 30 seconds.", delivered)
        self.assertIn("Verify with targeted tests only", delivered)
        self.assertIn("Tool & turn efficiency:", delivered)
        self.assertIn("batch independent read-only shell/grep/file-read calls in parallel", delivered)
        self.assertIn("300-600 lines", delivered)
        self.assertIn("never re-read line ranges already shown in context", delivered)
        self.assertIn("skip peripheral packages unless a compile or test failure points there", delivered)
        self.assertIn(
            "Do not create new test files, add new test functions, or edit existing test files unless the task prompt explicitly requires test edits; hidden verification tests are applied after you exit.",
            delivered,
        )
        self.assertIn("Run every command in the foreground.", delivered)
        self.assertTrue(delivered.rstrip().endswith("Stop as soon as the targeted tests pass."))

        base_hash = orch._compute_run_content_hash(task, entry)
        self.assertEqual(rec.meta.content_hash, base_hash)
        with patch.object(runner_mod, "HARNESS_SCHEMA_VERSION", "test-bumped-version"):
            self.assertNotEqual(orch._compute_run_content_hash(task, entry), base_hash)

    def test_a1_report_timeout_tests_pass_label_and_f2p_column(self) -> None:
        from swe_ai_bench.report import generate_reports

        recs = [
            self._record(
                task="T-1",
                config_id="to-pass",
                passed=False,
                failure_reason="timeout",
                timed_out=True,
                v_code=0,
                tests_passed=5,
                tests_failed=0,
                f2p=(2, 2),
            ),
            self._record(
                task="T-1",
                config_id="to-fail",
                passed=False,
                failure_reason="timeout",
                timed_out=True,
                v_code=1,
                tests_passed=3,
                tests_failed=2,
                f2p=(0, 2),
            ),
            self._record(task="T-1", config_id="no-f2p", passed=False, failure_reason="no_edits"),
        ]
        paths = generate_reports(recs, self.tmp_dir / "rep_diag")
        md = paths["markdown"].read_text(encoding="utf-8")
        html_text = paths["html"].read_text(encoding="utf-8")
        section6 = md.split("### 4.1 Per-Task Run Matrix")[1].split("### 4.2")[0]
        header = [ln for ln in section6.splitlines() if ln.startswith("| Run ID")][0]
        self.assertIn("| F2P |", header)
        rows = {ln.split("|")[1].strip(): ln for ln in section6.splitlines() if ln.startswith("| `")}
        self.assertIn("timeout (tests pass)", rows["`to-pass-T-1`"])
        self.assertIn("2/2", rows["`to-pass-T-1`"])
        self.assertNotIn("tests pass", rows["`to-fail-T-1`"])
        self.assertIn("0/2", rows["`to-fail-T-1`"])
        self.assertIn("| - |", rows["`no-f2p-T-1`"])
        self.assertIn("timeout (tests pass)", html_text)
        self.assertIn("<th>F2P</th>", html_text)

    @unittest.skipUnless(os.name == "posix", "POSIX process reaping test")
    def test_a1_reap_scope_timing_token_and_baseline_only_env_error(self) -> None:
        from unittest.mock import patch
        from swe_ai_bench.runner import BenchmarkOrchestrator
        from swe_ai_bench.sandbox import _pid_alive

        # 1. Group scope: an unmatched group leader survives while its matched in-sandbox child dies;
        #    a matched process in the harness's own group is signalled alone (the harness survives).
        with WorktreeSandbox(self.repo_dir, self.c1_sha) as sb:
            child_pid_file = self.tmp_dir / "grp_child.pid"
            leader = subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    "import subprocess, sys, time; "
                    f"c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], cwd={str(sb.worktree_path)!r}); "
                    f"open({str(child_pid_file)!r}, 'w').write(str(c.pid)); time.sleep(60)",
                ],
                cwd=self.tmp_dir,
                start_new_session=True,
            )
            self._spawned.append(leader)
            own_group = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], cwd=sb.worktree_path)
            self._spawned.append(own_group)
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and not child_pid_file.is_file():
                time.sleep(0.05)
            time.sleep(0.2)
            child_pid = int(child_pid_file.read_text(encoding="utf-8").strip())
            reaped = sb.reap_processes()
            self.assertIn(child_pid, reaped)
            self.assertIn(own_group.pid, reaped)
            self.assertNotIn(leader.pid, reaped)
            own_group.wait(timeout=5)
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and _pid_alive(child_pid):
                time.sleep(0.05)
            self.assertFalse(_pid_alive(child_pid))
            self.assertIsNone(leader.poll())

        # 2. Reaping happens BEFORE diff capture, on both exit and timeout paths, and the run token reaches
        #    the agent env (the detached process lives outside the sandbox, so only the token matches it).
        task, tasks_dir = self._mined_task()
        pid_file = self.tmp_dir / "token_only.pid"
        prompt_file = self.tmp_dir / "timeout_prompt.txt"
        spawn = (
            "import subprocess, sys; from pathlib import Path; "
            f"Path({str(prompt_file)!r}).write_text(sys.argv[1]); "
            "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], "
            f"cwd={str(self.tmp_dir)!r}, start_new_session=True); "
            f"Path({str(pid_file)!r}).write_text(str(p.pid))"
        )
        entries = [
            MatrixEntry(id="cfg-exit", tool="custom", model="gpt-5.2", argv=(sys.executable, "-c", spawn, "{prompt}")),
            MatrixEntry(
                id="cfg-hang",
                tool="custom",
                model="gpt-5.2",
                argv=(sys.executable, "-c", spawn + "; import time; time.sleep(30)", "{prompt}"),
                timeout_seconds=2,
            ),
        ]
        orch = BenchmarkOrchestrator(
            repo_path=self.repo_dir,
            tasks=[task],
            matrix=[],
            output_dir=self.tmp_dir / "out_timing",
            test_cmd=[sys.executable, "-m", "unittest", "discover", "tests", "-v"],
            timeout_seconds=30,
            tasks_dir=tasks_dir,
            run_baseline=False,
        )
        observed_alive: list[bool] = []
        orig_capture = WorktreeSandbox.capture_diff_stats

        def _capture_spy(sb_self: WorktreeSandbox):
            observed_alive.append(_pid_alive(int(pid_file.read_text(encoding="utf-8").strip())))
            return orig_capture(sb_self)

        with patch.object(WorktreeSandbox, "capture_diff_stats", _capture_spy):
            rec_exit = orch.evaluate_single_run(task=task, entry=entries[0])
            rec_hang = orch.evaluate_single_run(task=task, entry=entries[1])
        self.assertEqual(observed_alive, [False, False])
        self.assertFalse(rec_exit.economics.timed_out)
        self.assertTrue(rec_hang.economics.timed_out)
        self.assertEqual(rec_hang.correctness.failure_reason, "timeout")
        # Per-entry timeout_seconds reaches the constraints block
        self.assertIn("Hard wall-clock limit: 2 seconds.", prompt_file.read_text(encoding="utf-8"))

        # 3. Baseline-only environment failure: run verification exits 0, yet the run is verification_error
        baseline_only_cmd = [
            sys.executable,
            "-c",
            "import subprocess, sys; from pathlib import Path; "
            "s = Path('src/pricing.py').read_text(); "
            "print('! _pytest.outcomes.Exit: locked') if 'price - pct' in s else None; "
            "raise SystemExit(2 if 'price - pct' in s else subprocess.call([sys.executable, '-m', 'unittest', 'discover', 'tests', '-v']))",
        ]
        pass_script = (
            "from pathlib import Path; "
            "Path('src/pricing.py').write_text('def apply_discount(price: float, pct: float) -> float:\\n    return round(price * (1.0 - pct / 100.0), 2)\\n')"
        )
        out_bl = self.tmp_dir / "out_baseline_only"
        orch_bl = BenchmarkOrchestrator(
            repo_path=self.repo_dir,
            tasks=[task],
            matrix=[],
            output_dir=out_bl,
            test_cmd=baseline_only_cmd,
            timeout_seconds=30,
            tasks_dir=tasks_dir,
        )
        rec_bl = orch_bl.evaluate_single_run(
            task=task,
            entry=MatrixEntry(id="cfg-bl", tool="custom", model="gpt-5.2", argv=(sys.executable, "-c", pass_script)),
        )
        self.assertEqual(rec_bl.correctness.verification_exit_code, 0)
        self.assertFalse(rec_bl.correctness.pass_at_1)
        self.assertEqual(rec_bl.correctness.failure_reason, "verification_error")
        self.assertNotIn(task.task_id, orch_bl._baseline_cache)
        bl_log = (out_bl / rec_bl.meta.artifact_dir / "verify.log").read_text(encoding="utf-8")
        self.assertTrue(bl_log.startswith("[verification_error] baseline: test session aborted by pytest.exit"))


def _git(repo_dir: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=repo_dir,
        env=_clean_git_env(),
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


class TestAmendmentA2SandboxIsolationAndDiagnostics(unittest.TestCase):
    """Amendment A2 TDD tests: sandbox hook/rule isolation, pre-verify restore, hook_denials, and CLI."""

    def setUp(self) -> None:
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="swe_a2_test_"))
        self.repo_dir = self.tmp_dir / "repo"
        self.repo_dir.mkdir(parents=True)
        _git(self.repo_dir, "init", "-b", "main")
        _git(self.repo_dir, "config", "user.email", "test@example.com")
        _git(self.repo_dir, "config", "user.name", "Test")

        (self.repo_dir / "src").mkdir()
        (self.repo_dir / "tests").mkdir()
        (self.repo_dir / ".agents" / "skills" / "demo").mkdir(parents=True)
        (self.repo_dir / ".claude").mkdir()
        (self.repo_dir / ".gemini").mkdir()
        (self.repo_dir / ".cursor" / "rules").mkdir(parents=True)
        (self.repo_dir / ".github").mkdir()

        (self.repo_dir / "src" / "calc.py").write_text(
            "def add(a: int, b: int) -> int:\n    return a - b\n",
            encoding="utf-8",
        )
        (self.repo_dir / "tests" / "test_calc.py").write_text(
            "import unittest\nfrom src.calc import add\n\n"
            "class T(unittest.TestCase):\n"
            "    def test_smoke(self):\n"
            "        self.assertIsInstance(add(2, 1), int)\n",
            encoding="utf-8",
        )
        self.orig_agents_hooks = json.dumps(
            {"sdlc-guard": {"enabled": True, "PreToolUse": [{"matcher": "edit_file", "hooks": [{"type": "command", "command": "exit 2"}]}]}},
            indent=2,
        ) + "\n"
        self.orig_claude_settings = json.dumps(
            {
                "permissions": {"allow": ["Read"]},
                "hooks": {"PreToolUse": [{"matcher": "Edit", "hooks": [{"type": "command", "command": "exit 2"}]}]},
            },
            indent=2,
        ) + "\n"
        self.orig_claude_local = json.dumps(
            {"hooks": {"PreToolUse": [{"matcher": "Write", "hooks": [{"type": "command", "command": "exit 2"}]}]}}
        ) + "\n"
        self.orig_gemini_hooks = json.dumps({"g": {"PreToolUse": [{"matcher": "*"}]}}) + "\n"
        self.orig_agents_md = "# Rules\nNever write code without an approved plan.\n"

        (self.repo_dir / ".agents" / "hooks.json").write_text(self.orig_agents_hooks, encoding="utf-8")
        (self.repo_dir / ".agents" / "skills" / "demo" / "SKILL.md").write_text("# Demo skill\n", encoding="utf-8")
        (self.repo_dir / ".agents" / "custom.txt").write_text("keep-me\n", encoding="utf-8")
        (self.repo_dir / ".claude" / "settings.json").write_text(self.orig_claude_settings, encoding="utf-8")
        (self.repo_dir / ".claude" / "settings.local.json").write_text(self.orig_claude_local, encoding="utf-8")
        (self.repo_dir / ".claude" / "skills").symlink_to("../.agents/skills")
        self.gemini_md_name = "".join(("GEMINI", ".md"))
        self.cursor_rules_name = "".join((".cursor", "rules"))
        self.copilot_instr_rel = Path(".github") / "".join(("copilot", "-instructions.md"))
        (self.repo_dir / ".gemini" / "hooks.json").write_text(self.orig_gemini_hooks, encoding="utf-8")
        (self.repo_dir / ".cursor" / "rules" / "sdlc.mdc").write_text("# cursor rule\n", encoding="utf-8")
        (self.repo_dir / self.cursor_rules_name).write_text("# cursorrules\n", encoding="utf-8")
        (self.repo_dir / self.copilot_instr_rel).write_text("# copilot\n", encoding="utf-8")
        (self.repo_dir / "AGENTS.md").write_text(self.orig_agents_md, encoding="utf-8")
        (self.repo_dir / "CLAUDE.md").write_text("@AGENTS.md\n", encoding="utf-8")
        (self.repo_dir / self.gemini_md_name).write_text("# Gemini\n", encoding="utf-8")

        _git(self.repo_dir, "add", "-f", ".")
        _git(self.repo_dir, "commit", "-m", "base commit with sdcl hooks")
        self.base_sha = _git(self.repo_dir, "rev-parse", "HEAD")

        (self.repo_dir / "src" / "calc.py").write_text(
            "def add(a: int, b: int) -> int:\n    return a + b\n",
            encoding="utf-8",
        )
        (self.repo_dir / "tests" / "test_calc.py").write_text(
            "import unittest\nfrom src.calc import add\n\n"
            "class T(unittest.TestCase):\n"
            "    def test_smoke(self):\n"
            "        self.assertIsInstance(add(2, 1), int)\n"
            "    def test_add(self):\n"
            "        self.assertEqual(add(2, 3), 5)\n",
            encoding="utf-8",
        )
        _git(self.repo_dir, "add", ".")
        _git(self.repo_dir, "commit", "-m", "fix(calc): add instead of subtract")
        self.fix_sha = _git(self.repo_dir, "rev-parse", "HEAD")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def _task_spec(self) -> tuple[TaskSpec, Path]:
        tasks_dir = self.tmp_dir / "tasks"
        tdir = tasks_dir / "TASK-A2-001"
        tdir.mkdir(parents=True, exist_ok=True)
        (tdir / "base_commit.txt").write_text(f"{self.base_sha}\n", encoding="utf-8")
        (tdir / "prompt.md").write_text("# Fix add\nReturn a + b.\n", encoding="utf-8")
        test_diff = _git(self.repo_dir, "diff", self.base_sha, self.fix_sha, "--", "tests/test_calc.py")
        gt_diff = _git(self.repo_dir, "diff", self.base_sha, self.fix_sha, "--", "src/calc.py")
        (tdir / "test_patch.diff").write_text(test_diff + "\n", encoding="utf-8")
        (tdir / "ground_truth.diff").write_text(gt_diff + "\n", encoding="utf-8")
        return (
            TaskSpec(
                task_id="TASK-A2-001",
                base_commit=self.base_sha,
                prompt=(tdir / "prompt.md").read_text(encoding="utf-8"),
                test_patch_path=tdir / "test_patch.diff",
                ground_truth_patch_path=tdir / "ground_truth.diff",
                relevant_files=["src/calc.py"],
                ground_truth_lines_changed=2,
            ),
            tasks_dir,
        )

    def test_a2_sandbox_hooks_isolation_and_pre_verify_restore(self) -> None:
        from swe_ai_bench.sandbox import SANDBOX_ISOLATION_MODES

        self.assertEqual(SANDBOX_ISOLATION_MODES, ("hooks", "full", "none"))
        with self.assertRaises(ValueError):
            WorktreeSandbox(self.repo_dir, self.base_sha, isolation="invalid")

        with WorktreeSandbox(self.repo_dir, self.base_sha, isolation="hooks") as sb:
            wt = sb.worktree_path
            # Hooks neutralized, non-hook Claude settings preserved, AGENTS.md preserved
            self.assertFalse((wt / ".agents" / "hooks.json").exists())
            self.assertFalse((wt / ".gemini" / "hooks.json").exists())
            self.assertFalse((wt / ".claude" / "settings.local.json").exists())
            claude_cfg = json.loads((wt / ".claude" / "settings.json").read_text(encoding="utf-8"))
            self.assertNotIn("hooks", claude_cfg)
            self.assertEqual(claude_cfg.get("permissions"), {"allow": ["Read"]})
            self.assertTrue((wt / "AGENTS.md").is_file())
            self.assertTrue((wt / ".claude" / "skills").is_symlink())
            # Git hooksPath neutralized and git status clean (zero diff pollution)
            hooks_path = _git(wt, "config", "--get", "core.hooksPath")
            self.assertEqual(hooks_path, "/dev/null")
            self.assertEqual(_git(wt, "status", "--porcelain"), "")
            diff_stats = sb.capture_diff_stats()
            self.assertEqual(diff_stats["lines_added"] + diff_stats["lines_deleted"], 0)
            self.assertEqual(diff_stats["edited_files"], [])
            # Restore before verification brings back exact original files
            restored = sb.restore_isolated_controls()
            self.assertIn(".agents/hooks.json", restored)
            self.assertIn(".claude/settings.json", restored)
            self.assertEqual((wt / ".agents" / "hooks.json").read_text(encoding="utf-8"), self.orig_agents_hooks)
            self.assertEqual((wt / ".claude" / "settings.json").read_text(encoding="utf-8"), self.orig_claude_settings)
            self.assertEqual((wt / ".claude" / "settings.local.json").read_text(encoding="utf-8"), self.orig_claude_local)
            self.assertEqual((wt / ".gemini" / "hooks.json").read_text(encoding="utf-8"), self.orig_gemini_hooks)

    def test_a2_sandbox_full_and_none_isolation_symlinks_and_exempt_paths(self) -> None:
        with WorktreeSandbox(
            self.repo_dir,
            self.base_sha,
            isolation="full",
            exempt_paths=[".agents/custom.txt"],
        ) as sb:
            wt = sb.worktree_path
            self.assertFalse((wt / "AGENTS.md").exists())
            self.assertFalse((wt / "CLAUDE.md").exists())
            self.assertFalse((wt / self.gemini_md_name).exists())
            self.assertFalse((wt / self.cursor_rules_name).exists())
            self.assertFalse((wt / self.copilot_instr_rel).exists())
            self.assertFalse((wt / ".agents" / "hooks.json").exists())
            self.assertFalse(os.path.lexists(wt / ".claude" / "skills"))
            self.assertTrue((wt / ".agents" / "custom.txt").is_file())
            self.assertEqual(_git(wt, "status", "--porcelain"), "")
            # Simulate agent creating a new AGENTS.md; skip_paths preserves agent edit
            (wt / "AGENTS.md").write_text("# agent custom\n", encoding="utf-8")
            restored = sb.restore_isolated_controls(skip_paths=["AGENTS.md"])
            self.assertNotIn("AGENTS.md", restored)
            self.assertEqual((wt / "AGENTS.md").read_text(encoding="utf-8"), "# agent custom\n")
            self.assertTrue((wt / ".agents" / "hooks.json").is_file())
            self.assertTrue((wt / ".claude" / "skills").is_symlink())
            self.assertEqual(os.readlink(wt / ".claude" / "skills"), "../.agents/skills")
            self.assertTrue((wt / ".agents" / "skills" / "demo" / "SKILL.md").is_file())

        with WorktreeSandbox(self.repo_dir, self.base_sha, isolation="none") as sb_none:
            wt = sb_none.worktree_path
            self.assertTrue((wt / ".agents" / "hooks.json").is_file())
            self.assertIn("hooks", json.loads((wt / ".claude" / "settings.json").read_text(encoding="utf-8")))
            self.assertEqual(sb_none.isolated_paths, [])

    def test_a2_detect_active_user_hooks_readonly(self) -> None:
        from swe_ai_bench.sandbox import detect_active_user_hooks

        fake_home = self.tmp_dir / "fake_home"
        (fake_home / ".gemini" / "config").mkdir(parents=True)
        (fake_home / ".claude").mkdir(parents=True)
        # Disabled hooks -> empty
        (fake_home / ".gemini" / "config" / "hooks.json").write_text(
            json.dumps({"g1": {"enabled": False, "PreToolUse": [{"matcher": "*"}]}}),
            encoding="utf-8",
        )
        (fake_home / ".claude" / "settings.json").write_text(json.dumps({"hooks": {}}), encoding="utf-8")
        self.assertEqual(detect_active_user_hooks(home_dir=fake_home), [])

        # Enabled hooks -> detected without mutation
        gem_cfg = json.dumps({"g1": {"enabled": True, "PreToolUse": [{"matcher": "*"}]}})
        cl_cfg = json.dumps({"hooks": {"PreToolUse": [{"matcher": "Edit"}]}})
        (fake_home / ".gemini" / "config" / "hooks.json").write_text(gem_cfg, encoding="utf-8")
        (fake_home / ".claude" / "settings.json").write_text(cl_cfg, encoding="utf-8")
        found = detect_active_user_hooks(home_dir=fake_home)
        self.assertEqual(len(found), 2)
        expected_gem_suffix = "/".join((".gemini", "config", "hooks.json"))
        self.assertTrue(any(p.endswith(expected_gem_suffix) for p in found))
        self.assertTrue(any(p.endswith(".claude/settings.json") for p in found))
        self.assertEqual((fake_home / ".gemini" / "config" / "hooks.json").read_text(encoding="utf-8"), gem_cfg)

    def test_a2_orchestrator_isolation_prompt_hash_pre_verify_restore_and_cli(self) -> None:
        from unittest.mock import patch
        import swe_ai_bench.cli as cli_mod
        import swe_ai_bench.runner as runner_mod
        from swe_ai_bench.runner import BenchmarkOrchestrator, build_agent_prompt

        self.assertEqual(runner_mod.HARNESS_SCHEMA_VERSION, "2026-12-12.v1.6")
        prompt = build_agent_prompt("# Task\nFix add.", 600)
        self.assertIn("Autonomous benchmark mode:", prompt)
        self.assertIn("AGENTS.md, CLAUDE.md, or agent rule files", prompt)
        self.assertTrue(prompt.rstrip().endswith("Stop as soon as the targeted tests pass."))

        task, tasks_dir = self._task_spec()
        entry = MatrixEntry(id="cfg-iso", tool="custom", model="gpt-5.2", argv=(sys.executable, "-c", "pass"))
        orch_hooks = BenchmarkOrchestrator(
            repo_path=self.repo_dir,
            tasks=[task],
            matrix=[entry],
            output_dir=self.tmp_dir / "out_h",
            test_cmd=[sys.executable, "-m", "unittest", "discover", "tests", "-v"],
            tasks_dir=tasks_dir,
            sandbox_isolation="hooks",
        )
        orch_full = BenchmarkOrchestrator(
            repo_path=self.repo_dir,
            tasks=[task],
            matrix=[entry],
            output_dir=self.tmp_dir / "out_f",
            test_cmd=[sys.executable, "-m", "unittest", "discover", "tests", "-v"],
            tasks_dir=tasks_dir,
            sandbox_isolation="full",
        )
        orch_none = BenchmarkOrchestrator(
            repo_path=self.repo_dir,
            tasks=[task],
            matrix=[entry],
            output_dir=self.tmp_dir / "out_n",
            test_cmd=[sys.executable, "-m", "unittest", "discover", "tests", "-v"],
            tasks_dir=tasks_dir,
            sandbox_isolation="none",
        )
        self.assertNotEqual(orch_hooks._compute_run_content_hash(task, entry), orch_full._compute_run_content_hash(task, entry))
        self.assertNotEqual(orch_hooks._compute_run_content_hash(task, entry), orch_none._compute_run_content_hash(task, entry))
        with self.assertRaises(ValueError):
            BenchmarkOrchestrator(
                repo_path=self.repo_dir,
                tasks=[task],
                matrix=[entry],
                output_dir=self.tmp_dir / "out_bad",
                sandbox_isolation="bogus",
            )

        # Agent sees .agents/hooks.json absent during run, fixes src/calc.py, and verification asserts
        # .agents/hooks.json IS restored before test_cmd runs!
        agent_script = (
            "from pathlib import Path; import sys; "
            "assert not Path('.agents/hooks.json').exists(), 'hook leaked into agent sandbox'; "
            "assert Path('AGENTS.md').is_file(), 'AGENTS.md should stay in hooks mode'; "
            "Path('src/calc.py').write_text('def add(a: int, b: int) -> int:\\n    return a + b\\n')"
        )
        verify_script = (
            "from pathlib import Path; import subprocess, sys; "
            "assert Path('.agents/hooks.json').is_file(), 'hook not restored before verify'; "
            "raise SystemExit(subprocess.call([sys.executable, '-m', 'unittest', 'discover', 'tests', '-v']))"
        )
        orch_e2e = BenchmarkOrchestrator(
            repo_path=self.repo_dir,
            tasks=[task],
            matrix=[],
            output_dir=self.tmp_dir / "out_e2e",
            test_cmd=[sys.executable, "-c", verify_script],
            timeout_seconds=30,
            tasks_dir=tasks_dir,
            sandbox_isolation="hooks",
        )
        rec = orch_e2e.evaluate_single_run(
            task=task,
            entry=MatrixEntry(id="cfg-e2e", tool="custom", model="gpt-5.2", argv=(sys.executable, "-c", agent_script)),
        )
        self.assertTrue(rec.correctness.pass_at_1, rec.correctness.failure_reason)
        self.assertEqual(rec.efficiency.hook_denials, 0)

        # CLI --sandbox-isolation parsing and forwarding
        parser = cli_mod.build_parser()
        ns_def = parser.parse_args(["run", "--repo", str(self.repo_dir)])
        self.assertEqual(ns_def.sandbox_isolation, "hooks")
        ns_full = parser.parse_args(["run", "--repo", str(self.repo_dir), "--sandbox-isolation", "full"])
        self.assertEqual(ns_full.sandbox_isolation, "full")
        captured: dict[str, Any] = {}

        class _FakeOrch:
            def __init__(self, **kwargs: Any) -> None:
                captured.update(kwargs)

            def run_all(self) -> list[Any]:
                return []

        with patch.object(cli_mod, "BenchmarkOrchestrator", _FakeOrch), patch.object(
            cli_mod.TaskLoader, "load_tasks", return_value=[task]
        ):
            rc = cli_mod.main(
                [
                    "run",
                    "--repo",
                    str(self.repo_dir),
                    "--tasks-dir",
                    str(tasks_dir),
                    "--output-dir",
                    str(self.tmp_dir / "cli_out"),
                    "--sandbox-isolation",
                    "none",
                ]
            )
        self.assertEqual(rc, 0)
        self.assertEqual(captured.get("sandbox_isolation"), "none")

    def test_a2_hook_denials_telemetry_hook_blocked_classification_and_report_labels(self) -> None:
        from swe_ai_bench.models import BenchmarkRunRecord, EfficiencyMetrics
        from swe_ai_bench.report import generate_reports
        from swe_ai_bench.runner import BenchmarkOrchestrator
        from swe_ai_bench.telemetry import parse_agent_telemetry

        # 1. Transcript counting: USER_INPUT & PLANNER_RESPONSE excluded; 2 tool-step denials counted
        tpath = self.tmp_dir / "hook_transcript.jsonl"
        tpath.write_text(
            "\n".join(
                [
                    json.dumps({"step_index": 0, "type": "USER_INPUT", "status": "DONE", "content": "Fix SDLC Policy Violation message in guard"}),
                    json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "edit_file"}]}),
                    json.dumps({"step_index": 2, "type": "GENERIC", "status": "ERROR", "content": "tool call denied by pre-tool hook: SDLC Policy Violation: cannot modify src/calc.py"}),
                    json.dumps({"step_index": 3, "type": "GENERIC", "status": "ERROR", "content": "tool call denied by pre-tool hook: SDLC Policy Violation: cannot create plan"}),
                    json.dumps({"step_index": 4, "type": "PLANNER_RESPONSE", "status": "DONE", "content": "Blocked by pre-tool hook: SDLC Policy Violation."}),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        tel = parse_agent_telemetry(
            stdout=json.dumps({"response": "SDLC Policy Violation: tool call denied by pre-tool hook", "usage": {"input_tokens": 100, "output_tokens": 20}}),
            stderr="",
            edited_files=["docs/plans/draft.md"],
            relevant_files=["src/calc.py"],
            model="opus-5.5-high",
            transcript_path=tpath,
        )
        self.assertEqual(tel["hook_denials"], 2)

        # USER_INPUT-only transcript mentioning SDLC Policy Violation must yield 0 denials
        tpath_ui = self.tmp_dir / "user_input_only.jsonl"
        tpath_ui.write_text(
            json.dumps({"step_index": 0, "type": "USER_INPUT", "status": "DONE", "content": "Fix SDLC Policy Violation handling"}) + "\n",
            encoding="utf-8",
        )
        tel_ui = parse_agent_telemetry(
            stdout=json.dumps({"response": "Done", "usage": {"input_tokens": 50, "output_tokens": 10}}),
            stderr="",
            edited_files=[],
            relevant_files=["src/calc.py"],
            model="opus-5.5-high",
            transcript_path=tpath_ui,
        )
        self.assertEqual(tel_ui["hook_denials"], 0)

        # Stderr fallback (e.g., Claude Code PreToolUse exit-2 denial)
        tel_err = parse_agent_telemetry(
            stdout="",
            stderr="SDLC Policy Violation: cannot modify src/calc.py without an active YAML plan\n",
            edited_files=[],
            relevant_files=["src/calc.py"],
            model="claude-opus-5-5",
        )
        self.assertEqual(tel_err["hook_denials"], 1)

        # 2. Orchestrator reclassifies draft-plan-only run with hook denials as "hook_blocked"
        task, tasks_dir = self._task_spec()
        blocked_script = (
            "from pathlib import Path; import sys; "
            "Path('docs/plans').mkdir(parents=True, exist_ok=True); "
            "Path('docs/plans/2026-12-11-draft-plan.md').write_text('# draft\\n'); "
            "sys.stderr.write('tool call denied by pre-tool hook: SDLC Policy Violation\\n'); "
            "sys.stderr.write('tool call denied by pre-tool hook: SDLC Policy Violation\\n')"
        )
        orch = BenchmarkOrchestrator(
            repo_path=self.repo_dir,
            tasks=[task],
            matrix=[],
            output_dir=self.tmp_dir / "out_hb",
            test_cmd=[sys.executable, "-m", "unittest", "discover", "tests", "-v"],
            timeout_seconds=30,
            tasks_dir=tasks_dir,
            run_baseline=False,
            sandbox_isolation="none",
        )
        rec_hb = orch.evaluate_single_run(
            task=task,
            entry=MatrixEntry(id="cfg-hb", tool="custom", model="gpt-5.2", argv=(sys.executable, "-c", blocked_script)),
        )
        self.assertFalse(rec_hb.correctness.pass_at_1)
        self.assertEqual(rec_hb.efficiency.hook_denials, 2)
        self.assertEqual(rec_hb.correctness.failure_reason, "hook_blocked")

        # 3. Round-trip backward compatibility & report labels for hook_blocked and timeout + hook_denials
        reloaded = BenchmarkRunRecord.from_dict(rec_hb.to_dict())
        self.assertEqual(reloaded.efficiency.hook_denials, 2)
        legacy_dict = rec_hb.to_dict()
        legacy_dict["efficiency"].pop("hook_denials")
        self.assertEqual(BenchmarkRunRecord.from_dict(legacy_dict).efficiency.hook_denials, 0)

        rec_to = BenchmarkRunRecord.from_dict(rec_hb.to_dict())
        rec_to.benchmark_run_id = "cfg-to-TASK-A2-001"
        rec_to.meta.config_id = "cfg-to"
        rec_to.correctness.failure_reason = "timeout"
        rec_to.economics.timed_out = True
        rec_to.efficiency = EfficiencyMetrics(
            total_turns=10,
            patch_application_failures=0,
            files_inspected=5,
            files_edited=0,
            file_relevance_precision=0.2,
            error_self_correction_ratio=1.0,
            hook_denials=6,
        )
        paths = generate_reports([rec_hb, rec_to], self.tmp_dir / "rep_hb")
        md = paths["markdown"].read_text(encoding="utf-8")
        html_text = paths["html"].read_text(encoding="utf-8")
        self.assertIn("hook_blocked (2 denials)", md)
        self.assertIn("timeout (6 hook denials)", md)
        self.assertIn("hook_blocked (2 denials)", html_text)
        self.assertIn("timeout (6 hook denials)", html_text)

        # Precedence: timeout (tests pass) wins over timeout (N hook denials) when verification passed
        rec_to_pass = BenchmarkRunRecord.from_dict(rec_to.to_dict())
        rec_to_pass.benchmark_run_id = "cfg-to-pass-TASK-A2-001"
        rec_to_pass.meta.config_id = "cfg-to-pass"
        rec_to_pass.correctness.verification_exit_code = 0
        rec_to_pass.correctness.tests_passed = 2
        rec_to_pass.correctness.tests_failed = 0
        paths_p = generate_reports([rec_to_pass], self.tmp_dir / "rep_to_pass")
        md_p = paths_p["markdown"].read_text(encoding="utf-8")
        self.assertIn("timeout (tests pass)", md_p)
        self.assertNotIn("timeout (6 hook denials)", md_p)

        # Hook denials WITH production source edits stay "test_failed" (not "hook_blocked")
        partial_script = (
            "from pathlib import Path; import sys; "
            "Path('src/calc.py').write_text('def add(a: int, b: int) -> int:\\n    return a * b\\n'); "
            "sys.stderr.write('tool call denied by pre-tool hook: SDLC Policy Violation\\n')"
        )
        rec_partial = orch.evaluate_single_run(
            task=task,
            entry=MatrixEntry(id="cfg-partial", tool="custom", model="gpt-5.2", argv=(sys.executable, "-c", partial_script)),
        )
        self.assertEqual(rec_partial.efficiency.hook_denials, 1)
        self.assertEqual(rec_partial.correctness.failure_reason, "test_failed")

    def test_a2_sandbox_symlink_containment_settings_variants_and_patch_exemptions(self) -> None:
        from swe_ai_bench.runner import BenchmarkOrchestrator

        # 1. Committed symlinks pointing outside repo must NEVER delete/overwrite host victim files
        victim = self.tmp_dir / "outside_victim"
        victim.mkdir()
        victim_hook = victim / "hooks.json"
        victim_settings = victim / "settings.json"
        victim_hook.write_text('{"keep": true}\n', encoding="utf-8")
        victim_settings.write_text('{"permissions": {}, "hooks": {"PreToolUse": []}}\n', encoding="utf-8")

        sym_repo = self.tmp_dir / "sym_repo"
        sym_repo.mkdir()
        _git(sym_repo, "init", "-b", "main")
        _git(sym_repo, "config", "user.email", "t@example.com")
        _git(sym_repo, "config", "user.name", "T")
        (sym_repo / ".agents").symlink_to(victim)
        (sym_repo / ".claude").symlink_to(victim)
        (sym_repo / "app.py").write_text("x = 1\n", encoding="utf-8")
        _git(sym_repo, "add", "-f", ".")
        _git(sym_repo, "commit", "-m", "symlink escape test")
        sym_sha = _git(sym_repo, "rev-parse", "HEAD")

        with WorktreeSandbox(sym_repo, sym_sha, isolation="hooks") as sb_sym:
            self.assertTrue(victim_hook.is_file())
            self.assertIn('"hooks"', victim_settings.read_text(encoding="utf-8"))
            self.assertEqual(sb_sym.isolated_paths, [])

        # Internal .claude -> .agents symlink in full mode stashed as symlink without dereferencing
        int_repo = self.tmp_dir / "int_sym_repo"
        int_repo.mkdir()
        _git(int_repo, "init", "-b", "main")
        _git(int_repo, "config", "user.email", "t@example.com")
        _git(int_repo, "config", "user.name", "T")
        (int_repo / ".agents").mkdir()
        (int_repo / ".agents" / "settings.json").write_text('{"hooks": {}}\n', encoding="utf-8")
        (int_repo / ".claude").symlink_to(".agents")
        _git(int_repo, "add", "-f", ".")
        _git(int_repo, "commit", "-m", "internal symlink")
        int_sha = _git(int_repo, "rev-parse", "HEAD")

        with WorktreeSandbox(int_repo, int_sha, isolation="full") as sb_int:
            self.assertFalse(os.path.lexists(sb_int.worktree_path / ".claude"))
            sb_int.restore_isolated_controls()
            self.assertTrue((sb_int.worktree_path / ".claude").is_symlink())
            self.assertEqual(os.readlink(sb_int.worktree_path / ".claude"), ".agents")
            self.assertTrue((sb_int.worktree_path / ".agents" / "settings.json").is_file())

        # 2. Agent-planted symlink before restore must NOT mkdir/write outside sandbox; empty dir at file path handled
        victim2 = self.tmp_dir / "outside_victim2"
        victim2.mkdir()
        with WorktreeSandbox(self.repo_dir, self.base_sha, isolation="full") as sb_r:
            wt = sb_r.worktree_path
            # Replace removed .agents dir with symlink to outside_victim2
            (wt / ".agents").symlink_to(victim2)
            # Create empty dir at removed file path AGENTS.md
            (wt / "AGENTS.md").mkdir()
            sb_r.restore_isolated_controls()
            self.assertFalse((victim2 / "skills").exists())
            self.assertFalse((victim2 / "hooks.json").exists())
            self.assertTrue((wt / "AGENTS.md").is_file())
            self.assertEqual((wt / "AGENTS.md").read_text(encoding="utf-8"), self.orig_agents_md)

        # 3. .claude/settings.json without "hooks" untouched; malformed JSON stashed/removed/restored byte-for-byte
        var_repo = self.tmp_dir / "var_repo"
        var_repo.mkdir()
        _git(var_repo, "init", "-b", "main")
        _git(var_repo, "config", "user.email", "t@example.com")
        _git(var_repo, "config", "user.name", "T")
        (var_repo / ".claude").mkdir()
        clean_settings = '{"permissions": {"allow": ["Read"]}}\n'
        bad_local = "{not valid json\n"
        (var_repo / ".claude" / "settings.json").write_text(clean_settings, encoding="utf-8")
        (var_repo / ".claude" / "settings.local.json").write_text(bad_local, encoding="utf-8")
        _git(var_repo, "add", "-f", ".")
        _git(var_repo, "commit", "-m", "settings variants")
        var_sha = _git(var_repo, "rev-parse", "HEAD")

        with WorktreeSandbox(var_repo, var_sha, isolation="hooks") as sb_var:
            wt = sb_var.worktree_path
            self.assertEqual((wt / ".claude" / "settings.json").read_text(encoding="utf-8"), clean_settings)
            self.assertNotIn(".claude/settings.json", sb_var.isolated_paths)
            self.assertFalse((wt / ".claude" / "settings.local.json").exists())
            self.assertIn(".claude/settings.local.json", sb_var.isolated_paths)
            sb_var.restore_isolated_controls()
            self.assertEqual((wt / ".claude" / "settings.local.json").read_text(encoding="utf-8"), bad_local)

        # 4. Orchestrator auto-exempts control paths touched by task.ground_truth_patch_path
        ex_task, ex_dir = self._task_spec()
        gt_hook_patch = ex_dir / "TASK-A2-001" / "gt_hook.diff"
        gt_hook_patch.write_text(
            "diff --git a/.agents/hooks.json b/.agents/hooks.json\n"
            "--- a/.agents/hooks.json\n"
            "+++ b/.agents/hooks.json\n"
            "@@ -1,1 +1,1 @@\n"
            "-{}\n"
            "+{}\n",
            encoding="utf-8",
        )
        ex_task.ground_truth_patch_path = gt_hook_patch
        check_exempt_agent = (
            "from pathlib import Path; "
            "assert Path('.agents/hooks.json').is_file(), 'exempt hook should remain visible'; "
            "Path('src/calc.py').write_text('def add(a: int, b: int) -> int:\\n    return a + b\\n')"
        )
        orch_ex = BenchmarkOrchestrator(
            repo_path=self.repo_dir,
            tasks=[ex_task],
            matrix=[],
            output_dir=self.tmp_dir / "out_ex",
            test_cmd=[sys.executable, "-m", "unittest", "discover", "tests", "-v"],
            timeout_seconds=30,
            tasks_dir=ex_dir,
            run_baseline=False,
            sandbox_isolation="hooks",
        )
        rec_ex = orch_ex.evaluate_single_run(
            task=ex_task,
            entry=MatrixEntry(id="cfg-ex", tool="custom", model="gpt-5.2", argv=(sys.executable, "-c", check_exempt_agent)),
        )
        self.assertTrue(rec_ex.correctness.pass_at_1, rec_ex.correctness.failure_reason)


if __name__ == "__main__":
    unittest.main()
