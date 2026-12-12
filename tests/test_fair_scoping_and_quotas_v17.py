"""TDD test suite for v1.7.0 fair task scoping, difficulty quotas, isolation, and auto timeouts."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from swe_ai_bench.miner import GitTaskMiner, MineConfig, TaskLoader
from swe_ai_bench.models import TaskSpec
from swe_ai_bench.sandbox import IsolatedGlobalAgentEnv, WorktreeSandbox, _clean_git_env


def _init_git_repo(repo_dir: Path) -> str:
    repo_dir.mkdir(parents=True, exist_ok=True)
    git_env = _clean_git_env()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, env=git_env, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, env=git_env, check=True)
    subprocess.run(["git", "config", "user.name", "Test Bot"], cwd=repo_dir, env=git_env, check=True)
    (repo_dir / "README.md").write_text("# Test Repo\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo_dir, env=git_env, check=True)
    subprocess.run(
        ["git", "commit", "-m", "Initial root commit"],
        cwd=repo_dir,
        env=git_env,
        check=True,
        capture_output=True,
    )
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo_dir, env=git_env, check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit_files(
    repo_dir: Path,
    files: dict[str, str],
    message: str,
    timestamp: int = 1700000000,
) -> str:
    git_env = _clean_git_env()
    git_env["GIT_AUTHOR_DATE"] = f"{timestamp} +0000"
    git_env["GIT_COMMITTER_DATE"] = f"{timestamp} +0000"
    for rel, content in files.items():
        fpath = repo_dir / rel
        fpath.parent.mkdir(parents=True, exist_ok=True)
        fpath.write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo_dir, env=git_env, check=True)
    subprocess.run(["git", "commit", "-m", message], cwd=repo_dir, env=git_env, check=True, capture_output=True)
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo_dir, env=git_env, check=True, capture_output=True, text=True
    ).stdout.strip()


def _py_lines(prefix: str, count: int) -> str:
    return "\n".join(f"{prefix}_{i} = {i}" for i in range(count)) + "\n"


def _go_lines(prefix: str, count: int) -> str:
    return "package app\n\n" + "\n".join(f"func {prefix}_{i}() int {{ return {i} }}" for i in range(count - 2)) + "\n"


class TestModelsAndIsolatedGlobalEnvV17(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="swe_v17_iso_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_task_spec_v17_defaults_preserved(self) -> None:
        t = TaskSpec(task_id="TASK-001", base_commit="abc1234", prompt="Fix it")
        self.assertEqual(t.difficulty, "Medium")
        self.assertEqual(t.effort_score, 0)
        self.assertIsNone(t.recommended_timeout_seconds)
        self.assertEqual(t.task_origin, "commit")
        self.assertIsNone(t.parent_commit)
        self.assertIsNone(t.slicer_model)

    def test_isolated_global_agent_env_standalone_and_worktree_delegation(self) -> None:
        fake_home = self.tmp_dir / "real_home"
        (fake_home / ".gemini" / "antigravity-cli").mkdir(parents=True)
        (fake_home / ".gemini" / "installation_id").write_text("inst-1\n", encoding="utf-8")
        (fake_home / ".gemini" / "skills").mkdir(parents=True)
        (fake_home / ".gemini" / "skills" / "secret.md").write_text("host rule", encoding="utf-8")
        link_file = fake_home / ".gemini" / "google_accounts.json"
        target_outside = self.tmp_dir / "outside.json"
        target_outside.write_text("{}", encoding="utf-8")
        os.symlink(target_outside, link_file)

        fake_codex = self.tmp_dir / "real_codex"
        fake_codex.mkdir(parents=True)
        (fake_codex / "auth.json").write_text('{"token":"ok"}\n', encoding="utf-8")

        with patch("swe_ai_bench.sandbox.Path.home", return_value=fake_home), patch.dict(
            os.environ, {"CODEX_HOME": str(fake_codex)}, clear=False
        ):
            with IsolatedGlobalAgentEnv() as iso:
                assert iso.isolated_home is not None
                assert iso.isolated_brain_dir is not None
                assert iso.isolated_codex_home is not None
                assert iso.empty_mcp_config_path is not None

                self.assertEqual(stat.S_IMODE(iso.isolated_home.stat().st_mode), 0o700)
                self.assertTrue((iso.isolated_home / ".gemini" / "installation_id").is_file())
                self.assertEqual(
                    stat.S_IMODE((iso.isolated_home / ".gemini" / "installation_id").stat().st_mode),
                    0o600,
                )
                # Symlink auth and host skills must never enter isolated home
                self.assertFalse(os.path.lexists(iso.isolated_home / ".gemini" / "google_accounts.json"))
                self.assertFalse((iso.isolated_home / ".gemini" / "skills").exists())
                self.assertTrue((iso.isolated_codex_home / "auth.json").is_file())
                self.assertEqual(
                    (iso.isolated_codex_home / "config.toml").read_text(encoding="utf-8"),
                    "mcp_servers = {}\n",
                )
                self.assertEqual(
                    json.loads(iso.empty_mcp_config_path.read_text(encoding="utf-8")),
                    {"mcpServers": {}},
                )

                env_agy = iso.build_env({"FOO": "bar"}, tool="agy")
                self.assertEqual(env_agy["HOME"], str(iso.isolated_home))
                self.assertEqual(env_agy["XDG_CONFIG_HOME"], str(iso.isolated_home / ".config"))
                self.assertEqual(env_agy["ANTIGRAVITY_BRAIN_DIR"], str(iso.isolated_brain_dir))

                env_codex = iso.build_env({"HOME": "/keep-home"}, tool="codex")
                self.assertEqual(env_codex["CODEX_HOME"], str(iso.isolated_codex_home))
                self.assertEqual(env_codex["HOME"], "/keep-home")

                env_claude = iso.build_env({"HOME": "/keep-home"}, tool="claude")
                self.assertEqual(env_claude["HOME"], "/keep-home")

                env_custom = iso.build_env(tool="custom")
                self.assertEqual(env_custom["SWE_AI_BENCH_ISOLATED_HOME"], str(iso.isolated_home))

                iso_root = iso.isolated_home.parent
            self.assertFalse(iso_root.exists())

            # Verify WorktreeSandbox delegates cleanly
            repo_dir = self.tmp_dir / "repo"
            sha = _init_git_repo(repo_dir)
            with WorktreeSandbox(repo_dir, sha, isolate_global_config=True) as sb:
                assert sb.isolated_home is not None
                self.assertTrue((sb.isolated_home / ".gemini" / "installation_id").is_file())
                sb_env = sb.agent_env(tool="antigravity")
                self.assertEqual(sb_env["HOME"], str(sb.isolated_home))


class TestFairScopingAndQuotasV17(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="swe_v17_scope_"))
        self.repo_dir = self.tmp_dir / "repo"
        _init_git_repo(self.repo_dir)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_story1_min_floor_go_normalization_and_hard_upper_bound(self) -> None:
        # 1. Tiny 3-line Go commit rejected by default min_src_lines=5
        _commit_files(
            self.repo_dir,
            {
                "pkg/tiny.go": "package pkg\nfunc Tiny() int {\nreturn 1\n",
                "pkg/tiny_test.go": "\n".join(f"func TestTiny_{i}(t *testing.T) {{}}" for i in range(8)) + "\n",
            },
            "fix: tiny noise commit",
            timestamp=1700001000,
        )
        # 2. Go commit with 82 raw lines (effective = round(82 / 1.3) = 63) and 515 added test lines -> Medium (600s)
        c_go = _commit_files(
            self.repo_dir,
            {
                "pkg/alpha.go": _go_lines("Alpha", 42),
                "pkg/beta.go": _go_lines("Beta", 40),
                "pkg/alpha_test.go": "\n".join(f"func TestAlpha_{i}(t *testing.T) {{}}" for i in range(515)) + "\n",
            },
            "feat(pkg): add balanced Go subsystem helpers\n\nImplements alpha and beta helpers with full tests.",
            timestamp=1700001100,
        )
        # 3. Python 260-line commit across 3 files and 3 hunks -> rejected by default max_src_lines=250
        c_over = _commit_files(
            self.repo_dir,
            {
                "src/over_a.py": _py_lines("OA", 100),
                "src/over_b.py": _py_lines("OB", 100),
                "src/over_c.py": _py_lines("OC", 60),
                "tests/test_over.py": "def test_over():\n    assert 1 == 1\n",
            },
            "feat: oversized python module\n\nAdds 260 lines across three modules.",
            timestamp=1700001200,
        )

        out_def = self.tmp_dir / "out_default"
        s_def = GitTaskMiner(self.repo_dir).mine_tasks_with_summary(
            output_dir=out_def,
            config=MineConfig(max_tasks=3, strategy="recent", slice_on_shortfall=False),
        )
        self.assertEqual([m.commit_sha for m in s_def.selected_summaries], [c_go])
        self.assertGreaterEqual(s_def.rejection_counts["size_bounds"], 2)

        go_summary = s_def.selected_summaries[0]
        self.assertEqual(go_summary.difficulty, "Medium")
        self.assertEqual(go_summary.effective_src_lines, 63)
        self.assertEqual(go_summary.recommended_timeout_seconds, 600)
        # Check exact Spec 3.4.1 effort_score:
        # 0.45*(63/120) + 0.25*(1/3) + 0.20*(1/13) + 0.10*0 = 0.23625 + 0.08333 + 0.01538 = 0.33497 -> 33
        self.assertEqual(go_summary.effort_score, 33)

        meta = json.loads((out_def / go_summary.task_id / "meta.json").read_text(encoding="utf-8"))
        self.assertEqual(len(meta), 20)
        self.assertEqual(meta["effective_src_lines"], 63)
        self.assertEqual(meta["effort_score"], 33)
        self.assertEqual(meta["recommended_timeout_seconds"], 600)
        self.assertEqual(meta["task_origin"], "commit")
        self.assertIsNone(meta["parent_commit"])
        self.assertIsNone(meta["slicer_model"])

        # Raising max_src_lines=400 allows the 260-line Python commit as Hard (900s)
        out_400 = self.tmp_dir / "out_400"
        s_400 = GitTaskMiner(self.repo_dir).mine_tasks_with_summary(
            output_dir=out_400,
            config=MineConfig(max_tasks=3, max_src_lines=400, strategy="recent", slice_on_shortfall=False),
        )
        by_sha = {m.commit_sha: m for m in s_400.selected_summaries}
        self.assertIn(c_over, by_sha)
        self.assertEqual(by_sha[c_over].difficulty, "Hard")
        self.assertEqual(by_sha[c_over].recommended_timeout_seconds, 900)

    def test_story1_max_hunks_and_max_test_added_lines_and_validation(self) -> None:
        from swe_ai_bench.miner import validate_mine_config

        # Build a base file with spaced blocks so 5 hunks fit in a single commit cleanly
        base_lines = "\n".join(f"LINE_{i} = {i}" for i in range(60)) + "\n"
        base_sha = _commit_files(self.repo_dir, {"src/hunked.py": base_lines, "tests/test_hunked.py": "def test_h(): assert True\n"}, "base", timestamp=1700000500)
        mod_lines = [f"LINE_{i} = {i + 100 if i in (2, 14, 26, 38, 50) else i}" for i in range(60)]
        _commit_files(
            self.repo_dir,
            {"src/hunked.py": "\n".join(mod_lines) + "\n", "tests/test_hunked.py": "def test_h():\n    assert 1 == 1\n    assert 2 == 2\n"},
            "fix: multi hunk edit",
            timestamp=1700001000,
        )
        # Reject when max_hunks=4
        s_hunk = GitTaskMiner(self.repo_dir).mine_tasks_with_summary(
            output_dir=self.tmp_dir / "out_hunk",
            config=MineConfig(max_tasks=3, rev_range=f"{base_sha}..HEAD", max_hunks=4, strategy="recent", slice_on_shortfall=False),
        )
        self.assertEqual(s_hunk.selected_tasks, [])
        self.assertGreaterEqual(s_hunk.rejection_counts["size_bounds"], 1)

        # Reject when test_added_lines > max_test_added_lines under size_bounds
        _commit_files(
            self.repo_dir,
            {
                "src/bigtest.py": _py_lines("BT", 10),
                "tests/test_bigtest.py": "\n".join(f"def test_bt_{i}(): assert True" for i in range(30)) + "\n",
            },
            "feat: many tests",
            timestamp=1700001100,
        )
        s_test_cap = GitTaskMiner(self.repo_dir).mine_tasks_with_summary(
            output_dir=self.tmp_dir / "out_tcap",
            config=MineConfig(max_tasks=3, max_test_added_lines=20, strategy="recent", slice_on_shortfall=False),
        )
        self.assertEqual([m.commit_sha for m in s_test_cap.selected_summaries if "many tests" in m.meta["title"]], [])

        # Validation rejects bool and invalid bounds, but permits difficulty_mix=None
        validate_mine_config(MineConfig(difficulty_mix=None), self.repo_dir)
        for bad_cfg in (
            MineConfig(max_hunks=0),
            MineConfig(max_hunks=True),  # type: ignore[arg-type]
            MineConfig(min_test_added_lines=10, max_test_added_lines=5),
            MineConfig(difficulty_mix=(50, 50, 10)),
            MineConfig(difficulty_mix=(-10, 60, 50)),
            MineConfig(difficulty_mix=(True, 50, 49)),  # type: ignore[arg-type]
            MineConfig(slice_timeout_seconds=0),
            MineConfig(slice_timeout_seconds=86401),
            MineConfig(slice_max_attempts=0),
            MineConfig(slice_max_attempts=6),
            MineConfig(slice_max_parents=0),
            MineConfig(slice_tool="unknown-tool-xyz"),
        ):
            with self.subTest(bad_cfg=bad_cfg), self.assertRaises(ValueError):
                validate_mine_config(bad_cfg, self.repo_dir)

    def test_story2_compute_difficulty_quotas_and_parse_difficulty_mix(self) -> None:
        from swe_ai_bench.miner import compute_difficulty_quotas, parse_difficulty_mix

        self.assertEqual(parse_difficulty_mix("30, 50, 20"), (30, 50, 20))
        self.assertEqual(parse_difficulty_mix("0,0,100"), (0, 0, 100))
        for bad in ("", "30,70", "50,50,10", "-10,60,50", "a,50,50", "true,50,49"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                parse_difficulty_mix(bad)

        # Disabled when N <= 3, strategy != balanced, or mix is None
        self.assertIsNone(compute_difficulty_quotas(3, "balanced", (30, 50, 20)))
        self.assertIsNone(compute_difficulty_quotas(5, "recent", (30, 50, 20)))
        self.assertIsNone(compute_difficulty_quotas(5, "balanced", None))

        # Exact table from Spec 3.4.2
        self.assertEqual(compute_difficulty_quotas(4, "balanced", (30, 50, 20)), {"Easy": 1, "Medium": 2, "Hard": 1})
        self.assertEqual(compute_difficulty_quotas(5, "balanced", (30, 50, 20)), {"Easy": 1, "Medium": 3, "Hard": 1})
        self.assertEqual(compute_difficulty_quotas(6, "balanced", (30, 50, 20)), {"Easy": 2, "Medium": 3, "Hard": 1})
        self.assertEqual(compute_difficulty_quotas(7, "balanced", (30, 50, 20)), {"Easy": 2, "Medium": 4, "Hard": 1})
        self.assertEqual(compute_difficulty_quotas(8, "balanced", (30, 50, 20)), {"Easy": 2, "Medium": 4, "Hard": 2})
        self.assertEqual(compute_difficulty_quotas(10, "balanced", (30, 50, 20)), {"Easy": 3, "Medium": 5, "Hard": 2})

        # Custom mixes + hard_cap + Medium > Easy > Hard tie-break + Hamilton one-remainder-per-tier
        self.assertEqual(compute_difficulty_quotas(6, "balanced", (40, 40, 20)), {"Easy": 2, "Medium": 3, "Hard": 1})
        self.assertEqual(compute_difficulty_quotas(4, "balanced", (33, 33, 34)), {"Easy": 1, "Medium": 2, "Hard": 1})
        self.assertEqual(compute_difficulty_quotas(5, "balanced", (35, 35, 30)), {"Easy": 2, "Medium": 2, "Hard": 1})
        self.assertEqual(compute_difficulty_quotas(5, "balanced", (0, 92, 8)), {"Easy": 0, "Medium": 5, "Hard": 0})
        self.assertEqual(compute_difficulty_quotas(5, "balanced", (0, 0, 100)), {"Easy": 0, "Medium": 0, "Hard": 5})

    def test_story2_stratified_quotas_strict_non_backfill_and_auto_merge_fallback(self) -> None:
        # Populate 4 Easy, 6 Medium, and 5 Hard valid commits across distinct files
        easy_shas: set[str] = set()
        med_shas: set[str] = set()
        hard_shas: set[str] = set()
        ts = 1700002000
        cats = ("fix", "feat", "refactor", "perf")
        for i in range(4):
            ts += 10
            sha = _commit_files(
                self.repo_dir,
                {f"src/e{i}/m.py": _py_lines(f"E{i}", 8), f"tests/e{i}/test_m.py": "def test_e(): assert True\n"},
                f"{cats[i % 4]}: easy task {i}\n\nDetailed easy description {i}.",
                timestamp=ts,
            )
            easy_shas.add(sha)
        for i in range(6):
            ts += 10
            sha = _commit_files(
                self.repo_dir,
                {f"src/m{i}/m.py": _py_lines(f"M{i}", 60), f"tests/m{i}/test_m.py": "def test_m(): assert True\n"},
                f"{cats[i % 4]}: medium task {i}\n\nDetailed medium description {i}.",
                timestamp=ts,
            )
            med_shas.add(sha)
        for i in range(5):
            ts += 10
            sha = _commit_files(
                self.repo_dir,
                {f"src/h{i}/m.py": _py_lines(f"H{i}", 150), f"tests/h{i}/test_m.py": "def test_h(): assert True\n"},
                f"{cats[i % 4]}: hard task {i}\n\nDetailed hard description {i}.",
                timestamp=ts,
            )
            hard_shas.add(sha)

        # N=5 -> 1 Easy, 3 Medium, 1 Hard
        s5 = GitTaskMiner(self.repo_dir).mine_tasks_with_summary(
            output_dir=self.tmp_dir / "out_5",
            config=MineConfig(max_tasks=5, strategy="balanced", slice_on_shortfall=False),
        )
        counts5 = {t: sum(1 for m in s5.selected_summaries if m.difficulty == t) for t in ("Easy", "Medium", "Hard")}
        self.assertEqual(counts5, {"Easy": 1, "Medium": 3, "Hard": 1})
        self.assertEqual(s5.difficulty_quotas, {"Easy": 1, "Medium": 3, "Hard": 1})
        self.assertEqual(s5.difficulty_shortfalls, {})

        # N=10 -> 3 Easy, 5 Medium, 2 Hard
        s10 = GitTaskMiner(self.repo_dir).mine_tasks_with_summary(
            output_dir=self.tmp_dir / "out_10",
            config=MineConfig(max_tasks=10, strategy="balanced", slice_on_shortfall=False),
        )
        counts10 = {t: sum(1 for m in s10.selected_summaries if m.difficulty == t) for t in ("Easy", "Medium", "Hard")}
        self.assertEqual(counts10, {"Easy": 3, "Medium": 5, "Hard": 2})

        # Strict non-backfill test on separate repo with 0 Easy, 1 Medium, 5 Hard
        short_repo = self.tmp_dir / "short_repo"
        _init_git_repo(short_repo)
        _commit_files(
            short_repo,
            {"src/m0/mod.py": _py_lines("SM0", 60), "tests/m0/test_mod.py": "def test_m(): assert True\n"},
            "feat: single medium",
            timestamp=1700003000,
        )
        for i in range(5):
            _commit_files(
                short_repo,
                {f"src/hd{i}/mod.py": _py_lines(f"SH{i}", 150), f"tests/hd{i}/test_mod.py": "def test_h(): assert True\n"},
                f"feat: hard {i}",
                timestamp=1700003100 + i * 10,
            )

        s_short = GitTaskMiner(short_repo).mine_tasks_with_summary(
            output_dir=self.tmp_dir / "out_short",
            config=MineConfig(max_tasks=5, strategy="balanced", slice_on_shortfall=False),
        )
        short_counts = {t: sum(1 for m in s_short.selected_summaries if m.difficulty == t) for t in ("Easy", "Medium", "Hard")}
        # Never backfill unmet Easy/Medium slots with Hard! Max 1 Medium + 1 Hard = 2 tasks total
        self.assertEqual(short_counts, {"Easy": 0, "Medium": 1, "Hard": 1})
        self.assertEqual(len(s_short.selected_tasks), 2)
        self.assertEqual(s_short.difficulty_shortfalls, {"Easy": 1, "Medium": 2})

        # Add a split PR merge Easy task on a feature branch (6 non-merge commits >= max_tasks=5,
        # yet Easy tier quota is 0 < 1, so history_mode="auto" must still run the merge fallback).
        git_env = _clean_git_env()
        subprocess.run(["git", "checkout", "-b", "feat/easy-pr"], cwd=short_repo, env=git_env, check=True, capture_output=True)
        _commit_files(short_repo, {"src/e_pr/m.py": _py_lines("EPR", 8)}, "feat: easy pr src", timestamp=1700004000)
        _commit_files(short_repo, {"tests/e_pr/test_m.py": "def test_epr(): assert True\n"}, "test: easy pr test", timestamp=1700004010)
        subprocess.run(["git", "checkout", "main"], cwd=short_repo, env=git_env, check=True, capture_output=True)
        merge_env = {**git_env, "GIT_AUTHOR_DATE": "1700004020 +0000", "GIT_COMMITTER_DATE": "1700004020 +0000"}
        subprocess.run(
            ["git", "merge", "--no-ff", "feat/easy-pr", "-m", "Merge PR #11: easy feature\n\nDetailed easy PR body."],
            cwd=short_repo,
            env=merge_env,
            check=True,
            capture_output=True,
        )
        pr_sha = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=short_repo, env=git_env, check=True, capture_output=True, text=True
        ).stdout.strip()
        s_auto_merge = GitTaskMiner(short_repo).mine_tasks_with_summary(
            output_dir=self.tmp_dir / "out_auto_merge",
            config=MineConfig(max_tasks=5, strategy="balanced", history_mode="auto", slice_on_shortfall=False),
        )
        self.assertIn(pr_sha, [m.commit_sha for m in s_auto_merge.selected_summaries])
        self.assertEqual(s_auto_merge.difficulty_shortfalls, {"Medium": 2})

    def test_task_loader_v17_strict_int_validation_and_legacy_fallback(self) -> None:
        tasks_dir = self.tmp_dir / "loader_tasks"
        for tid, meta in (
            (
                "TASK-001",
                {
                    "difficulty": "Hard",
                    "effort_score": 88,
                    "recommended_timeout_seconds": 900,
                    "task_origin": "sliced_commit",
                    "parent_commit": "deadbeef" * 5,
                    "slicer_model": "antigravity:gemini-4-neon-high",
                },
            ),
            (
                "TASK-002",
                {
                    "difficulty": "BogusTier",
                    "effort_score": True,
                    "recommended_timeout_seconds": False,
                    "task_origin": "unknown_origin",
                    "parent_commit": 123,
                    "slicer_model": 456,
                },
            ),
            (
                "TASK-003",
                {
                    "difficulty": "Easy",
                    "effort_score": 101,
                    "recommended_timeout_seconds": 90000,
                },
            ),
            (
                "TASK-004",
                {
                    "effort_score": -1,
                    "recommended_timeout_seconds": 0,
                },
            ),
        ):
            tdir = tasks_dir / tid
            tdir.mkdir(parents=True)
            (tdir / "base_commit.txt").write_text("0" * 40 + "\n", encoding="utf-8")
            (tdir / "prompt.md").write_text(f"# {tid}\n", encoding="utf-8")
            (tdir / "meta.json").write_text(json.dumps(meta), encoding="utf-8")

        loaded = {t.task_id: t for t in TaskLoader.load_tasks(tasks_dir)}
        self.assertEqual(loaded["TASK-001"].difficulty, "Hard")
        self.assertEqual(loaded["TASK-001"].effort_score, 88)
        self.assertEqual(loaded["TASK-001"].recommended_timeout_seconds, 900)
        self.assertEqual(loaded["TASK-001"].task_origin, "sliced_commit")
        self.assertEqual(loaded["TASK-001"].parent_commit, "deadbeef" * 5)
        self.assertEqual(loaded["TASK-001"].slicer_model, "antigravity:gemini-4-neon-high")

        # Booleans and invalid strings/types safely fall back
        self.assertEqual(loaded["TASK-002"].difficulty, "Medium")
        self.assertEqual(loaded["TASK-002"].effort_score, 0)
        self.assertIsNone(loaded["TASK-002"].recommended_timeout_seconds)
        self.assertEqual(loaded["TASK-002"].task_origin, "commit")
        self.assertIsNone(loaded["TASK-002"].parent_commit)
        self.assertIsNone(loaded["TASK-002"].slicer_model)

        # Out-of-range ints fall back safely
        self.assertEqual(loaded["TASK-003"].effort_score, 0)
        self.assertIsNone(loaded["TASK-003"].recommended_timeout_seconds)
        self.assertEqual(loaded["TASK-004"].effort_score, 0)
        self.assertIsNone(loaded["TASK-004"].recommended_timeout_seconds)

    def test_story4_orchestrator_timeout_auto_precedence_and_hash(self) -> None:
        from swe_ai_bench.models import MatrixEntry
        from swe_ai_bench.runner import BenchmarkOrchestrator

        easy_task = TaskSpec(
            task_id="TASK-001",
            base_commit="a" * 40,
            prompt="Easy prompt",
            difficulty="Easy",
            recommended_timeout_seconds=300,
        )
        hard_task = TaskSpec(
            task_id="TASK-002",
            base_commit="a" * 40,
            prompt="Hard prompt",
            difficulty="Hard",
            recommended_timeout_seconds=900,
        )
        legacy_task = TaskSpec(task_id="TASK-000", base_commit="a" * 40, prompt="Legacy prompt")

        m_default = MatrixEntry(tool="custom", model="m1", command_template="echo ok", timeout_seconds=None)
        m_override = MatrixEntry(tool="custom", model="m2", command_template="echo ok", timeout_seconds=450)

        for bad in (True, False, "600", "fast", 0, 86401):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                BenchmarkOrchestrator(
                    repo_path=self.repo_dir,
                    tasks=[easy_task],
                    matrix=[m_default],
                    output_dir=self.tmp_dir / "bad_t",
                    timeout_seconds=bad,  # type: ignore[arg-type]
                )

        orch_auto = BenchmarkOrchestrator(
            repo_path=self.repo_dir,
            tasks=[easy_task, hard_task, legacy_task],
            matrix=[m_default, m_override],
            output_dir=self.tmp_dir / "auto_out",
            timeout_seconds="auto",
        )
        self.assertTrue(orch_auto.timeout_auto)
        self.assertEqual(orch_auto.timeout_seconds, 600)
        self.assertEqual(orch_auto._resolve_effective_timeout(easy_task, m_override), 450)
        self.assertEqual(orch_auto._resolve_effective_timeout(easy_task, m_default), 300)
        self.assertEqual(orch_auto._resolve_effective_timeout(hard_task, m_default), 900)
        self.assertEqual(orch_auto._resolve_effective_timeout(legacy_task, m_default), 600)

        orch_fixed = BenchmarkOrchestrator(
            repo_path=self.repo_dir,
            tasks=[easy_task],
            matrix=[m_default],
            output_dir=self.tmp_dir / "fixed_out",
            timeout_seconds=600,
        )
        self.assertFalse(orch_fixed.timeout_auto)
        self.assertEqual(orch_fixed._resolve_effective_timeout(easy_task, m_default), 600)
        self.assertNotEqual(
            orch_auto._compute_run_content_hash(easy_task, m_default),
            orch_fixed._compute_run_content_hash(easy_task, m_default),
        )

        # Verify _compute_baseline_for_task and run_all enforce task auto timeouts (300s / 900s)
        timeout_repo = self.tmp_dir / "timeout_auto_repo"
        real_head = _init_git_repo(timeout_repo)
        easy_real = TaskSpec(
            task_id="TASK-001",
            base_commit=real_head,
            prompt="Easy prompt",
            difficulty="Easy",
            recommended_timeout_seconds=300,
        )
        hard_real = TaskSpec(
            task_id="TASK-002",
            base_commit=real_head,
            prompt="Hard prompt",
            difficulty="Hard",
            recommended_timeout_seconds=900,
        )
        m_real = MatrixEntry(tool="custom", model="m1", command_template='python3 -c "print(\'ok\')"', timeout_seconds=None)

        orch_run = BenchmarkOrchestrator(
            repo_path=timeout_repo,
            tasks=[easy_real, hard_real],
            matrix=[m_real],
            output_dir=self.tmp_dir / "auto_exec_out",
            test_cmd=["python3", "-c", "print('ok')"],
            timeout_seconds="auto",
        )
        baseline_timeouts: list[int] = []
        orig_run_to = BenchmarkOrchestrator._run_command_with_timeout

        def _spy_run_to(self_orch: BenchmarkOrchestrator, *args: object, **kwargs: object) -> tuple[int, str, bool]:
            t_val = kwargs.get("timeout_seconds")
            if isinstance(t_val, int):
                baseline_timeouts.append(t_val)
            return orig_run_to(self_orch, *args, **kwargs)  # type: ignore[arg-type]

        with patch.object(BenchmarkOrchestrator, "_run_command_with_timeout", new=_spy_run_to):
            baseline_easy = orch_run._compute_baseline_for_task(easy_real)
            self.assertIsNotNone(baseline_easy)
            self.assertEqual(baseline_timeouts, [300])

            baseline_timeouts.clear()
            records = orch_run.run_all()
        self.assertEqual(len(records), 2)
        # Baseline + verification run per task under timeout_seconds="auto": 300s for Easy, 900s for Hard
        self.assertIn(300, baseline_timeouts)
        self.assertIn(900, baseline_timeouts)
        self.assertEqual(set(baseline_timeouts), {300, 900})

    def test_story4_cli_run_timeout_auto_and_mine_tasks_cli_flags(self) -> None:
        import io
        from swe_ai_bench.cli import build_parser, main as cli_main
        from swe_ai_bench.runner import BenchmarkOrchestrator

        parser = build_parser()
        ns_def = parser.parse_args(["run", "--repo", str(self.repo_dir)])
        self.assertEqual(ns_def.timeout, 600)
        self.assertIsInstance(ns_def.timeout, int)

        ns_auto = parser.parse_args(["run", "--repo", str(self.repo_dir), "--timeout", "auto"])
        self.assertEqual(ns_auto.timeout, "auto")

        # Invalid --timeout strings fail fast exit 2 without side effects
        for bad_t in ("fast", "0", "86401"):
            err = io.StringIO()
            no_dir = self.tmp_dir / f"no_out_{bad_t}"
            with patch("sys.stderr", err):
                rc = cli_main(
                    [
                        "run",
                        "--repo",
                        str(self.repo_dir),
                        "--tasks-dir",
                        str(self.tmp_dir / "no_tasks"),
                        "--output-dir",
                        str(no_dir),
                        "--timeout",
                        bad_t,
                    ]
                )
            self.assertEqual(rc, 2)
            self.assertIn("Error:", err.getvalue())
            self.assertFalse(no_dir.exists())

        # Valid --timeout auto CLI execution wires timeout_seconds="auto" and baseline per-task timeout
        tdir = self.tmp_dir / "cli_t"
        (tdir / "TASK-001").mkdir(parents=True)
        head_sha = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=self.repo_dir, env=_clean_git_env(), check=True, capture_output=True, text=True
        ).stdout.strip()
        (tdir / "TASK-001" / "base_commit.txt").write_text(head_sha + "\n", encoding="utf-8")
        (tdir / "TASK-001" / "prompt.md").write_text("# Easy task\n", encoding="utf-8")
        (tdir / "TASK-001" / "meta.json").write_text(
            json.dumps({"difficulty": "Easy", "recommended_timeout_seconds": 300}),
            encoding="utf-8",
        )
        mfile = self.tmp_dir / "m_auto.json"
        mfile.write_text(json.dumps([{"tool": "custom", "model": "m1", "command_template": "echo ok"}]), encoding="utf-8")
        with patch.object(BenchmarkOrchestrator, "run_all", return_value=[]) as mock_run_all, patch(
            "swe_ai_bench.cli.BenchmarkOrchestrator", wraps=BenchmarkOrchestrator
        ) as wrap_orch:
            rc_auto = cli_main(
                [
                    "run",
                    "--repo",
                    str(self.repo_dir),
                    "--tasks-dir",
                    str(tdir),
                    "--output-dir",
                    str(self.tmp_dir / "out_cli_auto"),
                    "--matrix",
                    str(mfile),
                    "--timeout",
                    "auto",
                ]
            )
        self.assertEqual(rc_auto, 0)
        self.assertEqual(wrap_orch.call_args.kwargs["timeout_seconds"], "auto")
        mock_run_all.assert_called_once()

        # mine-tasks CLI rejects bad difficulty mix & unknown slice tool upfront (exit 2) and prints shortfalls
        for bad_args in (
            ["mine-tasks", "--repo", str(self.repo_dir), "--difficulty-mix", "50,50,10"],
            ["mine-tasks", "--repo", str(self.repo_dir), "--max-hunks", "0"],
            ["mine-tasks", "--repo", str(self.repo_dir), "--max-test-lines", "0"],
            ["mine-tasks", "--repo", str(self.repo_dir), "--slice-tool", "bogus-tool"],
        ):
            ebuf = io.StringIO()
            with patch("sys.stderr", ebuf):
                rc_bad = cli_main(bad_args)
            self.assertEqual(rc_bad, 2)


if __name__ == "__main__":
    unittest.main()
