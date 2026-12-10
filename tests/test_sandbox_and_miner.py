from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from swe_ai_bench.miner import GitTaskMiner, TaskLoader, init_task_scaffold
from swe_ai_bench.sandbox import WorktreeSandbox


def _init_demo_git_repo(repo_dir: Path) -> tuple[str, str]:
    """Create a real Git repo with C1 (buggy code) and C2 (fix + test)."""
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.name", "Test Bot"], cwd=repo_dir, check=True)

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
    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-m", "Initial commit with pricing module"], cwd=repo_dir, check=True, capture_output=True)
    c1_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo_dir, check=True, capture_output=True, text=True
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
    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True)
    subprocess.run(
        [
            "git",
            "commit",
            "-m",
            "Fix percentage discount calculation in apply_discount\n\nDetailed body: switch from flat subtraction to percentage multiplication.",
        ],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    c2_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo_dir, check=True, capture_output=True, text=True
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
        tasks_out = self.tmp_dir / "mined_tasks"
        miner = GitTaskMiner(self.repo_dir)
        mined = miner.mine_tasks(output_dir=tasks_out, max_tasks=5)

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

        tasks_out = self.tmp_dir / "mined_tasks"
        mined = GitTaskMiner(self.repo_dir).mine_tasks(output_dir=tasks_out, max_tasks=1)
        task = mined[0]

        worktree_Location = None
        with WorktreeSandbox(self.repo_dir, task.base_commit) as sandbox:
            worktree_Location = sandbox.worktree_path
            self.assertTrue(worktree_Location.exists())
            # In C1, pricing.py has the buggy implementation
            content = (worktree_Location / "src" / "pricing.py").read_text(encoding="utf-8")
            self.assertIn("return price - pct", content)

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
        (self.repo_dir / "uv.lock").write_text("version = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "uv.lock"], cwd=self.repo_dir, check=True)
        subprocess.run(
            ["git", "commit", "-m", "Track uv.lock"],
            cwd=self.repo_dir,
            check=True,
            capture_output=True,
        )
        head_sha = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=self.repo_dir, check=True, capture_output=True, text=True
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


if __name__ == "__main__":
    unittest.main()
