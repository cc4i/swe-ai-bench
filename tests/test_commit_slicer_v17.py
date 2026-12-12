"""TDD test suite for v1.7.0 Hybrid Hunk-Indexed CommitSlicer and shortfall integration."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from swe_ai_bench.miner import GitTaskMiner, MineConfig, _scan_existing_tasks
from swe_ai_bench.models import MatrixEntry
from swe_ai_bench.sandbox import _clean_git_env
from swe_ai_bench.slicer import (
    CommitSlicer,
    SliceConfig,
    _extract_slice_plan_json,
    validate_slice_config,
    write_verified_slices,
)


def _init_repo(repo_dir: Path) -> str:
    repo_dir.mkdir(parents=True, exist_ok=True)
    git_env = _clean_git_env()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, env=git_env, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, env=git_env, check=True)
    subprocess.run(["git", "config", "user.name", "Test Bot"], cwd=repo_dir, env=git_env, check=True)
    (repo_dir / "src").mkdir(parents=True, exist_ok=True)
    (repo_dir / "tests").mkdir(parents=True, exist_ok=True)
    (repo_dir / "src" / "__init__.py").write_text("", encoding="utf-8")
    (repo_dir / "tests" / "__init__.py").write_text("", encoding="utf-8")
    (repo_dir / "src" / "math_ops.py").write_text(
        "def add_base(a: int, b: int) -> int:\n"
        "    return a + b\n"
        "\n\n\n\n\n\n\n\n\n\n"
        "def mul_base(a: int, b: int) -> int:\n"
        "    return a * b\n",
        encoding="utf-8",
    )
    (repo_dir / "tests" / "test_math_ops.py").write_text(
        "import unittest\n"
        "from src.math_ops import add_base, mul_base\n\n"
        "class TestMathOps(unittest.TestCase):\n"
        "    def test_base(self):\n"
        "        self.assertEqual(add_base(1, 2), 3)\n"
        "        self.assertEqual(mul_base(2, 3), 6)\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=repo_dir, env=git_env, check=True)
    subprocess.run(["git", "commit", "-m", "Initial math ops base"], cwd=repo_dir, env=git_env, check=True, capture_output=True)
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo_dir, env=git_env, check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit_files(repo_dir: Path, files: dict[str, str], message: str, timestamp: int = 1700001000) -> str:
    git_env = _clean_git_env()
    git_env["GIT_AUTHOR_DATE"] = f"{timestamp} +0000"
    git_env["GIT_COMMITTER_DATE"] = f"{timestamp} +0000"
    for rel, content in files.items():
        fp = repo_dir / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo_dir, env=git_env, check=True)
    subprocess.run(["git", "commit", "-m", message], cwd=repo_dir, env=git_env, check=True, capture_output=True)
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo_dir, env=git_env, check=True, capture_output=True, text=True
    ).stdout.strip()


def _valid_slice_prompt(title: str, contract_symbol: str, contract_line: str) -> str:
    return (
        f"# {title}\n\n"
        "## Problem Context\n"
        "Extend the math utilities module with deterministic validation and documented edge handling.\n\n"
        "## Requirements\n"
        f"- Implement the requested public helper behavior cleanly via `{contract_symbol}` without regressions.\n\n"
        "## Public API & CLI Contracts\n"
        f"- `{contract_line}`\n\n"
        "## Edge Cases\n"
        "- Handle zero, negative, and boundary inputs cleanly without raising unexpected exceptions.\n\n"
        "## Acceptance Criteria\n"
        "- Existing base behavior passes alongside the new contract checks with zero regressions.\n\n"
        "## Target Scope\n"
        "- Focus strictly on the `src/` production module and preserve existing exports.\n"
    )


class TestCommitSlicerV17(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="swe_v17_slicer_"))
        self.repo_dir = self.tmp_dir / "repo"
        self.root_sha = _init_repo(self.repo_dir)
        # Multi-concern commit mixing two independent features inside shared + new files:
        # 1) src/math_ops.py adds sub_ops (top hunk/lines) + div_safe (bottom hunk/new file)
        # 2) src/discount.py (new file A) + tests/test_discount.py (new file A)
        self.multi_sha = _commit_files(
            self.repo_dir,
            {
                "src/math_ops.py": (
                    "def add_base(a: int, b: int) -> int:\n"
                    "    return a + b\n"
                    "def clamp_pos(v: int) -> int:\n"
                    "    return v if v > 0 else 0\n"
                    "def double_val(v: int) -> int:\n"
                    "    return v * 2\n"
                    "def triple_val(v: int) -> int:\n"
                    "    return v * 3\n"
                    "def quad_val(v: int) -> int:\n"
                    "    return v * 4\n"
                    "\n\n\n\n\n\n\n\n\n\n"
                    "def mul_base(a: int, b: int) -> int:\n"
                    "    return a * b\n"
                    "def sq_val(v: int) -> int:\n"
                    "    return v * v\n"
                ),
                "src/discount.py": (
                    "def calc_tier_rate(amount: int) -> int:\n"
                    "    if amount >= 100:\n"
                    "        return 15\n"
                    "    if amount >= 50:\n"
                    "        return 10\n"
                    "    return 0\n"
                ),
                "tests/test_math_ops.py": (
                    "import unittest\n"
                    "from src.math_ops import add_base, mul_base\n"
                    "from src.math_ops import clamp_pos\n"
                    "from src.math_ops import sq_val\n\n"
                    "class TestMathOps(unittest.TestCase):\n"
                    "    def test_base(self):\n"
                    "        self.assertEqual(add_base(1, 2), 3)\n"
                    "        self.assertEqual(mul_base(2, 3), 6)\n"
                    "    def test_clamp(self):\n"
                    "        self.assertEqual(clamp_pos(-5), 0)\n"
                    "    def test_sq(self):\n"
                    "        self.assertEqual(sq_val(4), 16)\n"
                ),
                "tests/test_discount.py": (
                    "import unittest\n"
                    "from src.discount import calc_tier_rate\n\n"
                    "class TestDiscount(unittest.TestCase):\n"
                    "    def test_rate(self):\n"
                    "        self.assertEqual(calc_tier_rate(120), 15)\n"
                    "        self.assertEqual(calc_tier_rate(10), 0)\n"
                ),
            },
            "feat: multi-concern math helpers and tier discount rate",
            timestamp=1700001500,
        )

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_index_commit_hunks_and_rejects_root_or_no_test_commits(self) -> None:
        slicer = CommitSlicer(self.repo_dir)
        base_sha, src_hunks, test_hunks = slicer.index_commit_hunks(self.multi_sha)
        self.assertEqual(base_sha, self.root_sha)
        self.assertEqual([h.hunk_id for h in src_hunks], [f"H{i}" for i in range(1, len(src_hunks) + 1)])
        self.assertEqual([h.hunk_id for h in test_hunks], [f"T{i}" for i in range(1, len(test_hunks) + 1)])
        self.assertTrue(any(h.file_path == "src/discount.py" for h in src_hunks))
        self.assertTrue(any(h.file_path == "tests/test_discount.py" for h in test_hunks))
        self.assertTrue(all(h.changed_lines for h in src_hunks))

        # Root commit rejected
        with self.assertRaises(ValueError):
            slicer.index_commit_hunks(self.root_sha)

        # Source-only commit rejected (no test code)
        no_test_sha = _commit_files(self.repo_dir, {"src/only.py": "X = 1\n" * 6}, "feat: no test")
        with self.assertRaises(ValueError):
            slicer.index_commit_hunks(no_test_sha)

    def test_extract_slice_plan_json_direct_envelope_and_transcript_fallback(self) -> None:
        sample = {"slices": [{"slice_id": "s1"}]}
        # 1. Direct JSON object
        self.assertEqual(_extract_slice_plan_json(json.dumps(sample)), sample)
        # 2. Markdown ```json fenced object
        self.assertEqual(_extract_slice_plan_json(f"```json\n{json.dumps(sample)}\n```"), sample)
        # 3. Dict-valued "result" envelope
        self.assertEqual(_extract_slice_plan_json(json.dumps({"result": sample})), sample)
        # 4. Text-valued transcript / Claude stream-json fallback via refiner.extract_synthesized_markdown
        stream = json.dumps({"type": "result", "subtype": "success", "result": f"```json\n{json.dumps(sample)}\n```"})
        self.assertEqual(_extract_slice_plan_json(stream), sample)

    def test_slicer_line_subset_partial_hunk_new_file_retry_and_isolation(self) -> None:
        slicer = CommitSlicer(self.repo_dir)
        _base_sha, src_hunks, test_hunks = slicer.index_commit_hunks(self.multi_sha)
        h_discount = next(h for h in src_hunks if h.file_path == "src/discount.py")
        t_discount = next(h for h in test_hunks if h.file_path == "tests/test_discount.py")
        # Shared file test hunk has BOTH test_clamp and test_sq in one hunk!
        h_math_top = next(h for h in src_hunks if h.file_path == "src/math_ops.py" and any("clamp_pos" in ln for _, _, ln in h.changed_lines))
        t_math = next(h for h in test_hunks if h.file_path == "tests/test_math_ops.py")
        clamp_test_indices = [idx for idx, op, txt in t_math.changed_lines if op == "+" and "clamp" in txt]
        clamp_src_indices = [idx for idx, op, txt in h_math_top.changed_lines if op == "+" and ("clamp_pos" in txt or "return v if v > 0" in txt)]
        self.assertTrue(clamp_test_indices)
        self.assertTrue(clamp_src_indices)

        captured_calls: list[dict[str, object]] = []
        plan_bad_prompt = {
            "slices": [
                {
                    "slice_id": "tier-discount",
                    "title": "Add calc_tier_rate tier pricing helper",
                    "category": "feature",
                    "target_difficulty": "Easy",
                    "src_selections": [{"hunk_id": h_discount.hunk_id, "line_indices": None}],
                    "test_selections": [{"hunk_id": t_discount.hunk_id, "line_indices": None}],
                    # Attempt 1 intentionally leaks test filename to trigger gate + retry feedback
                    "prompt_md": _valid_slice_prompt(
                        "Add calc_tier_rate", "calc_tier_rate", "def calc_tier_rate(amount: int) -> int"
                    )
                    + "\nCheck test_discount.py for details.\n",
                }
            ]
        }
        plan_good = {
            "slices": [
                {
                    "slice_id": "tier-discount",
                    "title": "Add calc_tier_rate tier pricing helper",
                    "category": "feature",
                    "target_difficulty": "Easy",
                    "src_selections": [{"hunk_id": h_discount.hunk_id, "line_indices": None}],
                    "test_selections": [{"hunk_id": t_discount.hunk_id, "line_indices": None}],
                    "prompt_md": _valid_slice_prompt(
                        "Add calc_tier_rate", "calc_tier_rate", "def calc_tier_rate(amount: int) -> int"
                    ),
                },
                {
                    "slice_id": "clamp-pos",
                    "title": "Add clamp_pos helper to math_ops",
                    "category": "feature",
                    "target_difficulty": "Easy",
                    "src_selections": [{"hunk_id": h_math_top.hunk_id, "line_indices": clamp_src_indices}],
                    "test_selections": [{"hunk_id": t_math.hunk_id, "line_indices": clamp_test_indices}],
                    "prompt_md": _valid_slice_prompt(
                        "Add clamp_pos", "clamp_pos", "def clamp_pos(v: int) -> int"
                    ),
                },
            ]
        }

        class _FakeAdapter:
            def execute(
                self,
                worktree_path: Path,
                prompt: str,
                model: str,
                timeout_seconds: int = 180,
                extra_env: dict[str, str] | None = None,
                **kwargs: object,
            ) -> dict[str, object]:
                captured_calls.append(
                    {
                        "worktree_path": worktree_path,
                        "prompt": prompt,
                        "extra_env": dict(extra_env or {}),
                        "kwargs": dict(kwargs),
                    }
                )
                payload = plan_bad_prompt if len(captured_calls) == 1 else plan_good
                return {
                    "stdout": json.dumps(payload),
                    "stderr": "",
                    "tool_exit_code": 0,
                    "timed_out": False,
                    "transcript_path": None,
                }

        out_dir = self.tmp_dir / "slice_out"
        with patch("swe_ai_bench.slicer.create_adapter", return_value=_FakeAdapter()):
            summary = slicer.slice_commit(
                self.multi_sha,
                out_dir,
                SliceConfig(
                    tool="antigravity",
                    model="gemini-4-neon-high",
                    max_attempts=2,
                    max_slices_per_commit=2,
                    min_src_lines=2,
                ),
            )

        self.assertEqual(len(captured_calls), 2)
        # Attempt 1 isolation verification: empty tmp dir (not repo_dir), full isolation & empty mcp config
        first_call = captured_calls[0]
        self.assertNotEqual(first_call["worktree_path"], self.repo_dir)
        self.assertFalse((Path(str(first_call["worktree_path"])) / ".git").exists())
        kw = first_call["kwargs"]
        assert isinstance(kw, dict)
        self.assertTrue(kw.get("isolate_global_config"))
        self.assertEqual(kw.get("sandbox_isolation"), "full")
        self.assertIsNotNone(kw.get("mcp_config_path"))
        # Attempt 2 prompt received leak feedback from attempt 1
        self.assertIn("leakage:test_file", str(captured_calls[1]["prompt"]))

        self.assertEqual(len(summary.slices), 2)
        self.assertEqual(summary.slices[0].task_origin if hasattr(summary.slices[0], "task_origin") else "sliced_commit", "sliced_commit")
        self.assertIn("new file mode", summary.slices[0].src_diff)
        self.assertIn("clamp_pos", summary.slices[1].src_diff)
        self.assertNotIn("double_val", summary.slices[1].src_diff)
        self.assertNotIn("test_sq", summary.slices[1].test_diff)

        # slice_commit(out_dir) already wrote TASK-001..-s1 and TASK-002..-s2;
        # calling write_verified_slices(..., overwrite=False) appends TASK-003/004 sequentially.
        self.assertTrue((out_dir / f"TASK-001-{self.multi_sha[:7]}-s1" / "meta.json").is_file())
        written = write_verified_slices(out_dir, summary.slices, overwrite=False)
        self.assertEqual([t.task_id for t in written], [f"TASK-003-{self.multi_sha[:7]}-s1", f"TASK-004-{self.multi_sha[:7]}-s2"])
        self.assertEqual(written[0].task_origin, "sliced_commit")
        self.assertEqual(written[0].parent_commit, self.multi_sha)
        meta1 = json.loads((out_dir / written[0].task_id / "meta.json").read_text(encoding="utf-8"))
        self.assertEqual(meta1["commit_sha"], self.multi_sha)
        self.assertEqual(meta1["parent_commit"], self.multi_sha)
        self.assertEqual(meta1["prompt_source"], "sliced")
        self.assertEqual(meta1["slicer_model"], "antigravity:gemini-4-neon-high")
        self.assertTrue(meta1["verified"])
        self.assertEqual(len(meta1), 20)

        existing_shas, existing_dirs, max_idx = _scan_existing_tasks(out_dir)
        self.assertIn(self.multi_sha[:7].lower(), existing_shas)
        self.assertEqual(max_idx, 4)
        self.assertEqual(len(existing_dirs[self.multi_sha[:7].lower()]), 4)

        written_ow = write_verified_slices(out_dir, summary.slices[:1], overwrite=True)
        self.assertEqual([t.task_id for t in written_ow], [f"TASK-001-{self.multi_sha[:7]}-s1"])
        self.assertFalse((out_dir / f"TASK-002-{self.multi_sha[:7]}-s2").exists())
        self.assertFalse((out_dir / f"TASK-003-{self.multi_sha[:7]}-s1").exists())

    def test_slicer_rejects_bad_paths_bad_hunks_and_hard_tier_when_restricted(self) -> None:
        slicer = CommitSlicer(self.repo_dir)
        _base_sha, src_hunks, test_hunks = slicer.index_commit_hunks(self.multi_sha)
        h_discount = next(h for h in src_hunks if h.file_path == "src/discount.py")
        t_discount = next(h for h in test_hunks if h.file_path == "tests/test_discount.py")

        bad_payload = {
            "slices": [
                {
                    "slice_id": "bad-hunk",
                    "title": "Unknown hunk id",
                    "category": "feature",
                    "target_difficulty": "Easy",
                    "src_selections": [{"hunk_id": "H999", "line_indices": None}],
                    "test_selections": [{"hunk_id": t_discount.hunk_id, "line_indices": None}],
                    "prompt_md": _valid_slice_prompt("Bad hunk", "calc_tier_rate", "def calc_tier_rate(amount: int) -> int"),
                },
                {
                    "slice_id": "dup-hunk",
                    "title": "Duplicate line indices",
                    "category": "feature",
                    "target_difficulty": "Easy",
                    "src_selections": [{"hunk_id": h_discount.hunk_id, "line_indices": [1, 1]}],
                    "test_selections": [{"hunk_id": t_discount.hunk_id, "line_indices": None}],
                    "prompt_md": _valid_slice_prompt("Dup line", "calc_tier_rate", "def calc_tier_rate(amount: int) -> int"),
                },
            ]
        }

        class _BadAdapter:
            def execute(self, **_kwargs: object) -> dict[str, object]:
                return {"stdout": json.dumps(bad_payload), "stderr": "", "tool_exit_code": 0, "timed_out": False}

        with patch("swe_ai_bench.slicer.create_adapter", return_value=_BadAdapter()):
            summary = slicer.slice_commit(
                self.multi_sha,
                None,
                SliceConfig(max_attempts=1, min_src_lines=1, dry_run=False),
            )
        self.assertEqual(summary.slices, [])
        self.assertEqual(summary.rejected_reasons.get("unknown_hunk_id"), 1)
        self.assertEqual(summary.rejected_reasons.get("duplicate_line_index"), 1)

        # Reject path traversal and fabricated-line subset violations at security boundaries
        from collections import Counter
        from swe_ai_bench.slicer import _is_multiset_subset, _is_safe_commit_rel_path

        allowed = {"src/discount.py"}
        self.assertFalse(_is_safe_commit_rel_path("../secret.py", allowed))
        self.assertFalse(_is_safe_commit_rel_path("/etc/passwd", allowed))
        self.assertFalse(_is_safe_commit_rel_path("src/other.py", allowed))
        self.assertTrue(_is_safe_commit_rel_path("src/discount.py", allowed))
        self.assertFalse(
            _is_multiset_subset(
                {"src/discount.py": Counter({("+", "fabricated = 1"): 1})},
                {"src/discount.py": Counter({("+", "real = 1"): 1})},
            )
        )

        # Reject a slice that grades "Hard" when only Easy/Medium target_difficulties are requested
        hard_repo = self.tmp_dir / "hard_slice_repo"
        _init_repo(hard_repo)
        hard_commit = _commit_files(
            hard_repo,
            {
                "src/m1.py": "\n".join(f"V1_{i} = {i}" for i in range(65)) + "\n",
                "src/m2.py": "\n".join(f"V2_{i} = {i}" for i in range(65)) + "\n",
                "tests/test_hard_sl.py": "from src.m1 import V1_0\ndef test_v(): assert V1_0 == 0\n",
            },
            "feat: oversized single concern",
        )
        h_slicer = CommitSlicer(hard_repo)
        _, h_src, h_tst = h_slicer.index_commit_hunks(hard_commit)

        class _HardAdapter:
            def execute(self, **_kwargs: object) -> dict[str, object]:
                return {
                    "stdout": json.dumps(
                        {
                            "slices": [
                                {
                                    "slice_id": "too-big",
                                    "title": "Large slice still grading Hard",
                                    "category": "feature",
                                    "target_difficulty": "Medium",
                                    "src_selections": [{"hunk_id": h.hunk_id, "line_indices": None} for h in h_src],
                                    "test_selections": [{"hunk_id": t.hunk_id, "line_indices": None} for t in h_tst],
                                    "prompt_md": _valid_slice_prompt("Hard slice", "V1_0", "V1_0 = 0"),
                                }
                            ]
                        }
                    ),
                    "stderr": "",
                    "tool_exit_code": 0,
                    "timed_out": False,
                }

        with patch("swe_ai_bench.slicer.create_adapter", return_value=_HardAdapter()):
            hard_res = h_slicer.slice_commit(
                hard_commit,
                None,
                SliceConfig(max_attempts=1, target_difficulties=("Easy", "Medium")),
            )
        self.assertEqual(hard_res.slices, [])
        self.assertEqual(hard_res.rejected_reasons.get("tier_mismatch"), 1)

        # dry_run=True validates config/commit without ever executing the adapter
        with patch("swe_ai_bench.slicer.create_adapter", return_value=_BadAdapter()) as mock_dry:
            dry_summary = slicer.slice_commit(
                self.multi_sha,
                self.tmp_dir / "never_created_slice_dir",
                SliceConfig(dry_run=True),
            )
        mock_dry.return_value  # adapter validated upfront
        self.assertEqual(dry_summary.slices, [])
        self.assertFalse((self.tmp_dir / "never_created_slice_dir").exists())
        with patch.object(_BadAdapter, "execute") as mock_exec, patch(
            "swe_ai_bench.slicer.create_adapter", return_value=_BadAdapter()
        ):
            dry_summary2 = slicer.slice_commit(
                self.multi_sha,
                None,
                SliceConfig(dry_run=True),
            )
        mock_exec.assert_not_called()
        self.assertEqual(dry_summary2.slices, [])

        with self.assertRaises(ValueError):
            validate_slice_config(SliceConfig(max_attempts=0), self.repo_dir)
        with self.assertRaises(ValueError):
            validate_slice_config(SliceConfig(tool="bad-tool-xyz"), self.repo_dir)

    def test_mine_tasks_shortfall_slicing_and_no_slice_opt_out_and_missing_cli_warning(self) -> None:
        # Build repo with 1 direct Medium, 1 direct Hard, and 1 oversized (280-line) multi-concern parent commit
        repo2 = self.tmp_dir / "repo_shortfall"
        _init_repo(repo2)
        # Direct Medium (~60 lines) with real FAIL_TO_PASS test
        _commit_files(
            repo2,
            {
                "src/med_direct.py": "\n".join(f"MED_{i} = {i}" for i in range(60)) + "\n",
                "tests/test_med_direct.py": (
                    "import unittest\nfrom src.med_direct import MED_0\n"
                    "class TestMed(unittest.TestCase):\n"
                    "    def test_med(self):\n        self.assertEqual(MED_0, 0)\n"
                ),
            },
            "feat: medium direct helper\n\nImplements 60-line medium helper.",
            timestamp=1700002000,
        )
        # Direct Hard (150 lines) with real FAIL_TO_PASS test
        _commit_files(
            repo2,
            {
                "src/hard_direct.py": "\n".join(f"HARD_{i} = {i}" for i in range(150)) + "\n",
                "tests/test_hard_direct.py": (
                    "import unittest\nfrom src.hard_direct import HARD_0\n"
                    "class TestHard(unittest.TestCase):\n"
                    "    def test_hard(self):\n        self.assertEqual(HARD_0, 0)\n"
                ),
            },
            "feat: hard direct module\n\nImplements 150-line hard module.",
            timestamp=1700002100,
        )
        # Oversized sliceable commit (280 lines: two tiny 6-line features + 268 lines of extra helpers)
        big_extra = "\n".join(f"EXTRA_{i} = {i}" for i in range(268)) + "\n"
        big_sha = _commit_files(
            repo2,
            {
                "src/slice_feat_a.py": (
                    "def feat_alpha(x: int) -> int:\n    return x + 10\n"
                    "def feat_alpha_two(x: int) -> int:\n    return x + 20\n"
                    "def feat_alpha_three(x: int) -> int:\n    return x + 30\n"
                ),
                "src/slice_big_rest.py": big_extra,
                "tests/test_slice_feat_a.py": (
                    "import unittest\nfrom src.slice_feat_a import feat_alpha\n"
                    "class TestFeatAlpha(unittest.TestCase):\n"
                    "    def test_alpha(self):\n        self.assertEqual(feat_alpha(5), 15)\n"
                ),
            },
            "feat: oversized multi-concern feature",
            timestamp=1700002200,
        )

        # 1. --no-slice executes ZERO slicer adapter calls and reports strict shortfall
        with patch("swe_ai_bench.slicer.create_adapter") as mock_create:
            s_noslice = GitTaskMiner(repo2).mine_tasks_with_summary(
                output_dir=self.tmp_dir / "out_noslice",
                config=MineConfig(max_tasks=5, strategy="balanced", slice_on_shortfall=False),
            )
        mock_create.assert_not_called()
        self.assertEqual(len(s_noslice.selected_tasks), 2)
        self.assertEqual(s_noslice.difficulty_shortfalls, {"Easy": 1, "Medium": 2})

        # 2. Missing CLI (exit 127) during default shortfall slicing is non-fatal & preserves direct tasks
        class _MissingAdapter:
            def execute(self, **_kwargs: object) -> dict[str, object]:
                return {"stdout": "", "stderr": "agi not found", "tool_exit_code": 127, "timed_out": False}

        with patch("swe_ai_bench.slicer.create_adapter", return_value=_MissingAdapter()), patch(
            "swe_ai_bench.adapters.create_adapter", return_value=_MissingAdapter()
        ):
            s_missing = GitTaskMiner(repo2).mine_tasks_with_summary(
                output_dir=self.tmp_dir / "out_missing",
                config=MineConfig(max_tasks=5, strategy="balanced", slice_on_shortfall=True),
            )
        self.assertEqual(len(s_missing.selected_tasks), 2)
        self.assertTrue(s_missing.slicer_warnings)
        self.assertEqual(s_missing.difficulty_shortfalls, {"Easy": 1, "Medium": 2})

        # 3. Valid slicer resolves Easy slot automatically
        _, big_src_hunks, big_test_hunks = CommitSlicer(repo2).index_commit_hunks(big_sha)
        h_a = next(h for h in big_src_hunks if h.file_path == "src/slice_feat_a.py")
        t_a = next(h for h in big_test_hunks if h.file_path == "tests/test_slice_feat_a.py")

        class _OkAdapter:
            def execute(self, **_kwargs: object) -> dict[str, object]:
                return {
                    "stdout": json.dumps(
                        {
                            "slices": [
                                {
                                    "slice_id": "feat-alpha",
                                    "title": "Add feat_alpha helper",
                                    "category": "feature",
                                    "target_difficulty": "Easy",
                                    "src_selections": [{"hunk_id": h_a.hunk_id, "line_indices": None}],
                                    "test_selections": [{"hunk_id": t_a.hunk_id, "line_indices": None}],
                                    "prompt_md": _valid_slice_prompt(
                                        "Add feat_alpha", "feat_alpha", "def feat_alpha(x: int) -> int"
                                    ),
                                }
                            ]
                        }
                    ),
                    "stderr": "",
                    "tool_exit_code": 0,
                    "timed_out": False,
                }

        with patch("swe_ai_bench.slicer.create_adapter", return_value=_OkAdapter()), patch(
            "swe_ai_bench.adapters.create_adapter", return_value=_OkAdapter()
        ):
            out_sliced = self.tmp_dir / "out_sliced"
            s_sliced = GitTaskMiner(repo2).mine_tasks_with_summary(
                output_dir=out_sliced,
                config=MineConfig(
                    max_tasks=5,
                    strategy="balanced",
                    slice_on_shortfall=True,
                    verify_cmd=("python3", "-m", "unittest", "discover", "tests", "-v"),
                ),
            )
        self.assertEqual(s_sliced.sliced_task_count, 1)
        self.assertEqual(s_sliced.difficulty_shortfalls, {"Medium": 2})
        sliced_items = [m for m in s_sliced.selected_summaries if m.task_origin == "sliced_commit"]
        self.assertEqual(len(sliced_items), 1)
        self.assertEqual(sliced_items[0].parent_commit, big_sha)
        self.assertIn(f"-{big_sha[:7]}-s1", sliced_items[0].task_id)
        self.assertTrue((out_sliced / sliced_items[0].task_id / "test_cmd.txt").is_file())

    def test_cli_slice_tasks_dry_run_valid_and_fail_closed_exit_codes(self) -> None:
        import io
        from swe_ai_bench.cli import main as cli_main

        # 1. Invalid CLI inputs exit 2 without calling adapter
        for bad_args in (
            ["slice-tasks", "--repo", str(self.repo_dir), "--commit=--bad"],
            ["slice-tasks", "--repo", str(self.repo_dir), "--commit", self.multi_sha, "--tool", "unknown-tool"],
            ["slice-tasks", "--repo", str(self.repo_dir), "--commit", self.multi_sha, "--max-slices", "0"],
            ["slice-tasks", "--repo", str(self.repo_dir), "--commit", self.multi_sha, "--timeout", "0"],
        ):
            err = io.StringIO()
            with patch("sys.stderr", err):
                rc = cli_main(bad_args)
            self.assertEqual(rc, 2)

        # 2. Root commit fails closed with exit 1
        err_root = io.StringIO()
        with patch("sys.stderr", err_root):
            rc_root = cli_main(
                ["slice-tasks", "--repo", str(self.repo_dir), "--commit", self.root_sha, "--dry-run"]
            )
        self.assertEqual(rc_root, 1)

        # 3. Valid --dry-run exits 0 without touching output directory
        dry_out = self.tmp_dir / "cli_slice_dry"
        out_buf = io.StringIO()
        with patch("sys.stdout", out_buf):
            rc_dry = cli_main(
                [
                    "slice-tasks",
                    "--repo",
                    str(self.repo_dir),
                    "--commit",
                    self.multi_sha,
                    "--output",
                    str(dry_out),
                    "--dry-run",
                ]
            )
        self.assertEqual(rc_dry, 0)
        self.assertFalse(dry_out.exists())
        self.assertIn("[DRY RUN]", out_buf.getvalue())

        # 4. Missing CLI or 0 verified non-dry-run slices exits 1
        class _CliMissingAdapter:
            def execute(self, **_kwargs: object) -> dict[str, object]:
                return {"stdout": "", "stderr": "missing cli", "tool_exit_code": 127, "timed_out": False}

        with patch("swe_ai_bench.slicer.create_adapter", return_value=_CliMissingAdapter()), patch(
            "swe_ai_bench.adapters.create_adapter", return_value=_CliMissingAdapter()
        ):
            rc_miss = cli_main(
                [
                    "slice-tasks",
                    "--repo",
                    str(self.repo_dir),
                    "--commit",
                    self.multi_sha,
                    "--output",
                    str(self.tmp_dir / "cli_slice_miss"),
                ]
            )
        self.assertEqual(rc_miss, 1)

        # 5. Valid non-dry-run slice writes TASK-NNN-<sha7>-s1 and exits 0
        _, src_hunks, test_hunks = CommitSlicer(self.repo_dir).index_commit_hunks(self.multi_sha)
        h_disc = next(h for h in src_hunks if h.file_path == "src/discount.py")
        t_disc = next(h for h in test_hunks if h.file_path == "tests/test_discount.py")

        class _OkSliceCliAdapter:
            def execute(self, **_kwargs: object) -> dict[str, object]:
                return {
                    "stdout": json.dumps(
                        {
                            "slices": [
                                {
                                    "slice_id": "tier-discount",
                                    "title": "Add calc_tier_rate tier pricing helper",
                                    "category": "feature",
                                    "target_difficulty": "Easy",
                                    "src_selections": [{"hunk_id": h_disc.hunk_id, "line_indices": None}],
                                    "test_selections": [{"hunk_id": t_disc.hunk_id, "line_indices": None}],
                                    "prompt_md": _valid_slice_prompt(
                                        "Add calc_tier_rate", "calc_tier_rate", "def calc_tier_rate(amount: int) -> int"
                                    ),
                                }
                            ]
                        }
                    ),
                    "stderr": "",
                    "tool_exit_code": 0,
                    "timed_out": False,
                }

        slice_out = self.tmp_dir / "cli_slice_ok"
        ok_buf = io.StringIO()
        with patch("swe_ai_bench.slicer.create_adapter", return_value=_OkSliceCliAdapter()), patch(
            "swe_ai_bench.adapters.create_adapter", return_value=_OkSliceCliAdapter()
        ), patch("sys.stdout", ok_buf):
            rc_ok = cli_main(
                [
                    "slice-tasks",
                    "--repo",
                    str(self.repo_dir),
                    "--commit",
                    self.multi_sha,
                    "--output",
                    str(slice_out),
                    "--target-difficulty",
                    "Easy",
                ]
            )
        self.assertEqual(rc_ok, 0)
        self.assertTrue((slice_out / f"TASK-001-{self.multi_sha[:7]}-s1" / "meta.json").is_file())


if __name__ == "__main__":
    unittest.main()
