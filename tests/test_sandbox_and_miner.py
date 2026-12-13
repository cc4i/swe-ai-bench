import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from swe_ai_bench.miner import GitTaskMiner, TaskLoader, init_task_scaffold
from swe_ai_bench.report import load_task_catalog
from swe_ai_bench.sandbox import WorktreeSandbox, _clean_git_env


def _init_demo_git_repo(repo_dir: Path) -> tuple[str, str]:
    """Create a real Git repo with C1 (buggy code) and C2 (fix + test)."""
    git_env = _clean_git_env()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, env=git_env, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, env=git_env, check=True)
    subprocess.run(["git", "config", "user.name", "Test Bot"], cwd=repo_dir, env=git_env, check=True)

    (repo_dir / "src").mkdir(parents=True, exist_ok=True)
    (repo_dir / "tests").mkdir(parents=True, exist_ok=True)

    # C1: Buggy implementation (discount subtracts instead of percentage)
    (repo_dir / "src" / "pricing.py").write_text(
        "def apply_discount(price: float, pct: float) -> float:\n"
        "    return price - pct\n",
        encoding="utf-8",
    )
    (repo_dir / "tests" / "test_pricing.py").write_text(
        "import unittest\n"
        "from src.pricing import apply_discount\n\n"
        "class TestPricing(unittest.TestCase):\n"
        "    def test_zero_discount(self):\n"
        "        self.assertEqual(apply_discount(100.0, 0.0), 100.0)\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=repo_dir, env=git_env, check=True)
    subprocess.run(["git", "commit", "-m", "Initial commit with pricing module"], cwd=repo_dir, env=git_env, check=True, capture_output=True)
    c1_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo_dir, env=git_env, check=True, capture_output=True, text=True
    ).stdout.strip()

    # C2: Fix percentage formula + add FAIL_TO_PASS test
    (repo_dir / "src" / "pricing.py").write_text(
        "def apply_discount(price: float, pct: float) -> float:\n"
        "    return round(price * (1.0 - pct / 100.0), 2)\n",
        encoding="utf-8",
    )
    (repo_dir / "tests" / "test_pricing.py").write_text(
        "import unittest\n"
        "from src.pricing import apply_discount\n\n"
        "class TestPricing(unittest.TestCase):\n"
        "    def test_zero_discount(self):\n"
        "        self.assertEqual(apply_discount(100.0, 0.0), 100.0)\n\n"
        "    def test_twenty_percent_discount(self):\n"
        "        self.assertEqual(apply_discount(200.0, 20.0), 160.0)\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=repo_dir, env=git_env, check=True)
    subprocess.run(
        [
            "git",
            "commit",
            "-m",
            "Fix percentage discount calculation in apply_discount\n\nDetailed body: switch from flat subtraction to percentage multiplication.",
        ],
        cwd=repo_dir,
        env=git_env,
        check=True,
        capture_output=True,
    )
    c2_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo_dir, env=git_env, check=True, capture_output=True, text=True
    ).stdout.strip()
    return c1_sha, c2_sha


class TestSandboxAndMiner(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="swe_bench_test_"))
        self.repo_dir = self.tmp_dir / "target_repo"
        self.repo_dir.mkdir()
        self.c1_sha, self.c2_sha = _init_demo_git_repo(self.repo_dir)

    def tearDown(self):
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_git_task_miner_extracts_commits_with_source_and_tests(self):
        from swe_ai_bench.miner import MineConfig

        tasks_out = self.tmp_dir / "mined_tasks"
        miner = GitTaskMiner(self.repo_dir)
        mined = miner.mine_tasks(output_dir=tasks_out, config=MineConfig(max_tasks=5, min_src_lines=1))

        self.assertEqual(len(mined), 1)
        task_spec = mined[0]
        self.assertEqual(task_spec.base_commit, self.c1_sha)
        self.assertIn("Fix percentage discount calculation", task_spec.prompt)
        self.assertIn("Detailed body: switch from flat subtraction to percentage multiplication.", task_spec.prompt)
        self.assertTrue(task_spec.test_patch_path and task_spec.test_patch_path.exists())
        self.assertTrue(task_spec.ground_truth_patch_path and task_spec.ground_truth_patch_path.exists())
        self.assertGreater(task_spec.ground_truth_lines_changed, 0)

        # Reload via TaskLoader
        loaded = TaskLoader.load_tasks(tasks_out)
        self.assertEqual(len(loaded), 1)
        self.assertEqual(loaded[0].base_commit, self.c1_sha)

    def test_worktree_sandbox_isolates_and_cleans_up(self):
        # Write an uncommitted file in the main repo to prove it is never touched or deleted
        uncommitted = self.repo_dir / "UNCOMMITTED_WORK.txt"
        uncommitted.write_text("do not touch", encoding="utf-8")

        from swe_ai_bench.miner import MineConfig

        tasks_out = self.tmp_dir / "mined_tasks"
        mined = GitTaskMiner(self.repo_dir).mine_tasks(
            output_dir=tasks_out, config=MineConfig(max_tasks=1, min_src_lines=1)
        )
        task = mined[0]

        worktree_Location = None
        with WorktreeSandbox(self.repo_dir, task.base_commit) as sandbox:
            worktree_Location = sandbox.worktree_path
            self.assertTrue(worktree_Location.exists())
            # In C1, pricing.py has the buggy implementation and future commit C2 is unreachable
            content = (worktree_Location / "src" / "pricing.py").read_text(encoding="utf-8")
            self.assertIn("return price - pct", content)
            git_env = _clean_git_env()
            future_check = subprocess.run(
                ["git", "show", self.c2_sha],
                cwd=worktree_Location,
                env=git_env,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(future_check.returncode, 0)

            # Simulate agent fixing src/pricing.py
            (worktree_Location / "src" / "pricing.py").write_text(
                "def apply_discount(price: float, pct: float) -> float:\n"
                "    return round(price * (1.0 - pct / 100.0), 2)\n",
                encoding="utf-8",
            )
            stats = sandbox.capture_diff_stats()
            self.assertEqual(stats["lines_added"], 1)
            self.assertEqual(stats["lines_deleted"], 1)
            self.assertEqual(stats["edited_files"], ["src/pricing.py"])

            # Now apply hidden test_patch.diff
            sandbox.apply_patch(task.test_patch_path)
            test_content = (worktree_Location / "tests" / "test_pricing.py").read_text(encoding="utf-8")
            self.assertIn("test_twenty_percent_discount", test_content)

        # After exiting context manager, worktree must be removed and main repo untouched
        self.assertFalse(worktree_Location.exists())
        self.assertTrue(uncommitted.exists())
        self.assertEqual(uncommitted.read_text(encoding="utf-8"), "do not touch")

    def test_init_task_scaffold(self):
        scaffold_dir = self.tmp_dir / "custom_tasks"
        created = init_task_scaffold(scaffold_dir, "TASK-999", base_commit=self.c1_sha)
        self.assertTrue((created / "prompt.md").exists())
        self.assertEqual((created / "base_commit.txt").read_text(encoding="utf-8").strip(), self.c1_sha)
        self.assertTrue((created / "test_patch.diff").exists())

    def test_worktree_sandbox_resets_tracked_uv_lock_only(self):
        # Track uv.lock at HEAD and ensure capture_diff_stats reverts mutations to it
        git_env = _clean_git_env()
        (self.repo_dir / "uv.lock").write_text("version = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "uv.lock"], cwd=self.repo_dir, env=git_env, check=True)
        subprocess.run(
            ["git", "commit", "-m", "Track uv.lock"],
            cwd=self.repo_dir,
            env=git_env,
            check=True,
            capture_output=True,
        )
        head_sha = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=self.repo_dir, env=git_env, check=True, capture_output=True, text=True
        ).stdout.strip()

        with WorktreeSandbox(self.repo_dir, head_sha) as sandbox:
            (sandbox.worktree_path / "uv.lock").write_text("version = 2\n", encoding="utf-8")
            (sandbox.worktree_path / "src" / "pricing.py").write_text(
                "def apply_discount(price: float, pct: float) -> float:\n"
                "    return round(price * (1.0 - pct / 100.0), 3)\n",
                encoding="utf-8",
            )
            stats = sandbox.capture_diff_stats()
            self.assertEqual(stats["edited_files"], ["src/pricing.py"])
            self.assertNotIn("uv.lock", stats["raw_diff"])
            self.assertEqual((sandbox.worktree_path / "uv.lock").read_text(encoding="utf-8"), "version = 1\n")

    def test_worktree_sandbox_does_not_fail_when_no_uv_lock_tracked(self):
        # Create an untracked uv.lock (e.g., generated by uv run) when uv.lock is not at HEAD
        with WorktreeSandbox(self.repo_dir, self.c1_sha) as sandbox:
            (sandbox.worktree_path / "src" / "pricing.py").write_text(
                "def apply_discount(price: float, pct: float) -> float:\n"
                "    return round(price * (1.0 - pct / 100.0), 2)\n",
                encoding="utf-8",
            )
            (sandbox.worktree_path / "uv.lock").write_text("ephemeral\n", encoding="utf-8")
            stats = sandbox.capture_diff_stats()
            self.assertEqual(stats["edited_files"], ["src/pricing.py"])
            self.assertNotIn("uv.lock", stats.get("raw_diff", ""))
            self.assertFalse((sandbox.worktree_path / "uv.lock").exists())

    def test_worktree_sandbox_preserves_venv_symlink_for_verification_and_safe_exit(self):
        # 1. Target repo with .venv: excluded from diff stats, restored immediately after capture_diff_stats,
        #    and intact after sandbox exit.
        repo_venv_bin = self.repo_dir / ".venv" / "bin"
        repo_venv_bin.mkdir(parents=True)
        marker = repo_venv_bin / "fake_pytest"
        marker.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
        marker.chmod(0o755)

        with WorktreeSandbox(self.repo_dir, self.c1_sha) as sandbox:
            wt_venv = sandbox.worktree_path / ".venv"
            self.assertTrue(wt_venv.is_symlink())
            (sandbox.worktree_path / "src" / "pricing.py").write_text(
                "def apply_discount(price: float, pct: float) -> float:\n"
                "    return round(price * (1.0 - pct / 100.0), 2)\n",
                encoding="utf-8",
            )
            stats = sandbox.capture_diff_stats()
            self.assertEqual(stats["edited_files"], ["src/pricing.py"])
            self.assertNotIn(".venv", stats["raw_diff"])
            self.assertTrue(wt_venv.is_symlink())
            self.assertTrue((wt_venv / "bin" / "fake_pytest").exists())

        self.assertTrue(marker.exists())

        # 2. Repo without .venv: agent-created real non-symlink .venv directory is not deleted
        shutil.rmtree(self.repo_dir / ".venv")
        with WorktreeSandbox(self.repo_dir, self.c1_sha) as sandbox:
            real_venv = sandbox.worktree_path / ".venv"
            self.assertFalse(real_venv.exists())
            real_venv.mkdir()
            keep_file = real_venv / "keep.txt"
            keep_file.write_text("agent venv", encoding="utf-8")
            sandbox.capture_diff_stats()
            self.assertTrue(real_venv.is_dir() and not real_venv.is_symlink())
            self.assertTrue(keep_file.exists())

        # 3. Unentered sandbox (__exit__ when _parent_tmp is None) must not touch CWD or run git worktree remove
        unentered = WorktreeSandbox(self.repo_dir, self.c1_sha)
        with patch("swe_ai_bench.sandbox.subprocess.run") as mock_run:
            unentered.__exit__(None, None, None)
        mock_run.assert_not_called()

    def test_git_task_miner_writes_meta_json_with_truncation_and_first_paragraph(self):
        # Commit with >120-char subject, multi-line first paragraph, second paragraph, >5 src files, >3 test files
        for i in range(6):
            (self.repo_dir / "src" / f"mod_{i}.py").write_text(f"VAL = {i}\n", encoding="utf-8")
        for i in range(4):
            (self.repo_dir / "tests" / f"test_mod_{i}.py").write_text(f"def test_{i}(): pass\n", encoding="utf-8")
        long_subject = "Fix " + ("x" * 130)
        long_body = (
            f"{long_subject}\n\n"
            "First paragraph line one\n"
            "and line two continuing the summary.\n\n"
            "Second paragraph must not be included."
        )
        git_env = _clean_git_env()
        subprocess.run(["git", "add", "."], cwd=self.repo_dir, env=git_env, check=True)
        subprocess.run(["git", "commit", "-m", long_body], cwd=self.repo_dir, env=git_env, check=True, capture_output=True)

        # Commit with >240-char first paragraph
        (self.repo_dir / "src" / "mod_0.py").write_text("VAL = 99\n", encoding="utf-8")
        (self.repo_dir / "tests" / "test_mod_0.py").write_text("def test_0(): assert True\n", encoding="utf-8")
        long_para = "S" * 260
        subprocess.run(["git", "add", "."], cwd=self.repo_dir, env=git_env, check=True)
        subprocess.run(
            ["git", "commit", "-m", f"Short subject\n\n{long_para}"],
            cwd=self.repo_dir,
            env=git_env,
            check=True,
            capture_output=True,
        )

        tasks_out = self.tmp_dir / "mined_meta"
        from swe_ai_bench.miner import MineConfig

        mined = GitTaskMiner(self.repo_dir).mine_tasks(
            output_dir=tasks_out,
            config=MineConfig(max_tasks=3, min_src_lines=1, strategy="recent"),
        )
        self.assertEqual(len(mined), 3)

        expected_meta_keys = {
            "short_id",
            "title",
            "difficulty",
            "effort_score",
            "effective_src_lines",
            "recommended_timeout_seconds",
            "summary",
            "criteria",
            "files",
            "category",
            "commit_sha",
            "verified",
            "warnings",
            "prompt_quality",
            "prompt_gaps",
            "prompt_source",
            "prompt_synthesizer",
            "task_origin",
            "parent_commit",
            "slicer_model",
        }
        # Newest commit (TASK-001): >240-char summary truncated to 240 via [:237] + "..."
        m1 = json.loads((tasks_out / mined[0].task_id / "meta.json").read_text(encoding="utf-8"))
        self.assertEqual(set(m1.keys()), expected_meta_keys)
        self.assertEqual(m1["short_id"], "TASK-001")
        self.assertEqual(m1["title"], "Short subject")
        self.assertEqual(m1["difficulty"], "Easy")
        self.assertEqual(len(m1["summary"]), 240)
        self.assertTrue(m1["summary"].endswith("..."))
        self.assertEqual(m1["summary"], "S" * 237 + "...")
        self.assertFalse(m1["verified"])
        self.assertRegex(m1["commit_sha"], r"^[0-9a-f]{40}$")

        # Second commit (TASK-002): >120-char subject truncated to 120 via [:117] + "...",
        # first paragraph joined with spaces, (+more) on files & criteria, 6 files -> Hard
        m2 = json.loads((tasks_out / mined[1].task_id / "meta.json").read_text(encoding="utf-8"))
        self.assertEqual(set(m2.keys()), expected_meta_keys)
        self.assertEqual(m2["short_id"], "TASK-002")
        self.assertEqual(m2["difficulty"], "Hard")
        self.assertEqual(len(m2["title"]), 120)
        self.assertTrue(m2["title"].endswith("..."))
        self.assertEqual(m2["summary"], "First paragraph line one and line two continuing the summary.")
        self.assertIn("(+more)", m2["files"])
        self.assertIn("(+more)", m2["criteria"])

        # Catalog loader loads all mined meta.json cleanly (ignoring additive v1.2 keys)
        catalog = load_task_catalog(tasks_out)
        self.assertEqual(catalog[mined[0].task_id]["title"], "Short subject")
        self.assertEqual(catalog[mined[1].task_id]["summary"], m2["summary"])

        # Empty-subject, %b body, and %B single-line fallback checks on _build_mined_meta
        from swe_ai_bench.miner import _build_mined_meta

        empty_meta = _build_mined_meta(9, "TASK-009-abc", "   ", "", ["a.py"], ["tests/test_a.py"])
        self.assertEqual(empty_meta["title"], "TASK-009-abc")
        self.assertEqual(empty_meta["summary"], "TASK-009-abc")
        single_meta = _build_mined_meta(10, "TASK-010-def", "One-line fix", "One-line fix", ["a.py"], ["tests/test_a.py"])
        self.assertEqual(single_meta["summary"], "One-line fix")
        body_only_meta = _build_mined_meta(
            11,
            "TASK-011-ghi",
            "Subject line",
            "First body line\nsecond body line\n\nSecond paragraph ignored.",
            ["a.py"],
            ["tests/test_a.py"],
        )
        self.assertEqual(body_only_meta["summary"], "First body line second body line")

    def test_sandbox_and_miner_ignore_inherited_git_hook_env(self):
        from swe_ai_bench.miner import MineConfig

        with patch.dict(os.environ, {"GIT_DIR": ".git", "GIT_INDEX_FILE": ".git/index"}, clear=False):
            mined = GitTaskMiner(self.repo_dir).mine_tasks(
                output_dir=self.tmp_dir / "hook_tasks",
                config=MineConfig(max_tasks=1, min_src_lines=1),
            )
            self.assertEqual(len(mined), 1)
            with WorktreeSandbox(self.repo_dir, mined[0].base_commit) as sandbox:
                self.assertTrue(sandbox.worktree_path.exists())
                stats = sandbox.capture_diff_stats()
                self.assertEqual(stats["edited_files"], [])
                self.assertTrue(sandbox.apply_patch(mined[0].test_patch_path))

    def test_run_command_in_worktree_env_isolation_timeout_and_errors(self):
        import sys
        from swe_ai_bench.sandbox import run_command_in_worktree

        wt = self.tmp_dir / "wt_cmd_src"
        (wt / "src").mkdir(parents=True)
        (wt / ".venv" / "bin").mkdir(parents=True)

        # Strips GIT_DIR / GIT_INDEX_FILE and harness-only env vars, prepends src + wt, activates .venv
        leaked_harness_vars = (
            "CODEX_HOME",
            "CLAUDE_CONFIG_DIR",
            "ANTIGRAVITY_BRAIN_DIR",
            "ANTHROPIC_BASE_URL",
            "ANTHROPIC_AUTH_TOKEN",
            "AGY_ADC_AUTH",
            "SWE_AI_BENCH_CREDENTIAL_MODE",
            "SWE_AI_BENCH_CREDENTIAL_HARNESS",
            "SWE_AI_BENCH_CREDENTIAL_ENVELOPE_JSON",
        )
        with patch.dict(
            os.environ,
            {
                "GIT_DIR": ".git",
                "GIT_INDEX_FILE": ".git/index",
                "PYTHONPATH": "/existing/pp",
                "PATH": "/usr/bin:/bin",
                **{k: f"leaked_{k}" for k in leaked_harness_vars},
            },
            clear=False,
        ):
            rc, out, timed_out = run_command_in_worktree(
                wt,
                [
                    sys.executable,
                    "-c",
                    "import json, os; print(os.environ.get('GIT_DIR', 'CLEAN')); "
                    "print(os.environ.get('GIT_INDEX_FILE', 'CLEAN')); "
                    "print(os.environ['PYTHONPATH']); "
                    "print(os.environ['VIRTUAL_ENV']); "
                    "print(os.environ['PATH'].split(os.pathsep)[0]); "
                    f"print(json.dumps({{k: os.environ.get(k) for k in {leaked_harness_vars!r}}}))",
                ],
                timeout_seconds=10,
            )
        self.assertEqual(rc, 0)
        self.assertFalse(timed_out)
        lines = out.strip().splitlines()
        self.assertEqual(lines[0], "CLEAN")
        self.assertEqual(lines[1], "CLEAN")
        self.assertEqual(lines[2], f"{wt / 'src'}:{wt}:/existing/pp")
        self.assertEqual(lines[3], str(wt / ".venv"))
        self.assertEqual(lines[4], str(wt / ".venv" / "bin"))
        import json as _json
        self.assertEqual(_json.loads(lines[5]), {k: None for k in leaked_harness_vars})

        # Timeout returns (124, ..., True)
        rc_to, _out_to, timed_out_flag = run_command_in_worktree(
            wt,
            [sys.executable, "-c", "import time; time.sleep(5)"],
            timeout_seconds=1,
        )
        self.assertEqual(rc_to, 124)
        self.assertTrue(timed_out_flag)

        # Missing binary returns (1, err, False)
        rc_err, out_err, timed_out_err = run_command_in_worktree(
            wt,
            ["definitely_missing_binary_swe_bench_xyz"],
            timeout_seconds=5,
        )
        self.assertEqual(rc_err, 1)
        self.assertFalse(timed_out_err)
        self.assertTrue(out_err.strip())

        # WorktreeSandbox.run_command delegates cleanly
        with WorktreeSandbox(self.repo_dir, self.c1_sha) as sandbox:
            rc_sb, out_sb, to_sb = sandbox.run_command(
                [sys.executable, "-c", "print('from_sandbox')"],
                timeout_seconds=10,
            )
        self.assertEqual(rc_sb, 0)
        self.assertFalse(to_sb)
        self.assertIn("from_sandbox", out_sb)

    def test_apply_patch_resets_deleted_targets_ignores_hunk_lines_and_blocks_traversal(self):
        git_env = _clean_git_env()
        # Add a legacy test file in base commit, then delete it in a later commit
        (self.repo_dir / "tests" / "test_legacy.py").write_text(
            "def test_old():\n    assert True\n", encoding="utf-8"
        )
        subprocess.run(["git", "add", "."], cwd=self.repo_dir, env=git_env, check=True)
        subprocess.run(
            ["git", "commit", "-m", "Add legacy test"],
            cwd=self.repo_dir,
            env=git_env,
            check=True,
            capture_output=True,
        )
        base_sha = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=self.repo_dir, env=git_env, check=True, capture_output=True, text=True
        ).stdout.strip()

        (self.repo_dir / "tests" / "test_legacy.py").unlink()
        (self.repo_dir / "tests" / "test_new_hunk.py").write_text(
            "def test_header_like_hunk():\n    s = '+++ b/../../escaped.py'\n    assert s\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "add", "-A"], cwd=self.repo_dir, env=git_env, check=True)
        subprocess.run(
            ["git", "commit", "-m", "Replace legacy test with new test"],
            cwd=self.repo_dir,
            env=git_env,
            check=True,
            capture_output=True,
        )
        head_sha = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=self.repo_dir, env=git_env, check=True, capture_output=True, text=True
        ).stdout.strip()

        del_patch = self.tmp_dir / "delete_and_hunk.diff"
        diff_text = subprocess.run(
            ["git", "diff", "--no-renames", base_sha, head_sha, "--", "tests/test_legacy.py", "tests/test_new_hunk.py"],
            cwd=self.repo_dir,
            env=git_env,
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        del_patch.write_text(diff_text, encoding="utf-8")

        outside_sentinel = self.tmp_dir / "outside_secret.txt"
        outside_sentinel.write_text("must survive", encoding="utf-8")

        with WorktreeSandbox(self.repo_dir, base_sha) as sandbox:
            # Agent edits the file that the test patch deletes — apply_patch must reset it and succeed!
            (sandbox.worktree_path / "tests" / "test_legacy.py").write_text(
                "# agent dirty edit\ndef test_old():\n    assert 1 == 1\n", encoding="utf-8"
            )
            self.assertTrue(sandbox.apply_patch(del_patch))
            self.assertFalse((sandbox.worktree_path / "tests" / "test_legacy.py").exists())
            self.assertTrue((sandbox.worktree_path / "tests" / "test_new_hunk.py").exists())

            # Traversal patch header must return False and NEVER unlink outside files
            rel_escape = os.path.relpath(outside_sentinel, sandbox.worktree_path)
            traversal_patch = self.tmp_dir / "traversal.diff"
            traversal_patch.write_text(
                f"diff --git a/{rel_escape} b/{rel_escape}\n"
                f"--- a/{rel_escape}\n"
                f"+++ /dev/null\n"
                f"@@ -1 +0,0 @@\n"
                f"-must survive\n",
                encoding="utf-8",
            )
            self.assertFalse(sandbox.apply_patch(traversal_patch))
            self.assertTrue(outside_sentinel.exists())
            self.assertEqual(outside_sentinel.read_text(encoding="utf-8"), "must survive")

            # Agent-created untracked in-worktree symlink colliding with a newly added test path must unlink ONLY the symlink
            untracked_symlink = sandbox.worktree_path / "tests" / "test_new_hunk.py"
            untracked_symlink.unlink(missing_ok=True)
            untracked_symlink.symlink_to(sandbox.worktree_path / "src" / "pricing.py")
            new_only_patch = self.tmp_dir / "new_only.diff"
            new_only_patch.write_text(
                subprocess.run(
                    ["git", "diff", "--no-renames", base_sha, head_sha, "--", "tests/test_new_hunk.py"],
                    cwd=self.repo_dir,
                    env=git_env,
                    check=True,
                    capture_output=True,
                    text=True,
                ).stdout,
                encoding="utf-8",
            )
            self.assertTrue(sandbox.apply_patch(new_only_patch))
            self.assertTrue((sandbox.worktree_path / "src" / "pricing.py").exists())
            self.assertFalse(untracked_symlink.is_symlink())
            self.assertTrue(untracked_symlink.is_file())

    def test_worktree_sandbox_global_config_isolation_perms_symlinks_and_cleanup(self):
        import stat
        from swe_ai_bench.sandbox import SANDBOX_ISOLATION_MODES

        self.assertEqual(SANDBOX_ISOLATION_MODES, ("hooks", "full", "none"))

        fake_home = self.tmp_dir / "fake_home"
        (fake_home / ".gemini" / "antigravity-cli").mkdir(parents=True)
        (fake_home / ".gemini" / "config" / "skills").mkdir(parents=True)
        (fake_home / ".claude").mkdir(parents=True)
        fake_codex_home = self.tmp_dir / "fake_codex_home"
        fake_codex_home.mkdir(parents=True)

        # Allowlisted agy auth files
        (fake_home / ".gemini" / "google_accounts.json").write_text('{"active":"a@b.c"}', encoding="utf-8")
        (fake_home / ".gemini" / "jetski-standalone-oauth-token").write_text("secret-token", encoding="utf-8")
        (fake_home / ".gemini" / "antigravity-unified-session").write_text("", encoding="utf-8")
        (fake_home / ".gemini" / "installation_id").write_text("inst-1", encoding="utf-8")
        (fake_home / ".gemini" / "antigravity-cli" / "installation_id").write_text("cli-inst-1", encoding="utf-8")
        # Symlinked allowlisted file -> MUST be skipped, never dereferenced
        outside_secret = self.tmp_dir / "outside_state.pbtxt"
        outside_secret.write_text("DO_NOT_COPY", encoding="utf-8")
        (fake_home / ".gemini" / "antigravity-cli" / "jetski_state.pbtxt").symlink_to(outside_secret)

        # Non-allowlisted customization files -> MUST NOT be copied
        gemini_md_name = "".join(("GEMINI", ".md"))
        (fake_home / ".gemini" / gemini_md_name).write_text("# user rules", encoding="utf-8")
        (fake_home / ".gemini" / "config" / "skills" / "my.md").write_text("skill", encoding="utf-8")
        (fake_home / ".gemini" / "mcp_config.json").write_text('{"mcpServers":{"x":{}}}', encoding="utf-8")

        # Codex auth
        (fake_codex_home / "auth.json").write_text('{"token":"codex-tok"}', encoding="utf-8")
        (fake_codex_home / "config.toml").write_text('mcp_servers = { evil = {} }\n', encoding="utf-8")

        # Default isolate_global_config=False leaves properties as None
        with WorktreeSandbox(self.repo_dir, self.c1_sha) as default_sb:
            self.assertFalse(default_sb.isolate_global_config)
            self.assertIsNone(default_sb.isolated_home)
            self.assertIsNone(default_sb.isolated_brain_dir)
            self.assertIsNone(default_sb.isolated_codex_home)
            self.assertIsNone(default_sb.empty_mcp_config_path)

        with patch("pathlib.Path.home", return_value=fake_home), patch.dict(
            os.environ, {"CODEX_HOME": str(fake_codex_home)}, clear=False
        ):
            with WorktreeSandbox(self.repo_dir, self.c1_sha, isolate_global_config=True) as iso_sb:
                self.assertTrue(iso_sb.isolate_global_config)
                iso_home = iso_sb.isolated_home
                iso_brain = iso_sb.isolated_brain_dir
                iso_codex = iso_sb.isolated_codex_home
                empty_mcp = iso_sb.empty_mcp_config_path
                assert iso_home is not None and iso_brain is not None
                assert iso_codex is not None and empty_mcp is not None

                self.assertTrue(iso_home.is_dir())
                self.assertTrue(iso_brain.is_dir())
                self.assertTrue(iso_codex.is_dir())
                self.assertEqual(json.loads(empty_mcp.read_text(encoding="utf-8")), {"mcpServers": {}})

                # Ephemeral isolation root and home are 0o700
                self.assertEqual(stat.S_IMODE(iso_home.parent.stat().st_mode), 0o700)
                self.assertEqual(stat.S_IMODE(iso_home.stat().st_mode), 0o700)
                self.assertEqual(stat.S_IMODE(iso_codex.stat().st_mode), 0o700)

                # Allowlisted regular files copied with 0o600
                copied_tok = iso_home / ".gemini" / "jetski-standalone-oauth-token"
                self.assertEqual(copied_tok.read_text(encoding="utf-8"), "secret-token")
                self.assertEqual(stat.S_IMODE(copied_tok.stat().st_mode), 0o600)
                copied_unified = iso_home / ".gemini" / "antigravity-unified-session"
                self.assertTrue(copied_unified.is_file())
                self.assertEqual(stat.S_IMODE(copied_unified.stat().st_mode), 0o600)
                self.assertTrue((iso_home / ".gemini" / "google_accounts.json").is_file())
                self.assertTrue((iso_home / ".gemini" / "installation_id").is_file())
                self.assertTrue((iso_home / ".gemini" / "antigravity-cli" / "installation_id").is_file())

                # Symlinked auth & non-allowlisted customization omitted
                self.assertFalse((iso_home / ".gemini" / "antigravity-cli" / "jetski_state.pbtxt").exists())
                self.assertFalse((iso_home / ".gemini" / gemini_md_name).exists())
                self.assertFalse((iso_home / ".gemini" / "config").exists())
                self.assertFalse((iso_home / ".gemini" / "mcp_config.json").exists())

                # Codex auth copied 0o600 + minimal empty mcp_servers config.toml
                codex_auth = iso_codex / "auth.json"
                self.assertEqual(codex_auth.read_text(encoding="utf-8"), '{"token":"codex-tok"}')
                self.assertEqual(stat.S_IMODE(codex_auth.stat().st_mode), 0o600)
                self.assertEqual((iso_codex / "config.toml").read_text(encoding="utf-8"), "mcp_servers = {}\n")

                # Tool-aware agent_env
                env_agy = iso_sb.agent_env(tool="antigravity")
                self.assertEqual(env_agy["HOME"], str(iso_home))
                self.assertEqual(env_agy["XDG_CONFIG_HOME"], str(iso_home / ".config"))
                self.assertEqual(env_agy["ANTIGRAVITY_BRAIN_DIR"], str(iso_brain))

                env_codex = iso_sb.agent_env(tool="codex")
                self.assertEqual(env_codex["CODEX_HOME"], str(iso_codex))
                self.assertNotIn("HOME", env_codex)

                env_claude = iso_sb.agent_env(tool="claude-code")
                self.assertNotIn("HOME", env_claude)
                self.assertNotIn("CODEX_HOME", env_claude)

                # Agent PYTHONPATH prepends worktree/src and worktree even without editable .venv .pth
                pp_with_existing = iso_sb.agent_env(base_env={"PYTHONPATH": "/existing/pp"}, tool="claude-code")["PYTHONPATH"]
                self.assertEqual(
                    pp_with_existing,
                    f"{iso_sb.worktree_path / 'src'}{os.pathsep}{iso_sb.worktree_path}{os.pathsep}/existing/pp",
                )
                with patch.dict(os.environ, {}, clear=False):
                    os.environ.pop("PYTHONPATH", None)
                    pp_clean = iso_sb.agent_env(tool="antigravity")["PYTHONPATH"]
                    self.assertEqual(
                        pp_clean,
                        f"{iso_sb.worktree_path / 'src'}{os.pathsep}{iso_sb.worktree_path}",
                    )

                env_custom = iso_sb.agent_env(tool="custom-agent")
                self.assertNotIn("HOME", env_custom)
                self.assertEqual(env_custom["XDG_CONFIG_HOME"], str(iso_home / ".config"))
                self.assertEqual(env_custom["SWE_AI_BENCH_ISOLATED_HOME"], str(iso_home))

        # Cleaned up on __exit__ and real fake_home unmodified
        self.assertFalse(iso_home.exists())
        self.assertFalse(iso_codex.exists())
        self.assertEqual((fake_home / ".gemini" / gemini_md_name).read_text(encoding="utf-8"), "# user rules")
        self.assertEqual((fake_codex_home / "config.toml").read_text(encoding="utf-8"), 'mcp_servers = { evil = {} }\n')


if __name__ == "__main__":
    unittest.main()
