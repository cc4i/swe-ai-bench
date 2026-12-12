"""Unit and Git integration tests for Representative Task Mining (Phase 1 & Phase 2)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from swe_ai_bench.miner import (
    GitTaskMiner,
    MineConfig,
    _extract_files_from_diff,
    _is_test_path,
    classify_changed_path,
    validate_mine_config,
)
from swe_ai_bench.sandbox import _clean_git_env


def _git(repo: Path, *args: str, env_extra: dict[str, str] | None = None) -> str:
    env = _clean_git_env()
    if env_extra:
        env.update(env_extra)
    proc = subprocess.run(
        ["git", *args],
        cwd=repo,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _init_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    _git(repo_dir, "init", "-b", "main")
    _git(repo_dir, "config", "user.email", "dev@example.com")
    _git(repo_dir, "config", "user.name", "Bench Dev")


def _commit_files(
    repo: Path,
    files: dict[str, str | bytes | None],
    message: str,
    timestamp: int | None = None,
) -> str:
    for rel, content in files.items():
        target = repo / rel
        if content is None:
            if target.exists():
                target.unlink()
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(content, bytes):
                target.write_bytes(content)
            else:
                target.write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    env_extra: dict[str, str] | None = None
    if timestamp is not None:
        ts_str = f"{timestamp} +0000"
        env_extra = {"GIT_AUTHOR_DATE": ts_str, "GIT_COMMITTER_DATE": ts_str}
    _git(repo, "commit", "-m", message, env_extra=env_extra)
    return _git(repo, "rev-parse", "HEAD")


class TestPhase1RepresentativeMiner(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="swe_miner_p1_"))
        self.repo_dir = self.tmp_dir / "repo"
        _init_repo(self.repo_dir)
        self.base_sha = _commit_files(
            self.repo_dir,
            {
                "src/billing/calc.py": (
                    "def apply_discount(price: float, pct: float) -> float:\n"
                    "    return price - pct\n"
                ),
                "tests/test_calc.py": (
                    "import unittest\n"
                    "from src.billing.calc import apply_discount\n\n"
                    "class TestCalc(unittest.TestCase):\n"
                    "    def test_zero(self):\n"
                    "        self.assertEqual(apply_discount(100.0, 0.0), 100.0)\n"
                ),
            },
            "Initial commit",
            timestamp=1700000000,
        )

    def tearDown(self):
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_a1_interface_hint_requires_params_mentioned_and_stat_lines_are_stripped(self):
        from swe_ai_bench.miner import _strip_verification_stat_lines

        # A1-10 unit: verification-stat lines dropped, prose kept, blank runs collapsed
        body = (
            "Both backends now share one policy.\n"
            "\n"
            "Backend suite 5727 passed / 36 skipped / 1 xfailed, ratchet 865/865, ruff clean.\n"
            "\n"
            "\n"
            "An explicit cutoff is honoured on either scale.\n"
            "mypy clean, 12 tests passed.\n"
        )
        self.assertEqual(
            _strip_verification_stat_lines(body),
            "Both backends now share one policy.\n\nAn explicit cutoff is honoured on either scale.",
        )

        # A1-9 + A1-10 end-to-end: name mentioned without parameters keeps the full signature hint
        sha = _commit_files(
            self.repo_dir,
            {
                "src/billing/policy.py": (
                    "def resolve_cutoff(*, comparable: bool, requested: float | None, configured_default: float) -> float:\n"
                    "    if requested is not None:\n"
                    "        return requested\n"
                    "    return configured_default if comparable else 0.0\n"
                ),
                "tests/test_policy.py": (
                    "import unittest\n"
                    "from src.billing.policy import resolve_cutoff\n\n"
                    "class TestPolicy(unittest.TestCase):\n"
                    "    def test_default(self):\n"
                    "        self.assertEqual(resolve_cutoff(comparable=True, requested=None, configured_default=0.05), 0.05)\n"
                ),
            },
            "refactor(billing): one cutoff policy\n\n"
            "resolve_cutoff() is one branch on comparability.\n\n"
            "Backend suite 5727 passed / 36 skipped / 1 xfailed, ratchet 865/865, ruff clean.",
            timestamp=1700009000,
        )
        summary = GitTaskMiner(self.repo_dir).mine_tasks_with_summary(
            output_dir=self.tmp_dir / "a1_hints",
            config=MineConfig(max_tasks=5, min_src_lines=1, strategy="recent", rev_range=f"{sha}^..{sha}"),
        )
        self.assertEqual(len(summary.selected_tasks), 1)
        prompt = summary.selected_tasks[0].prompt
        self.assertIn("## Expected Interface", prompt)
        self.assertIn(
            "def resolve_cutoff(*, comparable: bool, requested: float | None, configured_default: float) -> float",
            prompt,
        )
        self.assertIn("resolve_cutoff() is one branch on comparability.", prompt)
        self.assertNotIn("5727 passed", prompt)
        self.assertNotIn("ratchet", prompt)

        # Name AND every parameter mentioned -> hint suppressed (no redundant leakage)
        sha_full = _commit_files(
            self.repo_dir,
            {
                "src/billing/rounding.py": (
                    "def round_cents(amount: float, places: int) -> float:\n"
                    "    return round(amount, places)\n"
                ),
                "tests/test_rounding.py": (
                    "import unittest\n"
                    "from src.billing.rounding import round_cents\n\n"
                    "class TestRounding(unittest.TestCase):\n"
                    "    def test_round(self):\n"
                    "        self.assertEqual(round_cents(1.234, 2), 1.23)\n"
                ),
            },
            "feat(billing): add round_cents(amount, places)",
            timestamp=1700009100,
        )
        s_full = GitTaskMiner(self.repo_dir).mine_tasks_with_summary(
            output_dir=self.tmp_dir / "a1_hints_full",
            config=MineConfig(max_tasks=5, min_src_lines=1, strategy="recent", rev_range=f"{sha_full}^..{sha_full}"),
        )
        self.assertEqual(len(s_full.selected_tasks), 1)
        self.assertNotIn("## Expected Interface", s_full.selected_tasks[0].prompt)

    def test_validate_mine_config_checks_all_bounds_enums_refs_and_hook_env(self):
        # Valid default config under inherited GIT_* hook env vars
        with patch.dict(os.environ, {"GIT_DIR": ".git", "GIT_INDEX_FILE": ".git/index"}, clear=False):
            validate_mine_config(MineConfig(), self.repo_dir)

        # Missing directory -> FileNotFoundError
        with self.assertRaises(FileNotFoundError):
            validate_mine_config(MineConfig(), self.tmp_dir / "missing_repo")

        # Existing non-Git directory -> ValueError
        non_git = self.tmp_dir / "not_a_git_repo"
        non_git.mkdir()
        with self.assertRaises(ValueError):
            validate_mine_config(MineConfig(), non_git)

        # Invalid numeric bounds, enums, languages, refs, dates, and verify_cmd
        bad_configs = [
            MineConfig(max_tasks=0),
            MineConfig(max_commits=0),
            MineConfig(min_src_lines=0),
            MineConfig(min_src_lines=50, max_src_lines=10),
            MineConfig(max_src_files=0),
            MineConfig(min_test_added_lines=0),
            MineConfig(verify_timeout=0),
            MineConfig(history_mode="invalid"),
            MineConfig(strategy="random"),
            MineConfig(prompt_hints="inline"),
            MineConfig(languages=("cobol",)),
            MineConfig(rev_range=""),
            MineConfig(rev_range="--exec=id"),
            MineConfig(rev_range="main HEAD"),
            MineConfig(rev_range="main\x00HEAD"),
            MineConfig(since="  "),
            MineConfig(until="2026-01-01\x00"),
            MineConfig(verify_cmd=()),
            MineConfig(verify_cmd=("   ",)),
        ]
        for cfg in bad_configs:
            with self.subTest(cfg=cfg):
                with self.assertRaises(ValueError):
                    validate_mine_config(cfg, self.repo_dir)

    def test_7_step_classify_changed_path_across_stacks_and_camelcase(self):
        expected = {
            # Step 1: non-code directories
            "docs/guide.md": "non_code_noise",
            "docs/test/helper.py": "non_code_noise",
            "examples/demo_test.py": "non_code_noise",
            ".github/workflows/ci.yml": "non_code_noise",
            ".sdlc/scripts/check.py": "non_code_noise",
            # Step 2: executable test code across stacks
            "tests/test_calc.py": "test_code",
            "conftest.py": "test_code",
            "src/ui.test.tsx": "test_code",
            "src/ui.spec.jsx": "test_code",
            "src/util.spec.mjs": "test_code",
            "pkg/auth_test.go": "test_code",
            "crates/core/parser_test.rs": "test_code",
            "src/test/java/com/acme/AuditTest.java": "test_code",
            "src/main/java/AuthIT.java": "test_code",
            "src/FooSpec.kt": "test_code",
            "spec/models/user_spec.rb": "test_code",
            "cpp/math_unittest.cpp": "test_code",
            "MyApp.Tests/CalcTests.cs": "test_code",
            "tests/OrderTest.php": "test_code",
            # CamelCase Java/Kotlin/C#/PHP source files must NOT misclassify
            "src/main/java/Audit.java": "source_code",
            "src/main/java/Commit.java": "source_code",
            "src/main/java/Latest.java": "source_code",
            "src/main/kotlin/Limit.kt": "source_code",
            "src/Unit.cs": "source_code",
            # Step 3: test support vs test docs
            "tests/README.md": "non_code_noise",
            "tests/notes.rst": "non_code_noise",
            "tests/fixtures/package.json": "test_support",
            "tests/fixtures/sample.txt": "test_support",
            "tests/fixtures/sample.png": "test_support",
            # Step 4: manifests outside test dirs
            "pyproject.toml": "manifest",
            "package.json": "manifest",
            "requirements-dev.txt": "manifest",
            "Cargo.toml": "manifest",
            "go.mod": "manifest",
            # Step 5: noise basenames & extensions
            "README.md": "non_code_noise",
            "uv.lock": "non_code_noise",
            "package-lock.json": "non_code_noise",
            "assets/logo.png": "non_code_noise",
            "static/app.min.js": "non_code_noise",
            # Step 6: production source code
            "src/billing/calc.py": "source_code",
            "frontend/App.tsx": "source_code",
            "cmd/server.go": "source_code",
            "src/lib.rs": "source_code",
            "scripts/deploy.sh": "source_code",
            # Step 7: fallback
            "config/settings.yaml": "non_code_noise",
        }
        for path, bucket in expected.items():
            with self.subTest(path=path):
                self.assertEqual(classify_changed_path(path), bucket)
        self.assertTrue(_is_test_path("src/ui.test.tsx"))
        self.assertFalse(_is_test_path("tests/README.md"))
        self.assertFalse(_is_test_path("src/main/java/Audit.java"))

    def test_extract_files_from_diff_header_only_b_segment_quotes_and_deletions(self):
        diff_text = (
            'diff --git a/src/lib/b/util.py b/src/lib/b/util.py\n'
            '--- a/src/lib/b/util.py\n'
            '+++ b/src/lib/b/util.py\n'
            '@@ -1,2 +1,3 @@\n'
            ' x = 1\n'
            '++++ b/fake_inside_hunk.py\n'
            '+++ b/also_inside_hunk.py\n'
            'diff --git a/src/old_deleted.py b/src/old_deleted.py\n'
            'deleted file mode 100644\n'
            '--- a/src/old_deleted.py\n'
            '+++ /dev/null\n'
            '@@ -1 +0,0 @@\n'
            '-gone = True\n'
            'diff --git "a/src/my file.py" "b/src/my file.py"\n'
            '--- "a/src/my file.py"\n'
            '+++ "b/src/my file.py"\n'
            '@@ -1 +1 @@\n'
            '-a = 1\n'
            '+a = 2\n'
        )
        files = _extract_files_from_diff(diff_text)
        self.assertEqual(files, ["src/lib/b/util.py", "src/old_deleted.py", "src/my file.py"])

    def test_static_gates_noise_docs_manifest_binary_mode_size_and_test_additions(self):
        # 1. Docs-only + test -> no_source_code
        _commit_files(
            self.repo_dir,
            {
                "README.md": "# Docs update\n",
                "docs/plans/p.md": "plan\n",
                "tests/test_calc.py": (
                    "import unittest\nfrom src.billing.calc import apply_discount\n"
                    "class TestCalc(unittest.TestCase):\n"
                    "    def test_zero(self):\n        self.assertEqual(apply_discount(100.0, 0.0), 100.0)\n"
                    "    def test_doc(self):\n        self.assertEqual(apply_discount(50.0, 0.0), 50.0)\n"
                ),
            },
            "Update docs and add doc test",
            timestamp=1700000100,
        )
        # 2. Noise commit prefix -> noise_commit
        _commit_files(
            self.repo_dir,
            {
                "src/billing/calc.py": "def apply_discount(price: float, pct: float) -> float:\n    return price - pct + 0\n",
                "tests/test_calc.py": (
                    "import unittest\nfrom src.billing.calc import apply_discount\n"
                    "class TestCalc(unittest.TestCase):\n"
                    "    def test_zero(self):\n        self.assertEqual(apply_discount(100.0, 0.0), 100.0)\n"
                    "    def test_chore(self):\n        self.assertTrue(True)\n"
                ),
            },
            "chore(deps): bump tooling",
            timestamp=1700000200,
        )
        # 3. Revert commit -> noise_commit
        _commit_files(
            self.repo_dir,
            {
                "src/billing/calc.py": "def apply_discount(price: float, pct: float) -> float:\n    return price - pct\n",
                "tests/test_calc.py": (
                    "import unittest\nfrom src.billing.calc import apply_discount\n"
                    "class TestCalc(unittest.TestCase):\n"
                    "    def test_zero(self):\n        self.assertEqual(apply_discount(100.0, 0.0), 100.0)\n"
                    "    def test_revert(self):\n        self.assertTrue(True)\n"
                ),
            },
            'Revert "feat: add cache"',
            timestamp=1700000300,
        )
        # 4. tests/README.md only -> no_test_code
        _commit_files(
            self.repo_dir,
            {
                "src/billing/calc.py": "def apply_discount(price: float, pct: float) -> float:\n    return float(price - pct)\n",
                "tests/README.md": "How to run tests\n",
            },
            "Document test setup with small calc tweak",
            timestamp=1700000400,
        )
        # 5. Binary PNG inside tests/fixtures/ (test_support) -> binary_or_empty_diff
        _commit_files(
            self.repo_dir,
            {
                "src/billing/calc.py": "def apply_discount(price: float, pct: float) -> float:\n    return round(price - pct, 2)\n",
                "tests/test_calc.py": (
                    "import unittest\nfrom src.billing.calc import apply_discount\n"
                    "class TestCalc(unittest.TestCase):\n"
                    "    def test_zero(self):\n        self.assertEqual(apply_discount(100.0, 0.0), 100.0)\n"
                    "    def test_img(self):\n        self.assertTrue(True)\n"
                ),
                "tests/fixtures/sample.png": b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x01",
            },
            "Add binary fixture test",
            timestamp=1700000500,
        )
        # Remove sample.png so later commits stay clean
        _commit_files(self.repo_dir, {"tests/fixtures/sample.png": None}, "chore: remove fixture", timestamp=1700000550)

        # 6. Mode-only chmod change -> binary_or_empty_diff
        (self.repo_dir / "src/billing/calc.py").chmod(0o755)
        (self.repo_dir / "tests/test_calc.py").chmod(0o755)
        _git(self.repo_dir, "add", "-A")
        _git(
            self.repo_dir,
            "commit",
            "-m",
            "Mark files executable",
            env_extra={"GIT_AUTHOR_DATE": "1700000600 +0000", "GIT_COMMITTER_DATE": "1700000600 +0000"},
        )

        # 7. Test-deletion-only commit -> no_test_additions
        _commit_files(
            self.repo_dir,
            {
                "src/billing/calc.py": "def apply_discount(price: float, pct: float) -> float:\n    return round(price - pct, 3)\n",
                "tests/test_calc.py": (
                    "import unittest\nfrom src.billing.calc import apply_discount\n"
                    "class TestCalc(unittest.TestCase):\n"
                    "    def test_zero(self):\n        self.assertEqual(apply_discount(100.0, 0.0), 100.0)\n"
                ),
            },
            "Remove obsolete test assertion",
            timestamp=1700000700,
        )

        # 8. Oversized commit (> max_src_lines=20 in test config) -> size_bounds
        big_lines = "\n".join(f"X_{i} = {i}" for i in range(30)) + "\n"
        _commit_files(
            self.repo_dir,
            {
                "src/billing/big.py": big_lines,
                "tests/test_big.py": "def test_big():\n    assert True\n",
            },
            "Add large generated table",
            timestamp=1700000800,
        )

        # 9. Manifest commit (pyproject.toml + source + test) -> manifest_change by default
        manifest_sha = _commit_files(
            self.repo_dir,
            {
                "pyproject.toml": '[project]\nname = "demo"\n',
                "src/billing/calc.py": "def apply_discount(price: float, pct: float) -> float:\n    return round(price * (1.0 - pct / 100.0), 2)\n",
                "tests/test_calc.py": (
                    "import unittest\nfrom src.billing.calc import apply_discount\n"
                    "class TestCalc(unittest.TestCase):\n"
                    "    def test_zero(self):\n        self.assertEqual(apply_discount(100.0, 0.0), 100.0)\n"
                    "    def test_pct(self):\n        self.assertEqual(apply_discount(200.0, 20.0), 160.0)\n"
                ),
            },
            "fix(billing): apply percentage rounding and update pyproject",
            timestamp=1700000900,
        )

        # 10. Clean valid commit mixed with docs + lockfile noise
        valid_sha = _commit_files(
            self.repo_dir,
            {
                "src/billing/calc.py": (
                    "def apply_discount(price: float, pct: float) -> float:\n"
                    "    if pct < 0 or pct > 100:\n"
                    "        raise ValueError('pct out of range')\n"
                    "    return round(price * (1.0 - pct / 100.0), 2)\n"
                ),
                "docs/FEATURE-MAP.md": "updated map\n",
                "uv.lock": "lockdata = 1\n",
                "tests/test_calc.py": (
                    "import unittest\nfrom src.billing.calc import apply_discount\n"
                    "class TestCalc(unittest.TestCase):\n"
                    "    def test_zero(self):\n        self.assertEqual(apply_discount(100.0, 0.0), 100.0)\n"
                    "    def test_pct(self):\n        self.assertEqual(apply_discount(200.0, 20.0), 160.0)\n"
                    "    def test_invalid_pct(self):\n"
                    "        with self.assertRaises(ValueError):\n"
                    "            apply_discount(100.0, -5.0)\n"
                ),
            },
            "fix(billing): validate discount percentage bounds\n\nReject negative or >100% discounts cleanly.",
            timestamp=1700001000,
        )

        out_dir = self.tmp_dir / "mined_default"
        miner = GitTaskMiner(self.repo_dir)
        summary = miner.mine_tasks_with_summary(
            output_dir=out_dir,
            config=MineConfig(max_tasks=10, min_src_lines=1, max_src_lines=20, strategy="recent"),
        )
        self.assertEqual(len(summary.selected_tasks), 1)
        self.assertEqual(summary.selected_summaries[0].commit_sha, valid_sha)
        self.assertEqual(summary.rejection_counts["root_commit"], 1)
        self.assertGreaterEqual(summary.rejection_counts["noise_commit"], 3)
        self.assertEqual(summary.rejection_counts["no_source_code"], 1)
        self.assertEqual(summary.rejection_counts["no_test_code"], 1)
        self.assertEqual(summary.rejection_counts["binary_or_empty_diff"], 2)
        self.assertEqual(summary.rejection_counts["no_test_additions"], 1)
        self.assertEqual(summary.rejection_counts["size_bounds"], 1)
        self.assertEqual(summary.rejection_counts["manifest_change"], 1)

        # Ground truth diff must exclude docs/FEATURE-MAP.md and uv.lock
        gt_text = summary.selected_tasks[0].ground_truth_patch_path.read_text(encoding="utf-8")
        self.assertIn("src/billing/calc.py", gt_text)
        self.assertNotIn("FEATURE-MAP.md", gt_text)
        self.assertNotIn("uv.lock", gt_text)
        self.assertEqual(summary.selected_tasks[0].relevant_files, ["src/billing/calc.py"])

        # With allow_manifest_changes=True, manifest_sha is mined, manifest excluded from ground_truth.diff, warning added
        out_manifest = self.tmp_dir / "mined_manifest"
        summary_m = miner.mine_tasks_with_summary(
            output_dir=out_manifest,
            config=MineConfig(
                max_tasks=10,
                min_src_lines=1,
                max_src_lines=20,
                allow_manifest_changes=True,
                strategy="recent",
            ),
        )
        shas = [s.commit_sha for s in summary_m.selected_summaries]
        self.assertIn(manifest_sha, shas)
        m_idx = shas.index(manifest_sha)
        m_gt = summary_m.selected_tasks[m_idx].ground_truth_patch_path.read_text(encoding="utf-8")
        self.assertNotIn("pyproject.toml", m_gt)
        self.assertIn("manifest_modified", summary_m.selected_summaries[m_idx].warnings)

    def test_submodule_mode_160000_rejected_under_binary_or_empty_diff(self):
        # Create a second git repo and commit a gitlink (mode 160000) alongside source + test
        sub_repo = self.tmp_dir / "sub_repo"
        _init_repo(sub_repo)
        sub_sha = _commit_files(sub_repo, {"a.txt": "hello\n"}, "Sub init")
        _git(
            self.repo_dir,
            "update-index",
            "--add",
            "--cacheinfo",
            "160000",
            sub_sha,
            "vendor_sub",
        )
        (self.repo_dir / "src/billing/calc.py").write_text(
            "def apply_discount(price: float, pct: float) -> float:\n    return round(price - pct, 2)\n",
            encoding="utf-8",
        )
        (self.repo_dir / "tests/test_calc.py").write_text(
            "import unittest\nfrom src.billing.calc import apply_discount\n"
            "class TestCalc(unittest.TestCase):\n"
            "    def test_sub(self):\n        self.assertEqual(apply_discount(10.0, 1.0), 9.0)\n",
            encoding="utf-8",
        )
        _git(self.repo_dir, "add", "src/billing/calc.py", "tests/test_calc.py")
        _git(self.repo_dir, "commit", "-m", "Add submodule with calc change")

        summary = GitTaskMiner(self.repo_dir).mine_tasks_with_summary(
            output_dir=self.tmp_dir / "sub_out",
            config=MineConfig(max_tasks=5, min_src_lines=1, strategy="recent"),
        )
        self.assertEqual(len(summary.selected_tasks), 0)
        self.assertEqual(summary.rejection_counts["binary_or_empty_diff"], 1)

    def test_renames_preserve_deletions_and_non_ascii_paths_extract_cleanly(self):
        # Commit 1: rename src/billing/calc.py -> src/lib/b/calc_v2.py and tests/test_calc.py -> tests/test_calc_v2.py
        rename_sha = _commit_files(
            self.repo_dir,
            {
                "src/billing/calc.py": None,
                "src/lib/b/calc_v2.py": (
                    "def apply_discount(price: float, pct: float) -> float:\n"
                    "    return round(price * (1.0 - pct / 100.0), 2)\n"
                ),
                "tests/test_calc.py": None,
                "tests/test_calc_v2.py": (
                    "import unittest\nfrom src.lib.b.calc_v2 import apply_discount\n"
                    "class TestCalcV2(unittest.TestCase):\n"
                    "    def test_pct(self):\n        self.assertEqual(apply_discount(100.0, 10.0), 90.0)\n"
                ),
            },
            "refactor(billing): relocate calc module to lib/b",
            timestamp=1700001100,
        )
        # Commit 2: non-ASCII filename
        unicode_sha = _commit_files(
            self.repo_dir,
            {
                "src/café.py": "def brew(cups: int) -> int:\n    return cups * 2\n",
                "tests/test_café.py": (
                    "from src.café import brew\n"
                    "def test_brew():\n    assert brew(3) == 6\n"
                ),
            },
            "feat: add cafe brewer helper",
            timestamp=1700001200,
        )

        out_dir = self.tmp_dir / "rename_unicode_out"
        summary = GitTaskMiner(self.repo_dir).mine_tasks_with_summary(
            output_dir=out_dir,
            config=MineConfig(max_tasks=5, min_src_lines=1, strategy="recent"),
        )
        self.assertEqual(len(summary.selected_tasks), 2)
        by_sha = {
            s.commit_sha: (t, s)
            for t, s in zip(summary.selected_tasks, summary.selected_summaries)
        }

        rename_task, _ = by_sha[rename_sha]
        gt_diff = rename_task.ground_truth_patch_path.read_text(encoding="utf-8")
        tp_diff = rename_task.test_patch_path.read_text(encoding="utf-8")
        self.assertIn("deleted file mode", gt_diff)
        self.assertIn("new file mode", gt_diff)
        self.assertIn("deleted file mode", tp_diff)
        self.assertIn("new file mode", tp_diff)
        self.assertEqual(rename_task.relevant_files, ["src/billing/calc.py", "src/lib/b/calc_v2.py"])

        unicode_task, _ = by_sha[unicode_sha]
        self.assertIn("src/café.py", unicode_task.relevant_files)
        self.assertIn("def brew", unicode_task.ground_truth_patch_path.read_text(encoding="utf-8"))

    def test_prompt_hints_trailer_stripping_empty_body_and_interface_extraction(self):
        # Commit 1: multi-line body with trailers + existing class adding a new method + top-level async fn
        _commit_files(
            self.repo_dir,
            {
                "src/billing/service.py": (
                    "class BillingService:\n"
                    "    def base(self) -> int:\n"
                    "        return 1\n"
                ),
                "tests/test_service.py": "def test_base():\n    assert True\n",
            },
            "chore: seed service",
            timestamp=1700001250,
        )
        rich_sha = _commit_files(
            self.repo_dir,
            {
                "src/billing/service.py": (
                    "class BillingService:\n"
                    "    def base(self) -> int:\n"
                    "        return 1\n\n"
                    "    async def compute_rebate(self, amount: int) -> int:\n"
                    "        secret_formula = amount // 10\n"
                    "        return secret_formula\n\n"
                    "async def calculate_cprt(total_cost: float, resolved: int) -> float | None:\n"
                    "    internal_guard = 0\n"
                    "    return None if resolved <= internal_guard else round(total_cost / resolved, 4)\n"
                ),
                "tests/test_service.py": (
                    "from src.billing.service import BillingService, calculate_cprt\n"
                    "def test_new_interfaces():\n"
                    "    svc = BillingService()\n"
                    "    assert hasattr(svc, 'compute_rebate')\n"
                    "    assert calculate_cprt is not None\n"
                ),
            },
            "feat(billing): support async rebate and cprt calculation\n\n"
            "Add asynchronous rebate computation and cost-per-resolved-task helper.\n\n"
            "Signed-off-by: Dev <dev@example.com>\n"
            "Co-authored-by: Bot <bot@example.com>\n"
            "Change-Id: I1234567890\n",
            timestamp=1700001300,
        )
        # Commit 2: sparse single-line commit (empty body) in TypeScript with export const arrow fn
        ts_sha = _commit_files(
            self.repo_dir,
            {
                "src/pricing.ts": (
                    "export const applyDiscount = (p: number, pct: number): number => Math.round(p * (1 - pct / 100));\n"
                    "export function formatCents(c: number, sym: string = '$'): string {\n"
                    "  const hidden = sym + c;\n"
                    "  return hidden;\n"
                    "}\n"
                ),
                "src/pricing.test.ts": (
                    "import { applyDiscount, formatCents } from './pricing';\n"
                    "test('works', () => {\n"
                    "  expect(applyDiscount(100, 10)).toBe(90);\n"
                    "  expect(formatCents(90)).toBe('$90');\n"
                    "});\n"
                ),
            },
            "feat: add pricing utils",
            timestamp=1700001400,
        )

        # Default --prompt-hints dir
        s_dir = GitTaskMiner(self.repo_dir).mine_tasks_with_summary(
            output_dir=self.tmp_dir / "hints_dir",
            config=MineConfig(max_tasks=5, min_src_lines=1, strategy="recent", prompt_hints="dir"),
        )
        by_sha = {m.commit_sha: (t, m) for t, m in zip(s_dir.selected_tasks, s_dir.selected_summaries)}

        rich_task, rich_meta = by_sha[rich_sha]
        self.assertIn("# Task: feat(billing): support async rebate and cprt calculation", rich_task.prompt)
        self.assertIn("## Problem Context\nAdd asynchronous rebate computation", rich_task.prompt)
        self.assertNotIn("Signed-off-by", rich_task.prompt)
        self.assertNotIn("Co-authored-by", rich_task.prompt)
        self.assertNotIn("Change-Id", rich_task.prompt)
        self.assertIn("## Affected Scope\n- `src/billing/`", rich_task.prompt)
        self.assertNotIn("src/billing/service.py", rich_task.prompt)
        self.assertIn("## Expected Interface", rich_task.prompt)
        self.assertIn("async def calculate_cprt(total_cost: float, resolved: int) -> float | None", rich_task.prompt)
        self.assertIn("class BillingService: async def compute_rebate(self, amount: int) -> int", rich_task.prompt)
        # Must NOT leak function bodies or test assertions
        self.assertNotIn("secret_formula", rich_task.prompt)
        self.assertNotIn("internal_guard", rich_task.prompt)
        self.assertNotIn("hasattr", rich_task.prompt)
        self.assertIn("interface_inferred_from_diff", rich_meta.warnings)
        self.assertIn("avoid modifying unrelated documentation, lockfiles, or dependency manifests", rich_task.prompt)

        ts_task, ts_meta = by_sha[ts_sha]
        self.assertNotIn("## Problem Context", ts_task.prompt)
        self.assertIn("sparse_commit_message", ts_meta.warnings)
        self.assertIn("export const applyDiscount", ts_task.prompt)
        self.assertNotIn("Math.round", ts_task.prompt)
        self.assertIn("export function formatCents(c: number, sym: string = '$'): string", ts_task.prompt)
        self.assertNotIn("const hidden", ts_task.prompt)

        # --prompt-hints none
        s_none = GitTaskMiner(self.repo_dir).mine_tasks_with_summary(
            output_dir=self.tmp_dir / "hints_none",
            config=MineConfig(max_tasks=5, min_src_lines=1, strategy="recent", prompt_hints="none"),
        )
        for t in s_none.selected_tasks:
            self.assertNotIn("## Affected Scope", t.prompt)
            self.assertNotIn("## Affected Modules", t.prompt)

        # --prompt-hints files
        s_files = GitTaskMiner(self.repo_dir).mine_tasks_with_summary(
            output_dir=self.tmp_dir / "hints_files",
            config=MineConfig(max_tasks=5, min_src_lines=1, strategy="recent", prompt_hints="files"),
        )
        by_sha_f = {m.commit_sha: t for t, m in zip(s_files.selected_tasks, s_files.selected_summaries)}
        self.assertIn("## Affected Modules\n- `src/billing/service.py`", by_sha_f[rich_sha].prompt)

    def test_category_and_difficulty_grading_in_meta_json(self):
        # Easy bugfix: 1 file, 2 lines, 1 hunk
        easy_sha = _commit_files(
            self.repo_dir,
            {
                "src/billing/calc.py": "def apply_discount(price: float, pct: float) -> float:\n    return round(price * (1.0 - pct / 100.0), 2)\n",
                "tests/test_calc.py": (
                    "import unittest\nfrom src.billing.calc import apply_discount\n"
                    "class TestCalc(unittest.TestCase):\n"
                    "    def test_pct(self):\n        self.assertEqual(apply_discount(200.0, 20.0), 160.0)\n"
                ),
            },
            "Fix percentage discount bug",
            timestamp=1700001500,
        )
        # Medium feature: 2 files, 50 lines (>45 effective -> Medium)
        med_body = "\n".join(f"def helper_{i}(x: int) -> int:\n    return x + {i}" for i in range(24)) + "\n"
        med_sha = _commit_files(
            self.repo_dir,
            {
                "src/billing/rates.py": med_body,
                "src/billing/tax.py": "def add_tax(v: float) -> float:\n    return round(v * 1.1, 2)\n",
                "tests/test_rates.py": "def test_rates():\n    assert True\n",
            },
            "feat(billing): add tax and rate helpers",
            timestamp=1700001600,
        )
        # Hard refactor: 5 files across 2 dirs
        hard_sha = _commit_files(
            self.repo_dir,
            {
                "src/billing/a.py": "A = 1\n",
                "src/billing/b.py": "B = 2\n",
                "src/reports/c.py": "C = 3\n",
                "src/reports/d.py": "D = 4\n",
                "src/reports/e.py": "E = 5\n",
                "tests/test_refactor.py": "def test_refactor():\n    assert True\n",
            },
            "refactor: reorganize billing and report modules",
            timestamp=1700001700,
        )

        out_dir = self.tmp_dir / "grading_out"
        summary = GitTaskMiner(self.repo_dir).mine_tasks_with_summary(
            output_dir=out_dir,
            config=MineConfig(max_tasks=5, min_src_lines=1, strategy="recent"),
        )
        by_sha = {m.commit_sha: m for m in summary.selected_summaries}
        self.assertEqual((by_sha[easy_sha].category, by_sha[easy_sha].difficulty), ("bugfix", "Easy"))
        self.assertEqual((by_sha[med_sha].category, by_sha[med_sha].difficulty), ("feature", "Medium"))
        self.assertEqual((by_sha[hard_sha].category, by_sha[hard_sha].difficulty), ("refactor", "Hard"))

        # Check meta.json exact 20-key v1.7.0 schema on disk
        for m in summary.selected_summaries:
            raw = json.loads((out_dir / m.task_id / "meta.json").read_text(encoding="utf-8"))
            self.assertEqual(
                set(raw.keys()),
                {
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
                },
            )
            self.assertEqual(raw["commit_sha"], m.commit_sha)
            self.assertFalse(raw["verified"])
            self.assertIsInstance(raw["warnings"], list)


class TestPhase2RepresentativeMiner(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="swe_miner_p2_"))
        self.repo_dir = self.tmp_dir / "repo"
        _init_repo(self.repo_dir)
        self.base_sha = _commit_files(
            self.repo_dir,
            {
                "src/core.py": "def base_val() -> int:\n    return 1\n",
                "tests/test_core.py": (
                    "import unittest\nfrom src.core import base_val\n"
                    "class TestCore(unittest.TestCase):\n"
                    "    def test_base(self):\n        self.assertEqual(base_val(), 1)\n"
                ),
            },
            "Initial commit",
            timestamp=1700000000,
        )

    def tearDown(self):
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_history_modes_merges_auto_and_rev_range_since_until_max_commits(self):
        # Create a --no-ff PR merge commit where code and tests are in SEPARATE commits
        _git(self.repo_dir, "checkout", "-b", "feat/validator")
        _commit_files(
            self.repo_dir,
            {"src/validator.py": "def is_valid(x: int) -> bool:\n    return x > 0\n"},
            "feat: add validator code only",
            timestamp=1700001000,
        )
        _commit_files(
            self.repo_dir,
            {
                "tests/test_validator.py": (
                    "import unittest\nfrom src.validator import is_valid\n"
                    "class TestValidator(unittest.TestCase):\n"
                    "    def test_pos(self):\n        self.assertTrue(is_valid(5))\n"
                )
            },
            "test: add validator tests only",
            timestamp=1700001100,
        )
        _git(self.repo_dir, "checkout", "main")
        merge_base_sha = _git(self.repo_dir, "rev-parse", "HEAD")
        _git(
            self.repo_dir,
            "merge",
            "--no-ff",
            "feat/validator",
            "-m",
            "Merge pull request #42 from dev/feat-validator\n\nAdd positive integer validator.",
            env_extra={"GIT_AUTHOR_DATE": "1700001200 +0000", "GIT_COMMITTER_DATE": "1700001200 +0000"},
        )
        merge_sha = _git(self.repo_dir, "rev-parse", "HEAD")

        # Non-merge commit later on main
        c_old = _commit_files(
            self.repo_dir,
            {
                "src/core.py": "def base_val() -> int:\n    return 2\n",
                "tests/test_core.py": (
                    "import unittest\nfrom src.core import base_val\n"
                    "class TestCore(unittest.TestCase):\n"
                    "    def test_base(self):\n        self.assertEqual(base_val(), 2)\n"
                ),
            },
            "fix(core): return 2 from base_val",
            timestamp=1700002000,
        )
        c_new = _commit_files(
            self.repo_dir,
            {
                "src/other.py": "def greet() -> str:\n    return 'hi'\n",
                "tests/test_other.py": "from src.other import greet\ndef test_greet():\n    assert greet() == 'hi'\n",
            },
            "feat(other): add greet helper",
            timestamp=1700010000,
        )

        miner = GitTaskMiner(self.repo_dir)

        # history_mode="commits" misses the split PR merge commit
        s_commits = miner.mine_tasks_with_summary(
            self.tmp_dir / "out_commits",
            config=MineConfig(max_tasks=5, min_src_lines=1, history_mode="commits", strategy="recent"),
        )
        self.assertEqual([m.commit_sha for m in s_commits.selected_summaries], [c_new, c_old])

        # history_mode="merges" captures the PR merge commit with base_commit = merge^1
        s_merges = miner.mine_tasks_with_summary(
            self.tmp_dir / "out_merges",
            config=MineConfig(max_tasks=5, min_src_lines=1, history_mode="merges", strategy="recent"),
        )
        self.assertEqual(len(s_merges.selected_tasks), 1)
        self.assertEqual(s_merges.selected_summaries[0].commit_sha, merge_sha)
        self.assertEqual(s_merges.selected_tasks[0].base_commit, merge_base_sha)

        # history_mode="auto" combines commits + merges sorted by %ct when commits < max_tasks
        s_auto = miner.mine_tasks_with_summary(
            self.tmp_dir / "out_auto",
            config=MineConfig(max_tasks=5, min_src_lines=1, history_mode="auto", strategy="recent"),
        )
        self.assertEqual([m.commit_sha for m in s_auto.selected_summaries], [c_new, c_old, merge_sha])

        # Positive rev_range test: only commits after c_old (should return only c_new)
        s_rev = miner.mine_tasks_with_summary(
            self.tmp_dir / "out_rev",
            config=MineConfig(max_tasks=5, min_src_lines=1, rev_range=f"{c_old}..HEAD", history_mode="commits"),
        )
        self.assertEqual([m.commit_sha for m in s_rev.selected_summaries], [c_new])

        # Positive max_commits=1 test: scans only HEAD (c_new)
        s_mc = miner.mine_tasks_with_summary(
            self.tmp_dir / "out_mc",
            config=MineConfig(max_tasks=5, min_src_lines=1, max_commits=1, history_mode="commits"),
        )
        self.assertEqual(s_mc.scanned_commits, 1)
        self.assertEqual([m.commit_sha for m in s_mc.selected_summaries], [c_new])

        # Positive since/until timestamp window test: isolate c_old (1700002000)
        s_dates = miner.mine_tasks_with_summary(
            self.tmp_dir / "out_dates",
            config=MineConfig(
                max_tasks=5,
                min_src_lines=1,
                since="1700001500 +0000",
                until="1700005000 +0000",
                history_mode="commits",
            ),
        )
        self.assertEqual([m.commit_sha for m in s_dates.selected_summaries], [c_old])

    def test_balanced_2_pass_selection_and_quality_scoring_vs_recent(self):
        from swe_ai_bench.miner import _TEST_ASSERTION_RE

        # Verify assertion regex across Python, JS/TS, Go, Rust, Java
        for snippet in (
            "def test_foo():",
            "assert x == 1",
            "self.assertEqual(a, b)",
            'it("works", () => {})',
            'test("works", () => {})',
            "expect(v).toBe(1)",
            "func TestAuth(t *testing.T) {",
            "#[test]\nfn foo() {}",
            "@Test\nvoid foo() {}",
        ):
            with self.subTest(snippet=snippet):
                self.assertIsNotNone(_TEST_ASSERTION_RE.search(snippet))

        # Older diverse commits: feature in billing + refactor in cli
        feat_sha = _commit_files(
            self.repo_dir,
            {
                "src/billing/invoice.py": "\n".join(f"def f_{i}(x: int) -> int:\n    return x + {i}" for i in range(6)) + "\n",
                "tests/test_invoice.py": (
                    "def test_invoice():\n"
                    "    assert 1 == 1\n    assert 2 == 2\n    assert 3 == 3\n    assert 4 == 4\n"
                ),
            },
            "feat(billing): add invoice helpers\n\nImplements line-item invoice calculations with full coverage.",
            timestamp=1700001000,
        )
        ref_sha = _commit_files(
            self.repo_dir,
            {
                "src/cli/parser.py": "def parse_a(v: str) -> str:\n    return v.strip()\n",
                "src/cli/render.py": "def render_a(v: str) -> str:\n    return v.upper()\n",
                "tests/test_cli.py": "def test_cli():\n    assert True\n",
            },
            "refactor(cli): split parser and renderer\n\nSeparates argument parsing from terminal formatting.",
            timestamp=1700002000,
        )
        # 5 consecutive recent bugfixes all editing the same file src/auth/login.py
        auth_shas: list[str] = []
        for i in range(5):
            auth_shas.append(
                _commit_files(
                    self.repo_dir,
                    {
                        "src/auth/login.py": f"def check_login(u: str) -> bool:\n    return len(u) > {i}\n",
                        "tests/test_login.py": f"def test_login_{i}():\n    assert True\n",
                    },
                    f"fix(auth): edge case #{i}\n\nDetailed description of authentication edge case fix #{i}.",
                    timestamp=1700003000 + i * 100,
                )
            )

        miner = GitTaskMiner(self.repo_dir)
        # Balanced max_tasks=3 MUST pick 1 bugfix (auth) + 1 feature (billing) + 1 refactor (cli)
        s_bal = miner.mine_tasks_with_summary(
            self.tmp_dir / "bal_3",
            config=MineConfig(max_tasks=3, min_src_lines=1, strategy="balanced", history_mode="commits"),
        )
        cats = {m.category for m in s_bal.selected_summaries}
        self.assertEqual(cats, {"bugfix", "feature", "refactor"})
        bal_shas = [m.commit_sha for m in s_bal.selected_summaries]
        self.assertIn(feat_sha, bal_shas)
        self.assertIn(ref_sha, bal_shas)

        # Pass 2 fill: asking for 6 tasks fills remaining slots from overlapping auth bugfixes cleanly
        s_fill = miner.mine_tasks_with_summary(
            self.tmp_dir / "bal_6",
            config=MineConfig(
                max_tasks=6,
                min_src_lines=1,
                strategy="balanced",
                history_mode="commits",
                difficulty_mix=None,
                slice_on_shortfall=False,
            ),
        )
        self.assertEqual(len(s_fill.selected_tasks), 6)

        # strategy="recent" returns strictly the 3 newest auth bugfixes in reverse timestamp order
        s_rec = miner.mine_tasks_with_summary(
            self.tmp_dir / "rec_3",
            config=MineConfig(max_tasks=3, min_src_lines=1, strategy="recent", history_mode="commits"),
        )
        self.assertEqual([m.commit_sha for m in s_rec.selected_summaries], list(reversed(auth_shas[-3:])))

    def test_monorepo_scoping_repo_root_globs_mixed_stacks_and_auto_test_cmd(self):
        from swe_ai_bench.miner import _matches_repo_glob

        self.assertTrue(_matches_repo_glob("backend/api.py", "backend/**"))
        self.assertFalse(_matches_repo_glob("other/backend/api.py", "backend/**"))
        self.assertTrue(_matches_repo_glob("src/a.py", "src/*.py"))

        # Seed pyproject.toml + package.json configs for auto_test_cmd
        _commit_files(
            self.repo_dir,
            {
                "backend/pyproject.toml": "[tool.pytest.ini_options]\ntestpaths = ['tests']\n",
                "frontend/package.json": json.dumps({"devDependencies": {"vitest": "^2.0.0"}}),
                "web_jest/package.json": json.dumps({"devDependencies": {"jest": "^29.0.0"}}),
            },
            "chore: add monorepo manifests",
            timestamp=1700001000,
        )
        py_be_sha = _commit_files(
            self.repo_dir,
            {
                "backend/api.py": "def ping() -> str:\n    return 'pong'\n",
                "backend/tests/test_api.py": "def test_ping():\n    assert True\n",
                "backend/tests/conftest.py": "FIXTURE = 1\n",
            },
            "feat(backend): add ping endpoint",
            timestamp=1700001100,
        )
        other_be_sha = _commit_files(
            self.repo_dir,
            {
                "other/backend/api.py": "def other_ping() -> str:\n    return 'no'\n",
                "other/backend/tests/test_api.py": "def test_other():\n    assert True\n",
            },
            "feat(other): nested backend lookalike",
            timestamp=1700001200,
        )
        ts_js_sha = _commit_files(
            self.repo_dir,
            {
                "frontend/src/app.tsx": "export function app(): number { return 1; }\n",
                "frontend/src/helper.js": "export function h() { return 2; }\n",
                "frontend/src/app.test.tsx": "test('app', () => { expect(1).toBe(1); });\n",
            },
            "feat(frontend): add app and js helper",
            timestamp=1700001300,
        )
        jest_sha = _commit_files(
            self.repo_dir,
            {
                "web_jest/src/math.ts": "export function add(a: number, b: number): number { return a + b; }\n",
                "web_jest/src/math.test.ts": "test('add', () => { expect(1).toBe(1); });\n",
            },
            "feat(web_jest): add math",
            timestamp=1700001350,
        )
        go_sha = _commit_files(
            self.repo_dir,
            {
                "pkg/auth/auth.go": "package auth\nfunc Check() bool { return true }\n",
                "pkg/auth/auth_test.go": "package auth\nimport \"testing\"\nfunc TestCheck(t *testing.T) {}\n",
            },
            "feat(go): add auth check",
            timestamp=1700001400,
        )
        rust_sha = _commit_files(
            self.repo_dir,
            {
                "crates/core/lib.rs": "pub fn run() -> i32 { 1 }\n",
                "crates/core/run_test.rs": "#[test]\nfn test_run() { assert_eq!(1, 1); }\n",
            },
            "feat(rust): add run",
            timestamp=1700001450,
        )
        mixed_sha = _commit_files(
            self.repo_dir,
            {
                "backend/shared.py": "X = 1\n",
                "frontend/src/shared.ts": "export const X = 1;\n",
                "backend/tests/test_shared.py": "def test_x():\n    assert True\n",
            },
            "feat: mixed stack commit",
            timestamp=1700001500,
        )
        excl_fixture_sha = _commit_files(
            self.repo_dir,
            {
                "backend/clean.py": "Y = 2\n",
                "backend/tests/test_clean.py": "def test_y():\n    assert True\n",
                "backend/tests/fixtures/secret.json": '{"a": 1}\n',
            },
            "feat(backend): add clean with fixture",
            timestamp=1700001600,
        )

        miner = GitTaskMiner(self.repo_dir)

        # Default rejects mixed_sha under mixed_stacks, while TS+JS commit is accepted
        s_all = miner.mine_tasks_with_summary(
            self.tmp_dir / "mono_all",
            config=MineConfig(max_tasks=10, min_src_lines=1, strategy="recent", auto_test_cmd=True, history_mode="commits"),
        )
        self.assertEqual(s_all.rejection_counts["mixed_stacks"], 1)
        by_sha = {m.commit_sha: t for t, m in zip(s_all.selected_tasks, s_all.selected_summaries)}
        self.assertNotIn(mixed_sha, by_sha)
        self.assertIn(ts_js_sha, by_sha)

        # Check auto_test_cmd across all 4 stacks (and conftest.py excluded from pytest target list)
        self.assertEqual(
            by_sha[py_be_sha].test_cmd,
            ["pytest", "-c", "backend/pyproject.toml", "-o", "pythonpath=backend", "-q", "backend/tests/test_api.py"],
        )
        self.assertEqual(
            (self.tmp_dir / "mono_all" / by_sha[py_be_sha].task_id / "test_cmd.txt").read_text(encoding="utf-8").strip(),
            "pytest -c backend/pyproject.toml -o pythonpath=backend -q backend/tests/test_api.py",
        )
        self.assertEqual(
            by_sha[ts_js_sha].test_cmd,
            ["npm", "--prefix", "frontend", "exec", "--", "vitest", "run", "src/app.test.tsx"],
        )
        self.assertEqual(
            by_sha[jest_sha].test_cmd,
            ["npm", "--prefix", "web_jest", "exec", "--", "jest", "src/math.test.ts"],
        )
        self.assertEqual(by_sha[go_sha].test_cmd, ["go", "test", "-v", "./pkg/auth"])
        self.assertEqual(by_sha[rust_sha].test_cmd, ["cargo", "test"])

        # include_paths + exclude_paths + languages: backend/** must reject other/backend and excluded test_support fixture
        s_be = miner.mine_tasks_with_summary(
            self.tmp_dir / "mono_be",
            config=MineConfig(
                max_tasks=10,
                min_src_lines=1,
                include_paths=("backend/**",),
                exclude_paths=("backend/tests/fixtures/**",),
                languages=("python",),
                strategy="recent",
                history_mode="commits",
            ),
        )
        be_shas = [m.commit_sha for m in s_be.selected_summaries]
        self.assertEqual(be_shas, [py_be_sha])
        self.assertNotIn(other_be_sha, be_shas)
        self.assertNotIn(excl_fixture_sha, be_shas)

        # allow_mixed_stacks=True admits mixed_sha
        s_mix = miner.mine_tasks_with_summary(
            self.tmp_dir / "mono_mix",
            config=MineConfig(max_tasks=10, min_src_lines=1, allow_mixed_stacks=True, strategy="recent", history_mode="commits"),
        )
        self.assertIn(mixed_sha, [m.commit_sha for m in s_mix.selected_summaries])

    def test_verify_worktree_oracle_fail_to_pass_timeout_unsupported_and_patch_fail(self):
        # 1. Valid FAIL_TO_PASS + Oracle Pass commit
        valid_sha = _commit_files(
            self.repo_dir,
            {
                "src/core.py": "def base_val() -> int:\n    return 42\n",
                "tests/test_core.py": (
                    "import unittest\nfrom src.core import base_val\n"
                    "class TestCore(unittest.TestCase):\n"
                    "    def test_base(self):\n        self.assertEqual(base_val(), 42)\n"
                ),
            },
            "fix(core): return 42 from base_val",
            timestamp=1700002000,
        )
        # 2. Trivial commit: base + test_patch already passes -> verify_base_passed
        _commit_files(
            self.repo_dir,
            {
                "src/core.py": "def base_val() -> int:\n    val = 42\n    return val\n",
                "tests/test_core.py": (
                    "import unittest\nfrom src.core import base_val\n"
                    "class TestCore(unittest.TestCase):\n"
                    "    def test_base(self):\n        self.assertEqual(base_val(), 42)\n"
                    "    def test_already_passes(self):\n        self.assertGreater(base_val(), 0)\n"
                ),
            },
            "refactor(core): assign local variable",
            timestamp=1700002100,
        )
        # 3. Broken oracle commit: test fails even WITH ground_truth.diff -> verify_oracle_failed
        _commit_files(
            self.repo_dir,
            {
                "src/core.py": "def base_val() -> int:\n    return 99\n",
                "tests/test_core.py": (
                    "import unittest\nfrom src.core import base_val\n"
                    "class TestCore(unittest.TestCase):\n"
                    "    def test_broken(self):\n        self.assertEqual(base_val(), 100)\n"
                ),
            },
            "fix(core): mismatched test expectation",
            timestamp=1700002200,
        )
        # 4. Hanging test commit -> verify_timeout
        _commit_files(
            self.repo_dir,
            {
                "src/core.py": "def base_val() -> int:\n    return 100\n",
                "tests/test_core.py": (
                    "import time, unittest\nfrom src.core import base_val\n"
                    "class TestCore(unittest.TestCase):\n"
                    "    def test_slow(self):\n        time.sleep(5)\n        self.assertEqual(base_val(), 100)\n"
                ),
            },
            "fix(core): slow sleeping test",
            timestamp=1700002300,
        )

        # Uncommitted sentinel file in target repo MUST remain untouched
        sentinel = self.repo_dir / "UNCOMMITTED.txt"
        sentinel.write_text("keep me", encoding="utf-8")

        out_dir = self.tmp_dir / "verified_out"
        # Passing ONLY verify_cmd (with verify=False) MUST activate effective_verify
        summary = GitTaskMiner(self.repo_dir).mine_tasks_with_summary(
            out_dir,
            config=MineConfig(
                max_tasks=5,
                min_src_lines=1,
                verify=False,
                verify_cmd=("python3", "-m", "unittest", "tests/test_core.py"),
                verify_timeout=1,
                strategy="recent",
                history_mode="commits",
            ),
        )
        self.assertEqual(len(summary.selected_tasks), 1)
        self.assertEqual(summary.selected_summaries[0].commit_sha, valid_sha)
        self.assertTrue(summary.selected_summaries[0].verified)
        self.assertEqual(summary.selected_tasks[0].test_cmd, ["python3", "-m", "unittest", "tests/test_core.py"])
        self.assertEqual(
            (out_dir / summary.selected_tasks[0].task_id / "test_cmd.txt").read_text(encoding="utf-8").strip(),
            "python3 -m unittest tests/test_core.py",
        )
        self.assertEqual(summary.rejection_counts["verify_base_passed"], 1)
        self.assertEqual(summary.rejection_counts["verify_oracle_failed"], 1)
        self.assertEqual(summary.rejection_counts["verify_timeout"], 1)
        self.assertTrue(sentinel.exists())
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "keep me")
        sentinel.unlink()
        # Confirm zero leftover temporary worktrees after valid, failed, and timed-out verifications
        wt_list = _git(self.repo_dir, "worktree", "list", "--porcelain")
        self.assertEqual(wt_list.count("worktree "), 1)

        # Unsupported stack under verify=True with no verify_cmd -> verify_no_test_cmd (non-fatal)
        _commit_files(
            self.repo_dir,
            {
                "src/calc.rb": "def add(a, b)\n  a + b\nend\n",
                "spec/calc_spec.rb": "RSpec.describe 'add' do\n  it('works') { expect(1).to eq(1) }\nend\n",
            },
            "feat(ruby): add calc helper",
            timestamp=1700002400,
        )
        s_unsup = GitTaskMiner(self.repo_dir).mine_tasks_with_summary(
            self.tmp_dir / "unsup_out",
            config=MineConfig(
                max_tasks=5,
                min_src_lines=1,
                verify=True,
                verify_timeout=2,
                languages=("ruby",),
                history_mode="commits",
            ),
        )
        self.assertEqual(len(s_unsup.selected_tasks), 0)
        self.assertEqual(s_unsup.rejection_counts["verify_no_test_cmd"], 1)

        # patch_check_failed for both test_patch apply failure and ground_truth apply failure
        from swe_ai_bench.sandbox import WorktreeSandbox

        with patch.object(WorktreeSandbox, "apply_patch", side_effect=[False]):
            s_pf1 = GitTaskMiner(self.repo_dir).mine_tasks_with_summary(
                self.tmp_dir / "pf1_out",
                config=MineConfig(
                    max_tasks=1,
                    min_src_lines=1,
                    rev_range=f"{self.base_sha}..{valid_sha}",
                    verify_cmd=("python3", "-m", "unittest", "tests/test_core.py"),
                    history_mode="commits",
                ),
            )
        self.assertEqual(s_pf1.rejection_counts["patch_check_failed"], 1)

        orig_apply = WorktreeSandbox.apply_patch
        call_n = {"n": 0}

        def _fail_second_apply(sb_self, patch_path):
            call_n["n"] += 1
            if call_n["n"] == 1:
                return orig_apply(sb_self, patch_path)
            return False

        with patch.object(WorktreeSandbox, "apply_patch", autospec=True, side_effect=_fail_second_apply):
            s_pf2 = GitTaskMiner(self.repo_dir).mine_tasks_with_summary(
                self.tmp_dir / "pf2_out",
                config=MineConfig(
                    max_tasks=1,
                    min_src_lines=1,
                    rev_range=f"{self.base_sha}..{valid_sha}",
                    verify_cmd=("python3", "-m", "unittest", "tests/test_core.py"),
                    history_mode="commits",
                ),
            )
        self.assertEqual(s_pf2.rejection_counts["patch_check_failed"], 1)

    def test_dry_run_idempotent_remining_and_overwrite_preserves_manual_tasks(self):
        sha1 = _commit_files(
            self.repo_dir,
            {
                "src/a.py": "def a() -> int:\n    return 1\n",
                "tests/test_a.py": "def test_a():\n    assert True\n",
            },
            "feat(a): add module a",
            timestamp=1700001000,
        )
        sha2 = _commit_files(
            self.repo_dir,
            {
                "src/b.py": "def b() -> int:\n    return 2\n",
                "tests/test_b.py": "def test_b():\n    assert True\n",
            },
            "feat(b): add module b",
            timestamp=1700002000,
        )

        miner = GitTaskMiner(self.repo_dir)
        # 1. --dry-run creates zero directories/files and sets None patch paths
        dry_dir = self.tmp_dir / "never_created"
        s_dry = miner.mine_tasks_with_summary(
            dry_dir,
            config=MineConfig(max_tasks=5, min_src_lines=1, dry_run=True, overwrite=True, strategy="recent"),
        )
        self.assertFalse(dry_dir.exists())
        self.assertEqual(len(s_dry.selected_tasks), 2)
        for t in s_dry.selected_tasks:
            self.assertIsNone(t.test_patch_path)
            self.assertIsNone(t.ground_truth_patch_path)

        # 2. Populate output dir with a manual folder (TASK-002-custom-manual), a v1.1 mined folder without commit_sha (TASK-001-<sha1>), and a curated prompt
        out_dir = self.tmp_dir / "idempotent_out"
        t1_dir = out_dir / f"TASK-001-{sha1[:7]}"
        t1_dir.mkdir(parents=True)
        (t1_dir / "prompt.md").write_text("CURATED PROMPT DO NOT CLOBBER\n", encoding="utf-8")
        (t1_dir / "base_commit.txt").write_text(f"{self.base_sha}\n", encoding="utf-8")

        manual_dir = out_dir / "TASK-002-custom-manual"
        manual_dir.mkdir(parents=True)
        (manual_dir / "prompt.md").write_text("MANUAL TASK\n", encoding="utf-8")

        # Re-mine without overwrite: sha1 skipped via dir suffix, sha2 gets TASK-003-<sha2>
        s_inc = miner.mine_tasks_with_summary(
            out_dir,
            config=MineConfig(max_tasks=5, min_src_lines=1, strategy="recent"),
        )
        self.assertEqual(s_inc.rejection_counts["already_mined"], 1)
        self.assertEqual([t.task_id for t in s_inc.selected_tasks], [f"TASK-003-{sha2[:7]}"])
        self.assertEqual((t1_dir / "prompt.md").read_text(encoding="utf-8"), "CURATED PROMPT DO NOT CLOBBER\n")
        self.assertTrue(manual_dir.exists())

        # --dry-run --overwrite on populated dir performs zero deletions
        s_dry_ow = miner.mine_tasks_with_summary(
            out_dir,
            config=MineConfig(max_tasks=5, min_src_lines=1, dry_run=True, overwrite=True, strategy="recent"),
        )
        self.assertEqual(len(s_dry_ow.selected_tasks), 2)
        self.assertTrue(t1_dir.exists())
        self.assertTrue((out_dir / f"TASK-003-{sha2[:7]}").exists())
        self.assertEqual((t1_dir / "prompt.md").read_text(encoding="utf-8"), "CURATED PROMPT DO NOT CLOBBER\n")

        # --overwrite (without dry_run) rewrites cleanly starting at TASK-001 without duplicate SHA dirs while preserving TASK-002-custom-manual
        s_ow = miner.mine_tasks_with_summary(
            out_dir,
            config=MineConfig(max_tasks=5, min_src_lines=1, overwrite=True, strategy="recent"),
        )
        self.assertEqual([t.task_id for t in s_ow.selected_tasks], [f"TASK-001-{sha2[:7]}", f"TASK-002-{sha1[:7]}"])
        self.assertFalse((out_dir / f"TASK-003-{sha2[:7]}").exists())
        self.assertFalse(t1_dir.exists())
        self.assertTrue(manual_dir.exists())
        self.assertEqual((manual_dir / "prompt.md").read_text(encoding="utf-8"), "MANUAL TASK\n")

    def test_regression_binary_literal_ast_errors_multilang_interfaces_and_infer_cmd_branches(self):
        from swe_ai_bench.miner import _extract_expected_interfaces, _infer_test_cmd

        # 1. Source commit mentioning 'Binary files ' literal in Python code must NOT falsely fail Gate 10
        lit_sha = _commit_files(
            self.repo_dir,
            {
                "src/diff_check.py": (
                    "class DiffInspector(object):\n"
                    "    pass\n\n"
                    "def is_binary_text(s: str) -> bool:\n"
                    "    return 'Binary files ' in s or 'GIT binary patch' in s\n"
                ),
                "tests/test_diff_check.py": (
                    "import unittest\n"
                    "from src.diff_check import DiffInspector, is_binary_text\n"
                    "class TestDiffCheck(unittest.TestCase):\n"
                    "    def test_lit(self):\n"
                    "        self.assertIsNotNone(DiffInspector())\n"
                    "        self.assertTrue(is_binary_text('Binary files x differ'))\n"
                ),
            },
            "feat: inspect diff strings",
            timestamp=1700003000,
        )
        s_lit = GitTaskMiner(self.repo_dir).mine_tasks_with_summary(
            self.tmp_dir / "lit_out",
            config=MineConfig(
                max_tasks=5,
                min_src_lines=1,
                rev_range=f"{self.base_sha}..{lit_sha}",
                auto_test_cmd=True,
                strategy="recent",
                history_mode="commits",
            ),
        )
        self.assertEqual(len(s_lit.selected_tasks), 1)
        self.assertEqual(s_lit.rejection_counts["binary_or_empty_diff"], 0)
        # Python class Name(bases) extracted & Python unittest auto-detected when no pytest config exists
        self.assertIn("class DiffInspector(object)", s_lit.selected_tasks[0].prompt)
        self.assertEqual(
            s_lit.selected_tasks[0].test_cmd,
            ["python3", "-m", "unittest", "-v", "tests/test_diff_check.py"],
        )

        # 2. Non-UTF-8 Latin-1 file, SyntaxError, and SubprocessError in _extract_expected_interfaces recover cleanly
        latin1_sha = _commit_files(
            self.repo_dir,
            {
                "src/latin.py": b"# -*- coding: latin-1 -*-\ndef caf\xe9() -> int:\n    return 1\n",
                "src/broken_syntax.py": "def broken(:\n",
                "tests/test_latin.py": "def test_latin():\n    assert True\n",
            },
            "feat: add legacy files",
            timestamp=1700003100,
        )
        s_lat = GitTaskMiner(self.repo_dir).mine_tasks_with_summary(
            self.tmp_dir / "latin_out",
            config=MineConfig(max_tasks=5, min_src_lines=1, rev_range=f"{lit_sha}..{latin1_sha}", history_mode="commits"),
        )
        self.assertEqual(len(s_lat.selected_tasks), 1)

        with patch("swe_ai_bench.miner._git_show_file", side_effect=subprocess.SubprocessError("git show boom")):
            res_err = _extract_expected_interfaces(
                repo_path=self.repo_dir,
                parent_sha=self.base_sha,
                commit_sha=lit_sha,
                src_files=["src/diff_check.py"],
                src_diff="",
                test_code_diff="+is_binary_text('x')\n",
                commit_text="feat: inspect diff",
                git_env=_clean_git_env(),
            )
        self.assertEqual(res_err, [])

        # 3. Go / Rust / Java non-Python interface extraction (no Java constant value leak)
        multi_diff = (
            "diff --git a/pkg/a.go b/pkg/a.go\n"
            "+++ b/pkg/a.go\n"
            "@@ -0,0 +1,2 @@\n"
            "+func VerifyToken(tok string) bool {\n"
            "+    return tok != \"\"\n"
            "diff --git a/crates/lib.rs b/crates/lib.rs\n"
            "+++ b/crates/lib.rs\n"
            "@@ -0,0 +1,2 @@\n"
            "+pub async fn compute_score(v: i32) -> i32 {\n"
            "+    v * 2\n"
            "diff --git a/src/OrderService.java b/src/OrderService.java\n"
            "+++ b/src/OrderService.java\n"
            "@@ -0,0 +1,3 @@\n"
            "+public final class OrderService {\n"
            "+public static final int MAX_ITEMS = 999;\n"
            "+public int countItems(int n) {\n"
        )
        test_diff_multi = "+VerifyToken compute_score OrderService MAX_ITEMS countItems\n"
        sigs = _extract_expected_interfaces(
            repo_path=self.repo_dir,
            parent_sha=self.base_sha,
            commit_sha=lit_sha,
            src_files=["pkg/a.go", "crates/lib.rs", "src/OrderService.java"],
            src_diff=multi_diff,
            test_code_diff=test_diff_multi,
            commit_text="feat: add services",
            git_env=_clean_git_env(),
        )
        self.assertIn("func VerifyToken(tok string) bool", sigs)
        self.assertIn("pub async fn compute_score(v: i32) -> i32", sigs)
        self.assertIn("public final class OrderService", sigs)
        self.assertIn("public int countItems(int n)", sigs)
        self.assertFalse(any("999" in s for s in sigs))

        # 4. _infer_test_cmd deleted test exclusion + root JS/TS vitest, jest, and npm test fallback
        git_env = _clean_git_env()
        # Deleted test file excluded
        del_cmd = _infer_test_cmd(
            self.repo_dir,
            lit_sha,
            ["tests/test_deleted.py", "tests/test_diff_check.py"],
            {"tests/test_deleted.py": "D", "tests/test_diff_check.py": "A"},
            git_env,
        )
        self.assertEqual(del_cmd, ["python3", "-m", "unittest", "-v", "tests/test_diff_check.py"])

        # Root JS/TS vitest -> npx vitest run; jest -> npx jest; fallback -> npm test
        for pkg_json, expected_cmd in (
            (json.dumps({"devDependencies": {"vitest": "^2.0.0"}}), ["npx", "vitest", "run", "src/a.test.ts"]),
            (json.dumps({"devDependencies": {"jest": "^29.0.0"}}), ["npx", "jest", "src/a.test.ts"]),
            (json.dumps({"scripts": {"test": "node --test"}}), ["npm", "test"]),
        ):
            sha_js = _commit_files(
                self.repo_dir,
                {"package.json": pkg_json, "src/a.test.ts": "test('x', () => {});\n"},
                "chore: root js pkg",
            )
            got = _infer_test_cmd(self.repo_dir, sha_js, ["src/a.test.ts"], {"src/a.test.ts": "A"}, git_env)
            self.assertEqual(got, expected_cmd)

    def test_a2_go_verbose_merge_dedup_and_zero_body_sparse(self) -> None:
        # 1. 2-commit PR (code+tests commit followed by docs commit) merged via --no-ff:
        #    merge_sha's second parent is the docs commit (not branch_sha), so seen_diff_fingerprints
        #    must deduplicate merge_sha against branch_sha.
        _git(self.repo_dir, "checkout", "-b", "feat/go-pr")
        long_subject = (
            "fix(cli): wire query session flag, health check flag, confirm flag, and drop unused buffer"
        )
        self.assertGreaterEqual(len(long_subject), 80)
        branch_sha = _commit_files(
            self.repo_dir,
            {
                "pkg/cli/flags.go": "package cli\nfunc ParseFlag(v string) bool { return v != \"\" }\n",
                "pkg/cli/flags_test.go": (
                    "package cli\nimport \"testing\"\n"
                    "func TestParseFlag(t *testing.T) { if !ParseFlag(\"x\") { t.Fatal(\"bad\") } }\n"
                ),
            },
            long_subject,
            timestamp=1700009000,
        )
        _commit_files(
            self.repo_dir,
            {"docs/pr_note.md": "# PR note\n"},
            "docs: record PR note",
            timestamp=1700009010,
        )
        _git(self.repo_dir, "checkout", "main")
        _git(
            self.repo_dir,
            "merge",
            "--no-ff",
            "feat/go-pr",
            "-m",
            "Merge pull request #99 from org/feat/go-pr",
        )
        merge_sha = _git(self.repo_dir, "rev-parse", "HEAD")
        self.assertNotEqual(branch_sha, merge_sha)

        out_dir = self.tmp_dir / "a2_mine_out"
        summary = GitTaskMiner(self.repo_dir).mine_tasks_with_summary(
            out_dir,
            config=MineConfig(
                max_tasks=10,
                min_src_lines=1,
                rev_range=f"{self.base_sha}..{merge_sha}",
                history_mode="auto",
                auto_test_cmd=True,
            ),
        )
        go_items = [
            (t, m)
            for t, m in zip(summary.selected_tasks, summary.selected_summaries)
            if m.commit_sha in (branch_sha, merge_sha)
        ]
        # Must NOT duplicate the PR merge commit alongside the branch commit
        self.assertEqual(len(go_items), 1)
        go_task, go_meta = go_items[0]
        self.assertEqual(go_task.test_cmd, ["go", "test", "-v", "./pkg/cli"])
        # Zero-body commit flagged sparse_commit_message even when subject >= 80 chars
        self.assertIn("sparse_commit_message", go_meta.warnings)

        # 2. Single-commit PR merged via --no-ff: incremental 2nd mine-tasks run into the same
        #    output_dir (overwrite=False) must NOT re-mine the already-mined PR via its merge commit.
        _git(self.repo_dir, "checkout", "-b", "feat/go-pr2")
        branch2_sha = _commit_files(
            self.repo_dir,
            {
                "pkg/net/dial.go": "package net\nfunc Dial(h string) bool { return h != \"\" }\n",
                "pkg/net/dial_test.go": (
                    "package net\nimport \"testing\"\n"
                    "func TestDial(t *testing.T) { if !Dial(\"localhost\") { t.Fatal(\"bad\") } }\n"
                ),
            },
            "feat(net): add dial helper\n\nAdds Dial helper for target connectivity checks.",
            timestamp=1700009100,
        )
        _git(self.repo_dir, "checkout", "main")
        _git(
            self.repo_dir,
            "merge",
            "--no-ff",
            "feat/go-pr2",
            "-m",
            "Merge pull request #100 from org/feat/go-pr2",
        )
        merge2_sha = _git(self.repo_dir, "rev-parse", "HEAD")

        inc_dir = self.tmp_dir / "a2_inc_out"
        s1 = GitTaskMiner(self.repo_dir).mine_tasks_with_summary(
            inc_dir,
            config=MineConfig(
                max_tasks=10,
                min_src_lines=1,
                rev_range=f"{merge_sha}..{merge2_sha}",
                history_mode="auto",
                auto_test_cmd=True,
            ),
        )
        self.assertEqual([m.commit_sha for m in s1.selected_summaries], [branch2_sha])
        s2 = GitTaskMiner(self.repo_dir).mine_tasks_with_summary(
            inc_dir,
            config=MineConfig(
                max_tasks=10,
                min_src_lines=1,
                rev_range=f"{merge_sha}..{merge2_sha}",
                history_mode="auto",
                auto_test_cmd=True,
            ),
        )
        self.assertEqual(s2.selected_tasks, [])


if __name__ == "__main__":
    unittest.main()
