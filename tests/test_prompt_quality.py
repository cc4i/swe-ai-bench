"""Tests for v1.5.0 Layer 1 deterministic contract extraction and Layer 3 prompt readiness."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from swe_ai_bench.cli import build_parser, main as cli_main
from swe_ai_bench.miner import (
    GitTaskMiner,
    MineConfig,
    TaskLoader,
    _build_prompt_text,
    _extract_expected_interfaces,
)
from swe_ai_bench.models import MatrixEntry, TaskSpec
from swe_ai_bench.refiner import RefineSummary, TaskPromptRefiner, TaskRefineResult
from swe_ai_bench.runner import BenchmarkOrchestrator
from swe_ai_bench.sandbox import _clean_git_env


def _git(repo: Path, *args: str, env_extra: dict[str, str] | None = None) -> str:
    env = _clean_git_env()
    env.setdefault("GIT_AUTHOR_NAME", "Bench Test")
    env.setdefault("GIT_AUTHOR_EMAIL", "bench@example.com")
    env.setdefault("GIT_COMMITTER_NAME", "Bench Test")
    env.setdefault("GIT_COMMITTER_EMAIL", "bench@example.com")
    if env_extra:
        env.update(env_extra)
    proc = subprocess.run(
        ["git", "-c", "core.quotepath=false", *args],
        cwd=repo,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Bench Test")
    _git(repo, "config", "user.email", "bench@example.com")


def _commit_files(
    repo: Path,
    files: dict[str, str],
    message: str,
    timestamp: int = 1700000000,
) -> str:
    for rel, content in files.items():
        full = repo / rel
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_text(content, encoding="utf-8")
    _git(repo, "add", "--", *sorted(files.keys()))
    ts = f"{timestamp} +0000"
    _git(
        repo,
        "commit",
        "-m",
        message,
        env_extra={"GIT_AUTHOR_DATE": ts, "GIT_COMMITTER_DATE": ts},
    )
    return _git(repo, "rev-parse", "HEAD")


class TestLayer1DeterministicContractExtraction(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="swe_prompt_quality_l1_"))
        self.repo_dir = self.tmp_dir / "repo"
        _init_repo(self.repo_dir)
        self.base_sha = _commit_files(
            self.repo_dir,
            {"README.md": "# Demo repo\n"},
            "chore: initial commit",
            timestamp=1700000000,
        )

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_derive_tip_ref_handles_ranges_single_refs_and_none(self) -> None:
        from swe_ai_bench.miner import _derive_tip_ref

        self.assertEqual(_derive_tip_ref(None), "HEAD")
        self.assertEqual(_derive_tip_ref(""), "HEAD")
        self.assertEqual(_derive_tip_ref("v1.0..v2.0"), "v2.0")
        self.assertEqual(_derive_tip_ref("a...b"), "b")
        self.assertEqual(_derive_tip_ref("v1.0.."), "HEAD")
        self.assertEqual(_derive_tip_ref("main"), "main")

    def test_harvest_enclosing_merge_body_extracts_earliest_pr_and_rejects_direct_to_main(self) -> None:
        from swe_ai_bench.miner import _harvest_enclosing_merge_body

        # 1. Direct commit on main with empty body (must NEVER steal later PR merge body)
        direct_sha = _commit_files(
            self.repo_dir,
            {
                "pkg/direct/calc.go": "package direct\nfunc DirectAdd(a, b int) int { return a + b }\n",
                "pkg/direct/calc_test.go": (
                    "package direct\nimport \"testing\"\n"
                    "func TestDirectAdd(t *testing.T) { if DirectAdd(1, 2) != 3 { t.Fatal(\"bad\") } }\n"
                ),
            },
            "feat(direct): add direct helper",
            timestamp=1700000100,
        )

        # 2. Non-FF PR branch commit with empty body, merged with descriptive PR body + boilerplate + trailers + stats
        _git(self.repo_dir, "checkout", "-b", "feat/pr-context")
        pr_commit_sha = _commit_files(
            self.repo_dir,
            {
                "pkg/policy/eval.go": (
                    "package policy\n"
                    "func EvaluatePolicy(mode string) bool { return mode == \"strict\" }\n"
                ),
                "pkg/policy/eval_test.go": (
                    "package policy\nimport \"testing\"\n"
                    "func TestEvaluatePolicy(t *testing.T) {\n"
                    "    if !EvaluatePolicy(\"strict\") { t.Fatal(\"expected true\") }\n"
                    "}\n"
                ),
            },
            "feat(policy): evaluate strict policy mode",
            timestamp=1700000200,
        )
        _git(self.repo_dir, "checkout", "main")
        merge1_msg = (
            "Merge pull request #12 from org/feat/pr-context\n\n"
            "Merge pull request #12 from org/feat/pr-context\n"
            "Enforce strict mode evaluation so unknown modes fail closed.\n\n"
            "42 passed in 0.12s\n"
            "Signed-off-by: Author <author@example.com>\n"
        )
        _git(
            self.repo_dir,
            "merge",
            "--no-ff",
            "feat/pr-context",
            "-m",
            merge1_msg,
            env_extra={"GIT_AUTHOR_DATE": "1700000300 +0000", "GIT_COMMITTER_DATE": "1700000300 +0000"},
        )

        # 3. A second later PR merge on main (must NOT override PR #12 for pr_commit_sha)
        _git(self.repo_dir, "checkout", "-b", "feat/later-pr")
        _commit_files(
            self.repo_dir,
            {"docs/later.md": "later\n"},
            "docs: later note",
            timestamp=1700000400,
        )
        _git(self.repo_dir, "checkout", "main")
        _git(
            self.repo_dir,
            "merge",
            "--no-ff",
            "feat/later-pr",
            "-m",
            "Merge pull request #99 from org/feat/later-pr\n\nUnrelated later PR body that must never be stolen.\n",
            env_extra={"GIT_AUTHOR_DATE": "1700000500 +0000", "GIT_COMMITTER_DATE": "1700000500 +0000"},
        )

        git_env = _clean_git_env()
        # Direct-to-main commit must get "" (never steal PR #12 or PR #99)
        self.assertEqual(_harvest_enclosing_merge_body(self.repo_dir, direct_sha, git_env, tip_ref="HEAD"), "")

        # PR branch commit gets PR #12's cleaned body (earliest enclosing merge, boilerplate/stats/trailers stripped)
        harvested = _harvest_enclosing_merge_body(self.repo_dir, pr_commit_sha, git_env, tip_ref="HEAD")
        self.assertEqual(harvested, "Enforce strict mode evaluation so unknown modes fail closed.")
        self.assertNotIn("Merge pull request #12", harvested)
        self.assertNotIn("Signed-off-by", harvested)
        self.assertNotIn("42 passed", harvested)
        self.assertNotIn("Unrelated later PR", harvested)

        # Shallow / git error on merge-base (returncode 128) must fail closed returning ""
        orig_run = subprocess.run

        def _fail_merge_base(cmd, *args, **kwargs):
            if "merge-base" in cmd:
                return subprocess.CompletedProcess(cmd, 128, stdout="", stderr="fatal: shallow")
            return orig_run(cmd, *args, **kwargs)

        with patch("swe_ai_bench.miner.subprocess.run", side_effect=_fail_merge_base):
            self.assertEqual(_harvest_enclosing_merge_body(self.repo_dir, pr_commit_sha, git_env), "")

        # rev-list non-zero exit on either --ancestry-path or --first-parent must fail closed returning ""
        for fail_flag in ("--ancestry-path", "--first-parent"):
            def _fail_rev_list(cmd, *args, _flag=fail_flag, **kwargs):
                if "rev-list" in cmd and _flag in cmd:
                    return subprocess.CompletedProcess(cmd, 128, stdout="", stderr="fatal: bad revision")
                return orig_run(cmd, *args, **kwargs)

            with self.subTest(fail_flag=fail_flag), patch(
                "swe_ai_bench.miner.subprocess.run", side_effect=_fail_rev_list
            ):
                self.assertEqual(_harvest_enclosing_merge_body(self.repo_dir, pr_commit_sha, git_env), "")

        # Integration through GitTaskMiner: PR branch commit removes sparse_commit_message and renders Problem Context
        out_dir = self.tmp_dir / "mined_merge"
        summary = GitTaskMiner(self.repo_dir).mine_tasks_with_summary(
            output_dir=out_dir,
            config=MineConfig(max_tasks=10, min_src_lines=1, strategy="recent"),
        )
        by_sha = {m.commit_sha: (t, m) for t, m in zip(summary.selected_tasks, summary.selected_summaries)}
        pr_task, pr_meta = by_sha[pr_commit_sha]
        self.assertNotIn("sparse_commit_message", pr_meta.warnings)
        self.assertIn("## Problem Context\nEnforce strict mode evaluation so unknown modes fail closed.", pr_task.prompt)

        direct_task, direct_meta = by_sha[direct_sha]
        self.assertIn("sparse_commit_message", direct_meta.warnings)
        self.assertNotIn("## Problem Context", direct_task.prompt)

    def test_balanced_parens_and_non_py_signature_suppression(self) -> None:
        from swe_ai_bench.miner import (
            _IDENT_RE,
            _extract_balanced_parens,
            _non_py_signature_fully_mentioned,
        )

        # Balanced parens with nested parens and string containing ')'
        sample = 'fn(a, inner(b, "x)y"), c) rest'
        res = _extract_balanced_parens(sample, 2)
        self.assertEqual(res, ('a, inner(b, "x)y"), c', 24))
        self.assertEqual(sample[res[1]], ")")
        self.assertIsNone(_extract_balanced_parens("fn(unclosed", 2))

        # Bare Go function names without parameters must NOT be suppressed
        commit_bare = "feat(graph): add DefaultBottomUp and SupportsRef"
        bare_idents = set(_IDENT_RE.findall(commit_bare))
        self.assertFalse(
            _non_py_signature_fully_mentioned(
                "func DefaultBottomUp() Direction",
                "DefaultBottomUp",
                commit_bare,
                bare_idents,
            )
        )
        self.assertFalse(
            _non_py_signature_fully_mentioned(
                "func (g *Graph) SupportsRef(ref ResourceRef, fn func(int) bool) bool",
                "SupportsRef",
                commit_bare,
                bare_idents,
            )
        )

        # Zero-param callable suppressed ONLY when `DefaultBottomUp(` appears in commit_text
        commit_zero_call = "feat(graph): add DefaultBottomUp() helper"
        self.assertTrue(
            _non_py_signature_fully_mentioned(
                "func DefaultBottomUp() Direction",
                "DefaultBottomUp",
                commit_zero_call,
                set(_IDENT_RE.findall(commit_zero_call)),
            )
        )

        # Go method with nested func-typed parameter suppressed when non-ignored params appear
        commit_full = "feat(graph): add SupportsRef taking ResourceRef and callback fn"
        self.assertTrue(
            _non_py_signature_fully_mentioned(
                "func (g *Graph) SupportsRef(ref ResourceRef, fn func(int) bool) bool",
                "SupportsRef",
                commit_full,
                set(_IDENT_RE.findall(commit_full)),
            )
        )

        # Rust method with only &mut self (all modifiers ignored) behaves as zero-param callable
        commit_rust_bare = "feat: add reset"
        self.assertFalse(
            _non_py_signature_fully_mentioned(
                "pub fn reset(&mut self)",
                "reset",
                commit_rust_bare,
                set(_IDENT_RE.findall(commit_rust_bare)),
            )
        )
        commit_rust_call = "feat: add reset()"
        self.assertTrue(
            _non_py_signature_fully_mentioned(
                "pub fn reset(&mut self)",
                "reset",
                commit_rust_call,
                set(_IDENT_RE.findall(commit_rust_call)),
            )
        )

        # Struct/interface field requires BOTH enclosing_type and field name in mentioned_idents
        commit_field_only = "feat: track Version header"
        self.assertFalse(
            _non_py_signature_fully_mentioned(
                'type Options struct: Version string `json:"version"`',
                "Version",
                commit_field_only,
                set(_IDENT_RE.findall(commit_field_only)),
                enclosing_type="Options",
            )
        )
        commit_both = "feat: add Version field to Options"
        self.assertTrue(
            _non_py_signature_fully_mentioned(
                'type Options struct: Version string `json:"version"`',
                "Version",
                commit_both,
                set(_IDENT_RE.findall(commit_both)),
                enclosing_type="Options",
            )
        )

        # Top-level constant/type suppressed when name appears
        self.assertTrue(
            _non_py_signature_fully_mentioned(
                "const DefaultTimeout int",
                "DefaultTimeout",
                "feat: expose DefaultTimeout",
                {"feat", "expose", "DefaultTimeout"},
            )
        )

    def test_format_concise_doc_strips_prefixes_directives_and_truncates(self) -> None:
        from swe_ai_bench.miner import _format_concise_doc

        self.assertEqual(
            _format_concise_doc("//go:generate stringer\n// DefaultBottomUp traverses leaves first. More details here."),
            "DefaultBottomUp traverses leaves first.",
        )
        self.assertEqual(
            _format_concise_doc("/**\n * Parse version v1.2 headers.\n * Extra paragraph.\n */"),
            "Parse version v1.2 headers.",
        )
        self.assertEqual(_format_concise_doc("// nolint:revive"), "")
        self.assertEqual(_format_concise_doc("# type: ignore[misc]\n# noqa: E501"), "")
        self.assertEqual(_format_concise_doc("// eslint-disable-next-line\n// @ts-expect-error"), "")
        self.assertEqual(_format_concise_doc("# pragma: no cover\n# pyright: ignore"), "")

        long_doc = "// " + "A" * 180
        formatted = _format_concise_doc(long_doc)
        self.assertEqual(len(formatted), 140)
        self.assertTrue(formatted.endswith("..."))

    def test_python_ast_extracts_constants_enums_annotated_fields_and_docstrings_safely(self) -> None:
        from swe_ai_bench.miner import _extract_expected_interfaces_with_docs

        # Seed an existing dataclass so we test BOTH new classes and modified existing classes
        seed_sha = _commit_files(
            self.repo_dir,
            {
                "src/config.py": (
                    "from dataclasses import dataclass\n\n"
                    "@dataclass\n"
                    "class ExistingConfig:\n"
                    "    host: str = 'localhost'\n"
                ),
                "tests/test_config.py": "def test_seed():\n    assert True\n",
            },
            "chore: seed existing config",
            timestamp=1700001000,
        )

        commit_sha = _commit_files(
            self.repo_dir,
            {
                "src/config.py": (
                    "from dataclasses import dataclass\n"
                    "from enum import Enum\n\n"
                    "DEFAULT_SECRET_KEY: str = 'super-secret-value-999'\n"
                    "MAX_RETRY_COUNT = 777\n\n"
                    "class RunMode(Enum):\n"
                    "    \"\"\"Execution mode selector. Extra detail ignored.\"\"\"\n"
                    "    STRICT = 'strict-secret'\n"
                    "    RELAXED = 'relaxed-secret'\n\n"
                    "@dataclass\n"
                    "class NewOptions:\n"
                    "    timeout_ms: int = 5000\n\n"
                    "@dataclass\n"
                    "class ExistingConfig:\n"
                    "    host: str = 'localhost'\n"
                    "    retry_limit: int = 3\n\n"
                    "def build_plan(limit: int) -> dict:\n"
                    "    \"\"\"Build an execution plan for the given limit. Second sentence omitted.\"\"\"\n"
                    "    hidden_body_var = limit * 42\n"
                    "    return {'n': hidden_body_var}\n"
                ),
                "tests/test_config.py": (
                    "from src.config import (\n"
                    "    DEFAULT_SECRET_KEY, MAX_RETRY_COUNT, RunMode, NewOptions, ExistingConfig, build_plan\n"
                    ")\n"
                    "def test_contracts():\n"
                    "    assert DEFAULT_SECRET_KEY\n"
                    "    assert MAX_RETRY_COUNT > 0\n"
                    "    assert RunMode.STRICT != RunMode.RELAXED\n"
                    "    opt = NewOptions(timeout_ms=10)\n"
                    "    cfg = ExistingConfig(retry_limit=2)\n"
                    "    assert build_plan(cfg.retry_limit) is not None\n"
                ),
            },
            "feat(config): add runtime config types",
            timestamp=1700001100,
        )

        git_env = _clean_git_env()
        src_diff = _git(self.repo_dir, "diff", "--no-renames", seed_sha, commit_sha, "--", "src/config.py")
        test_diff = _git(self.repo_dir, "diff", "--no-renames", seed_sha, commit_sha, "--", "tests/test_config.py")

        entries = _extract_expected_interfaces_with_docs(
            repo_path=self.repo_dir,
            parent_sha=seed_sha,
            commit_sha=commit_sha,
            src_files=["src/config.py"],
            src_diff=src_diff,
            test_code_diff=test_diff,
            commit_text="feat(config): add runtime config types",
            git_env=git_env,
        )
        by_sig = dict(entries)

        self.assertIn("DEFAULT_SECRET_KEY: str", by_sig)
        self.assertIn("MAX_RETRY_COUNT", by_sig)
        self.assertIn("class RunMode(Enum)", by_sig)
        self.assertEqual(by_sig["class RunMode(Enum)"], "Execution mode selector.")
        self.assertIn("class RunMode: STRICT", by_sig)
        self.assertIn("class RunMode: RELAXED", by_sig)
        self.assertIn("class NewOptions: timeout_ms: int", by_sig)
        self.assertIn("class ExistingConfig: retry_limit: int", by_sig)
        self.assertIn("def build_plan(limit: int) -> dict", by_sig)
        self.assertEqual(by_sig["def build_plan(limit: int) -> dict"], "Build an execution plan for the given limit.")

        # Zero RHS value leaks and zero body leaks
        joined = "\n".join(f"{s} {d}" for s, d in entries)
        self.assertNotIn("super-secret-value-999", joined)
        self.assertNotIn("777", joined)
        self.assertNotIn("strict-secret", joined)
        self.assertNotIn("hidden_body_var", joined)

        # Backward-compatible wrapper returns list[str]
        plain = _extract_expected_interfaces(
            repo_path=self.repo_dir,
            parent_sha=seed_sha,
            commit_sha=commit_sha,
            src_files=["src/config.py"],
            src_diff=src_diff,
            test_code_diff=test_diff,
            commit_text="feat(config): add runtime config types",
            git_env=git_env,
        )
        self.assertEqual(plain, [sig for sig, _ in entries])

    def test_go_ts_rust_java_expanded_contracts_doc_comments_and_fallback(self) -> None:
        from swe_ai_bench.miner import _extract_expected_interfaces_with_docs

        # Go commit: bare names in subject, grouped const, exported struct field + tag, doc-comments, CLI flags
        go_sha = _commit_files(
            self.repo_dir,
            {
                "pkg/graph/order.go": (
                    "package graph\n\n"
                    "// Direction controls traversal order.\n"
                    "type Direction int\n\n"
                    "const (\n"
                    "    // BottomUp visits leaves before parents.\n"
                    "    BottomUp Direction = iota\n"
                    "    TopDown\n"
                    ")\n\n"
                    "type Options struct {\n"
                    "    // Version pins the wire format.\n"
                    "    Version string `json:\"version\"`\n"
                    "    internalSecret string\n"
                    "}\n\n"
                    "// DefaultBottomUp returns the default bottom-up direction. Extra detail.\n"
                    "func DefaultBottomUp() Direction {\n"
                    "    hiddenLocal := BottomUp\n"
                    "    return hiddenLocal\n"
                    "}\n\n"
                    "// SupportsRef reports whether the graph tracks ref.\n"
                    "func (g *Graph) SupportsRef(ref ResourceRef) bool {\n"
                    "    return privateHelper(ref)\n"
                    "}\n"
                ),
                "pkg/graph/order_test.go": (
                    "package graph\nimport \"testing\"\n"
                    "func TestGraph(t *testing.T) {\n"
                    "    _ = []string{\"--check=false\", \"--yes\"}\n"
                    "    opt := Options{Version: \"v1.2.0\"}\n"
                    "    if DefaultBottomUp() != BottomUp || TopDown == BottomUp || !g.SupportsRef(opt.Version) {\n"
                    "        t.Fatalf(\"unexpected --ignored-diag\")\n"
                    "    }\n"
                    "}\n"
                ),
            },
            "feat(graph): add DefaultBottomUp and SupportsRef",
            timestamp=1700002000,
        )

        # Mine end-to-end on the Go commit
        out_dir = self.tmp_dir / "mined_go"
        summary = GitTaskMiner(self.repo_dir).mine_tasks_with_summary(
            output_dir=out_dir,
            config=MineConfig(max_tasks=5, min_src_lines=1, rev_range=f"{self.base_sha}..{go_sha}", strategy="recent"),
        )
        self.assertEqual(len(summary.selected_tasks), 1)
        go_prompt = summary.selected_tasks[0].prompt
        self.assertIn("## Expected Interface", go_prompt)
        self.assertIn(
            "- `func DefaultBottomUp() Direction`: DefaultBottomUp returns the default bottom-up direction.",
            go_prompt,
        )
        self.assertIn(
            "- `func (g *Graph) SupportsRef(ref ResourceRef) bool`: SupportsRef reports whether the graph tracks ref.",
            go_prompt,
        )
        self.assertIn("- `const BottomUp Direction`: BottomUp visits leaves before parents.", go_prompt)
        self.assertIn("- `const TopDown`", go_prompt)
        self.assertIn(
            "- `type Options struct: Version string `json:\"version\"``: Version pins the wire format.",
            go_prompt,
        )
        self.assertIn("## Expected CLI Flags", go_prompt)
        self.assertIn("- `--check=false`", go_prompt)
        self.assertIn("- `--yes`", go_prompt)
        self.assertNotIn("--ignored-diag", go_prompt)
        # Zero body/private leaks
        self.assertNotIn("hiddenLocal", go_prompt)
        self.assertNotIn("privateHelper", go_prompt)
        self.assertNotIn("internalSecret", go_prompt)
        self.assertNotIn("iota", go_prompt)

        # Regression: indented Go function-body locals (var/const/type/func) must NOT be extracted as public contracts
        indented_parent = go_sha
        indented_sha = _commit_files(
            self.repo_dir,
            {
                "pkg/local/runner.go": (
                    "package local\n\n"
                    "func ExecuteJob(input string) string {\n"
                    "\tvar Result string = input\n"
                    "\tconst LocalFlag = 42\n"
                    "\ttype LocalBox struct { Value string }\n"
                    "\treturn Result\n"
                    "}\n"
                ),
                "pkg/local/runner_test.go": (
                    "package local\nimport \"testing\"\n"
                    "func TestExecuteJob(t *testing.T) {\n"
                    "\t// Mention Result, LocalFlag, LocalBox, ExecuteJob in test\n"
                    "\tif ExecuteJob(\"ok\") != \"ok\" { t.Fatal(\"Result LocalFlag LocalBox\") }\n"
                    "}\n"
                ),
            },
            "feat(local): add job executor",
            timestamp=1700002050,
        )
        indented_src_diff = _git(
            self.repo_dir, "diff", "--no-renames", indented_parent, indented_sha, "--", "pkg/local/runner.go"
        )
        indented_test_diff = _git(
            self.repo_dir, "diff", "--no-renames", indented_parent, indented_sha, "--", "pkg/local/runner_test.go"
        )
        indented_entries = _extract_expected_interfaces_with_docs(
            repo_path=self.repo_dir,
            parent_sha=indented_parent,
            commit_sha=indented_sha,
            src_files=["pkg/local/runner.go"],
            src_diff=indented_src_diff,
            test_code_diff=indented_test_diff,
            commit_text="feat(local): add job executor",
            git_env=_clean_git_env(),
        )
        indented_sigs = [sig for sig, _ in indented_entries]
        self.assertEqual(indented_sigs, ["func ExecuteJob(input string) string"])

        # Regression: commit_text-filtered CLI flag deduplication omits flags already mentioned in commit text
        flag_parent = indented_sha
        flag_sha = _commit_files(
            self.repo_dir,
            {
                "pkg/flags/opts.go": "package flags\nfunc ParseOpts(v string) bool { return v != \"\" }\n",
                "pkg/flags/opts_test.go": (
                    "package flags\nimport \"testing\"\n"
                    "func TestParseOpts(t *testing.T) {\n"
                    "\t_ = []string{\"--yes\", \"--check=false\"}\n"
                    "\tif !ParseOpts(\"x\") { t.Fatal(\"fail\") }\n"
                    "}\n"
                ),
            },
            "feat(flags): support --yes flag\n\nAdds confirmation bypass via --yes when running non-interactively.\n",
            timestamp=1700002060,
        )
        flag_summary = GitTaskMiner(self.repo_dir).mine_tasks_with_summary(
            output_dir=self.tmp_dir / "mined_flag_dedup",
            config=MineConfig(max_tasks=5, min_src_lines=1, rev_range=f"{flag_parent}..{flag_sha}", strategy="recent"),
        )
        self.assertEqual(len(flag_summary.selected_tasks), 1)
        flag_prompt = flag_summary.selected_tasks[0].prompt
        self.assertIn("## Expected CLI Flags", flag_prompt)
        cli_section = flag_prompt.split("## Expected CLI Flags", 1)[1].split("## Instructions", 1)[0]
        self.assertIn("- `--check=false`", cli_section)
        self.assertNotIn("- `--yes`", cli_section)

        # TypeScript & Rust commit with interface/struct fields + enum + doc comments
        poly_parent = flag_sha
        poly_sha = _commit_files(
            self.repo_dir,
            {
                "web/types.ts": (
                    "/** Exported status values. */\n"
                    "export const enum JobStatus { Ready = 1 }\n"
                    "export interface ClientConfig {\n"
                    "  // Maximum wait in ms.\n"
                    "  readonly timeoutMs?: number;\n"
                    "}\n"
                ),
                "crates/core/src/lib.rs": (
                    "/// Retry cap constant.\n"
                    "pub const MAX_RETRIES: usize = 5;\n"
                    "pub struct RunnerConfig {\n"
                    "    /// Worker thread count.\n"
                    "    pub workers: usize,\n"
                    "    secret_token: String,\n"
                    "}\n"
                ),
                "web/types.test.ts": (
                    "test('cfg', () => {\n"
                    "  const s = JobStatus.Ready;\n"
                    "  const c: ClientConfig = { timeoutMs: 100 };\n"
                    "});\n"
                ),
                "crates/core/src/lib_test.rs": (
                    "#[test]\nfn check() { let _ = (MAX_RETRIES, RunnerConfig { workers: 2 }); }\n"
                ),
            },
            "feat: add polyglot configs",
            timestamp=1700002100,
        )
        git_env = _clean_git_env()
        ts_diff = _git(self.repo_dir, "diff", "--no-renames", poly_parent, poly_sha, "--", "web/types.ts")
        ts_test = _git(self.repo_dir, "diff", "--no-renames", poly_parent, poly_sha, "--", "web/types.test.ts")
        ts_entries = dict(
            _extract_expected_interfaces_with_docs(
                repo_path=self.repo_dir,
                parent_sha=poly_parent,
                commit_sha=poly_sha,
                src_files=["web/types.ts"],
                src_diff=ts_diff,
                test_code_diff=ts_test,
                commit_text="feat: add polyglot configs",
                git_env=git_env,
            )
        )
        self.assertIn("export const enum JobStatus", ts_entries)
        self.assertEqual(ts_entries["export const enum JobStatus"], "Exported status values.")
        self.assertIn("interface ClientConfig: readonly timeoutMs?: number", ts_entries)
        self.assertEqual(ts_entries["interface ClientConfig: readonly timeoutMs?: number"], "Maximum wait in ms.")

        rs_diff = _git(self.repo_dir, "diff", "--no-renames", poly_parent, poly_sha, "--", "crates/core/src/lib.rs")
        rs_test = _git(
            self.repo_dir, "diff", "--no-renames", poly_parent, poly_sha, "--", "crates/core/src/lib_test.rs"
        )
        rs_entries = dict(
            _extract_expected_interfaces_with_docs(
                repo_path=self.repo_dir,
                parent_sha=poly_parent,
                commit_sha=poly_sha,
                src_files=["crates/core/src/lib.rs"],
                src_diff=rs_diff,
                test_code_diff=rs_test,
                commit_text="feat: add polyglot configs",
                git_env=git_env,
            )
        )
        self.assertIn("pub const MAX_RETRIES: usize", rs_entries)
        self.assertEqual(rs_entries["pub const MAX_RETRIES: usize"], "Retry cap constant.")
        self.assertIn("pub struct RunnerConfig: pub workers: usize", rs_entries)
        self.assertEqual(rs_entries["pub struct RunnerConfig: pub workers: usize"], "Worker thread count.")
        self.assertFalse(any("secret_token" in sig for sig in rs_entries))

        # Graceful fallback when _git_show_file returns None or raises OSError
        with patch("swe_ai_bench.miner._git_show_file", return_value=None):
            fallback_entries = _extract_expected_interfaces_with_docs(
                repo_path=self.repo_dir,
                parent_sha=poly_parent,
                commit_sha=poly_sha,
                src_files=["crates/core/src/lib.rs"],
                src_diff=rs_diff,
                test_code_diff=rs_test,
                commit_text="feat: add polyglot configs",
                git_env=git_env,
            )
        self.assertIn(("pub const MAX_RETRIES: usize", ""), fallback_entries)

        with patch("swe_ai_bench.miner._git_show_file", side_effect=OSError("io fail")):
            fallback_err = _extract_expected_interfaces_with_docs(
                repo_path=self.repo_dir,
                parent_sha=poly_parent,
                commit_sha=poly_sha,
                src_files=["crates/core/src/lib.rs"],
                src_diff=rs_diff,
                test_code_diff=rs_test,
                commit_text="feat: add polyglot configs",
                git_env=git_env,
            )
        self.assertIn(("pub const MAX_RETRIES: usize", ""), fallback_err)

    def test_extract_cli_flags_and_contract_literals_filtering(self) -> None:
        from swe_ai_bench.miner import (
            _cli_flag_mentioned,
            _extract_test_cli_flags,
            _extract_test_contract_literals,
        )

        test_diff = (
            "diff --git a/pkg/cli_test.go b/pkg/cli_test.go\n"
            "+++ b/pkg/cli_test.go\n"
            "@@ -0,0 +1,20 @@\n"
            "+package cli\n"
            "+import \"strings\"\n"
            "+func TestModelsCLI(t *testing.T) {\n"
            "+    // comment mentioning --comment-flag and \"ignored comment phrase\"\n"
            "+    args := []string{\"--check=false\", \"--yes\", \"--a\", \"--bad-\", \"----\", \"foo--bar\"}\n"
            "+    t.Run(\"subtest title should be ignored\", func(t *testing.T) {\n"
            "+        assert.Equal(t, \"v1.5.0\", ver)\n"
            "+        if !strings.Contains(out, \"configured (not probed)\") {\n"
            "+            t.Fatalf(\"missing --diag-flag and diagnostic failure text\")\n"
            "+        }\n"
            "+        assert \"strict mode enabled\" in out\n"
            "+        assert url == \"https://example.com/status page\"\n"
            "+        assert msg == \"failed with %s error\"\n"
            "+        assert path == \"./fixtures/sample.json fixture\"\n"
            "+        assert full == \"/etc/app.conf setting\"\n"
            "+        assert short == \"a b\"\n"
            "+    })\n"
            "+}\n"
        )

        flags = _extract_test_cli_flags(test_diff)
        self.assertEqual(flags, ["--check=false", "--yes"])
        self.assertTrue(_cli_flag_mentioned("--check=false", "Use `--check=false` to skip probing."))
        self.assertFalse(_cli_flag_mentioned("--check", "Use `--check-all` instead."))

        literals = _extract_test_contract_literals(test_diff)
        self.assertEqual(literals, ["v1.5.0", "configured (not probed)", "strict mode enabled"])

        # Prompt text rendering for doc-annotated interfaces and CLI flags
        rendered = _build_prompt_text(
            subject="feat: wire flags",
            stripped_body="Support offline mode.",
            src_files=["pkg/cli.go"],
            prompt_hints="dir",
            expected_interfaces=[("func Run() error", "Execute command."), ("const DefaultMode", "")],
            expected_cli_flags=["--check=false", "--yes"],
        )
        self.assertIn("- `func Run() error`: Execute command.", rendered)
        self.assertIn("- `const DefaultMode`\n", rendered)
        self.assertIn("## Expected CLI Flags", rendered)
        self.assertIn("- `--check=false`", rendered)
        self.assertIn("- `--yes`", rendered)


class TestLayer3PromptReadinessAndGuard(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="swe_prompt_quality_l3_"))
        self.repo_dir = self.tmp_dir / "repo"
        _init_repo(self.repo_dir)
        self.base_sha = _commit_files(
            self.repo_dir,
            {"README.md": "# Readiness test repo\n"},
            "chore: init",
            timestamp=1700010000,
        )

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_assess_prompt_readiness_tiers_exact_gaps_and_caps_at_10(self) -> None:
        from swe_ai_bench.miner import _assess_prompt_readiness

        # Ready: phrase match is case-insensitive, version match is exact, CLI flag matches boundary
        ready_prompt = (
            "# Task: add status check\n\n"
            "## Problem Context\n"
            "Outputs CONFIGURED (NOT PROBED) for version v1.5.0 when `--check=false` is passed.\n"
        )
        quality, gaps = _assess_prompt_readiness(
            prompt_text=ready_prompt,
            warnings=[],
            test_cli_flags=["--check=false"],
            test_contract_literals=["v1.5.0", "configured (not probed)"],
        )
        self.assertEqual((quality, gaps), ("ready", []))

        # Exact version match is case-sensitive: "V1.5.0" must NOT satisfy "v1.5.0"
        q_ver, g_ver = _assess_prompt_readiness(
            prompt_text="Supports V1.5.0 only.",
            warnings=[],
            test_cli_flags=[],
            test_contract_literals=["v1.5.0"],
        )
        self.assertEqual(q_ver, "needs_review")
        self.assertEqual(g_ver, ["missing_test_literal: v1.5.0"])

        # Needs review: sparse warning + missing flag + missing literal
        q_bad, g_bad = _assess_prompt_readiness(
            prompt_text="# Task: update cli\n",
            warnings=["sparse_commit_message"],
            test_cli_flags=["--check=false"],
            test_contract_literals=["configured (not probed)", "v2.0.0"],
        )
        self.assertEqual(q_bad, "needs_review")
        self.assertEqual(
            g_bad,
            [
                "sparse_commit_message: commit and enclosing merge have no descriptive body",
                "missing_cli_flag: --check=false",
                "missing_test_literal: configured (not probed)",
                "missing_test_literal: v2.0.0",
            ],
        )

        # Cap at 10 gaps
        many_lits = [f"behavioral phrase number {i}" for i in range(15)]
        q_cap, g_cap = _assess_prompt_readiness(
            prompt_text="# Task: minimal\n",
            warnings=["sparse_commit_message"],
            test_cli_flags=["--dry-run", "--verbose"],
            test_contract_literals=many_lits,
        )
        self.assertEqual(q_cap, "needs_review")
        self.assertEqual(len(g_cap), 10)
        self.assertEqual(
            g_cap[0],
            "sparse_commit_message: commit and enclosing merge have no descriptive body",
        )

    def test_mine_tasks_require_ready_meta_v15_and_summary_quality_column(self) -> None:
        from swe_ai_bench.miner import REJECTION_REASON_KEYS

        self.assertIn("prompt_not_ready", REJECTION_REASON_KEYS)

        # Commit A: rich body mentioning behavioral literal -> ready (prompt_source="mined")
        ready_sha = _commit_files(
            self.repo_dir,
            {
                "src/status.py": (
                    "def format_status(probed: bool) -> str:\n"
                    "    return 'probed ok' if probed else 'configured (not probed)'\n"
                ),
                "tests/test_status.py": (
                    "from src.status import format_status\n"
                    "def test_format_status():\n"
                    "    assert format_status(False) == 'configured (not probed)'\n"
                ),
            },
            "feat(status): format offline status\n\n"
            "Return 'configured (not probed)' when probing is skipped.\n",
            timestamp=1700010100,
        )

        # Commit B: empty body with asserted literal -> needs_review
        unready_sha = _commit_files(
            self.repo_dir,
            {
                "src/probe.py": (
                    "def probe_state() -> str:\n"
                    "    return 'configured (not probed)'\n"
                ),
                "tests/test_probe.py": (
                    "from src.probe import probe_state\n"
                    "def test_probe_state():\n"
                    "    assert probe_state() == 'configured (not probed)'\n"
                ),
            },
            "feat(probe): add probe state",
            timestamp=1700010200,
        )

        # Commit C: PR branch commit with empty body whose enclosing merge PR supplies the literal -> ready + mined_with_merge_pr
        _git(self.repo_dir, "checkout", "-b", "feat/pr-ready")
        pr_sha = _commit_files(
            self.repo_dir,
            {
                "src/health.py": "def health_msg() -> str:\n    return 'service ready now'\n",
                "tests/test_health.py": (
                    "from src.health import health_msg\n"
                    "def test_health_msg():\n"
                    "    assert health_msg() == 'service ready now'\n"
                ),
            },
            "feat(health): report service health",
            timestamp=1700010300,
        )
        _git(self.repo_dir, "checkout", "main")
        _git(
            self.repo_dir,
            "merge",
            "--no-ff",
            "feat/pr-ready",
            "-m",
            "Merge pull request #7 from org/feat/pr-ready\n\nReturns 'service ready now' for healthy probes.\n",
            env_extra={"GIT_AUTHOR_DATE": "1700010400 +0000", "GIT_COMMITTER_DATE": "1700010400 +0000"},
        )

        # 1. Default mine-tasks includes all 3, populates TaskSpec/Summary readiness & 14-key meta.json
        out_all = self.tmp_dir / "out_all"
        summary_all = GitTaskMiner(self.repo_dir).mine_tasks_with_summary(
            output_dir=out_all,
            config=MineConfig(max_tasks=10, min_src_lines=1, strategy="recent"),
        )
        by_sha = {
            m.commit_sha: (t, m)
            for t, m in zip(summary_all.selected_tasks, summary_all.selected_summaries)
        }
        self.assertEqual(set(by_sha.keys()), {ready_sha, unready_sha, pr_sha})

        t_ready, m_ready = by_sha[ready_sha]
        self.assertEqual(t_ready.prompt_quality, "ready")
        self.assertEqual(t_ready.prompt_gaps, [])
        self.assertEqual(m_ready.prompt_quality, "ready")
        self.assertEqual(m_ready.prompt_gaps, ())
        meta_ready = json.loads((out_all / m_ready.task_id / "meta.json").read_text(encoding="utf-8"))
        self.assertEqual(meta_ready["prompt_quality"], "ready")
        self.assertEqual(meta_ready["prompt_gaps"], [])
        self.assertEqual(meta_ready["prompt_source"], "mined")
        self.assertIsNone(meta_ready["prompt_synthesizer"])

        t_pr, m_pr = by_sha[pr_sha]
        self.assertEqual(t_pr.prompt_quality, "ready")
        meta_pr = json.loads((out_all / m_pr.task_id / "meta.json").read_text(encoding="utf-8"))
        self.assertEqual(meta_pr["prompt_source"], "mined_with_merge_pr")
        self.assertIsNone(meta_pr["prompt_synthesizer"])

        t_unready, m_unready = by_sha[unready_sha]
        self.assertEqual(t_unready.prompt_quality, "needs_review")
        self.assertTrue(any("sparse_commit_message" in g for g in t_unready.prompt_gaps))
        self.assertTrue(any("configured (not probed)" in g for g in t_unready.prompt_gaps))
        self.assertEqual(m_unready.prompt_quality, "needs_review")
        self.assertEqual(list(m_unready.prompt_gaps), t_unready.prompt_gaps)

        # 2. --require-ready excludes Commit B and increments rejection_counts["prompt_not_ready"]
        out_req = self.tmp_dir / "out_req"
        summary_req = GitTaskMiner(self.repo_dir).mine_tasks_with_summary(
            output_dir=out_req,
            config=MineConfig(max_tasks=10, min_src_lines=1, strategy="recent", require_ready=True),
        )
        req_shas = {m.commit_sha for m in summary_req.selected_summaries}
        self.assertEqual(req_shas, {ready_sha, pr_sha})
        self.assertEqual(summary_req.rejection_counts["prompt_not_ready"], 1)

        # 3. CLI mine-tasks --require-ready outputs Quality column and prompt_not_ready rejection
        cli_out = self.tmp_dir / "cli_req_out"
        stdout_buf = io.StringIO()
        with patch("sys.stdout", stdout_buf):
            rc = cli_main(
                [
                    "mine-tasks",
                    "--repo",
                    str(self.repo_dir),
                    "--output",
                    str(cli_out),
                    "--require-ready",
                    "--min-lines",
                    "1",
                    "--no-refine",
                ]
            )
        self.assertEqual(rc, 0)
        cli_txt = stdout_buf.getvalue()
        self.assertIn(
            "Task ID | SHA | Category | Difficulty | Files/LOC | Verified | Quality | Warnings",
            cli_txt,
        )
        self.assertIn("| ready |", cli_txt)
        self.assertIn("prompt_not_ready: 1", cli_txt)

    def test_task_loader_reads_v15_and_defaults_legacy_unknown(self) -> None:
        tasks_dir = self.tmp_dir / "loader_tasks"

        # 1. v1.5.0 needs_review task
        t1 = tasks_dir / "TASK-001"
        t1.mkdir(parents=True)
        (t1 / "base_commit.txt").write_text(f"{self.base_sha}\n", encoding="utf-8")
        (t1 / "prompt.md").write_text("# Task 1\n", encoding="utf-8")
        (t1 / "meta.json").write_text(
            json.dumps(
                {
                    "short_id": "TASK-001",
                    "prompt_quality": "needs_review",
                    "prompt_gaps": ["sparse_commit_message: commit and enclosing merge have no descriptive body"],
                }
            ),
            encoding="utf-8",
        )

        # 2. Legacy 10-key meta.json (no prompt_quality)
        t2 = tasks_dir / "TASK-002"
        t2.mkdir(parents=True)
        (t2 / "base_commit.txt").write_text(f"{self.base_sha}\n", encoding="utf-8")
        (t2 / "prompt.md").write_text("# Task 2\n", encoding="utf-8")
        (t2 / "meta.json").write_text(json.dumps({"short_id": "TASK-002", "title": "Legacy"}), encoding="utf-8")

        # 3. Missing meta.json
        t3 = tasks_dir / "TASK-003"
        t3.mkdir(parents=True)
        (t3 / "base_commit.txt").write_text(f"{self.base_sha}\n", encoding="utf-8")
        (t3 / "prompt.md").write_text("# Task 3\n", encoding="utf-8")

        # 4. Corrupt meta.json
        t4 = tasks_dir / "TASK-004"
        t4.mkdir(parents=True)
        (t4 / "base_commit.txt").write_text(f"{self.base_sha}\n", encoding="utf-8")
        (t4 / "prompt.md").write_text("# Task 4\n", encoding="utf-8")
        (t4 / "meta.json").write_text("{not-json", encoding="utf-8")

        loaded = {t.task_id: t for t in TaskLoader.load_tasks(tasks_dir)}
        self.assertEqual(loaded["TASK-001"].prompt_quality, "needs_review")
        self.assertEqual(
            loaded["TASK-001"].prompt_gaps,
            ["sparse_commit_message: commit and enclosing merge have no descriptive body"],
        )
        for legacy_id in ("TASK-002", "TASK-003", "TASK-004"):
            self.assertEqual(loaded[legacy_id].prompt_quality, "unknown")
            self.assertEqual(loaded[legacy_id].prompt_gaps, [])

    def test_orchestrator_strict_tasks_and_cli_run_warning_vs_strict_and_legacy(self) -> None:
        from swe_ai_bench.miner import assess_suite_readiness, format_readiness_warning

        t_ready = TaskSpec(task_id="TASK-001", base_commit=self.base_sha, prompt="# Ready", prompt_quality="ready")
        t_bad = TaskSpec(
            task_id="TASK-002",
            base_commit=self.base_sha,
            prompt="# Unready",
            prompt_quality="needs_review",
            prompt_gaps=["sparse_commit_message: commit and enclosing merge have no descriptive body"],
        )
        t_legacy = TaskSpec(task_id="TASK-003", base_commit=self.base_sha, prompt="# Legacy")
        self.assertEqual(t_legacy.prompt_quality, "unknown")
        self.assertEqual(t_legacy.prompt_gaps, [])

        flagged = assess_suite_readiness([t_ready, t_bad, t_legacy])
        self.assertEqual(
            flagged,
            [("TASK-002", ["sparse_commit_message: commit and enclosing merge have no descriptive body"])],
        )
        warn_text = format_readiness_warning(flagged, Path("/tmp/demo_tasks"))
        self.assertIn("TASK-002", warn_text)
        self.assertIn("sparse_commit_message", warn_text)
        self.assertIn("swe-ai-bench refine-tasks --tasks-dir /tmp/demo_tasks --only-needs-review", warn_text)

        matrix = [MatrixEntry(tool="antigravity", model="gemini-4-neon-medium")]

        # 1. BenchmarkOrchestrator(strict_tasks=True) raises ValueError with zero sandbox/adapter calls
        with patch("swe_ai_bench.runner.WorktreeSandbox") as mock_sb, patch(
            "swe_ai_bench.runner.create_adapter"
        ) as mock_adp:
            with self.assertRaises(ValueError) as ctx:
                BenchmarkOrchestrator(
                    repo_path=self.repo_dir,
                    tasks=[t_ready, t_bad],
                    matrix=matrix,
                    output_dir=self.tmp_dir / "res_strict",
                    tasks_dir=self.tmp_dir / "tdir",
                    strict_tasks=True,
                )
            self.assertIn("TASK-002", str(ctx.exception))
            self.assertIn("swe-ai-bench refine-tasks", str(ctx.exception))
            mock_sb.assert_not_called()
            mock_adp.assert_not_called()

        # 2. BenchmarkOrchestrator(strict_tasks=False) does NOT print any warning itself
        err_buf = io.StringIO()
        out_buf = io.StringIO()
        with patch("sys.stderr", err_buf), patch("sys.stdout", out_buf):
            BenchmarkOrchestrator(
                repo_path=self.repo_dir,
                tasks=[t_ready, t_bad],
                matrix=matrix,
                output_dir=self.tmp_dir / "res_nonstrict",
                strict_tasks=False,
            )
        self.assertEqual(err_buf.getvalue(), "")
        self.assertEqual(out_buf.getvalue(), "")

        # Prepare on-disk tasks directory with TASK-001 (ready) and TASK-002 (needs_review)
        suite_dir = self.tmp_dir / "suite_tasks"
        for tid, qual, gaps in (
            ("TASK-001", "ready", []),
            ("TASK-002", "needs_review", ["missing_test_literal: configured (not probed)"]),
        ):
            d = suite_dir / tid
            d.mkdir(parents=True)
            (d / "base_commit.txt").write_text(f"{self.base_sha}\n", encoding="utf-8")
            (d / "prompt.md").write_text(f"# {tid}\n", encoding="utf-8")
            (d / "meta.json").write_text(
                json.dumps({"short_id": tid, "prompt_quality": qual, "prompt_gaps": gaps}),
                encoding="utf-8",
            )

        # 3. CLI run --strict-tasks exits 2, prints Error: to stderr, zero WorktreeSandbox/adapter calls
        err_strict = io.StringIO()
        with patch("sys.stderr", err_strict), patch("swe_ai_bench.runner.WorktreeSandbox") as mock_sb, patch(
            "swe_ai_bench.runner.create_adapter"
        ) as mock_adp, patch.object(BenchmarkOrchestrator, "run_all") as mock_run_all:
            rc_strict = cli_main(
                [
                    "run",
                    "--repo",
                    str(self.repo_dir),
                    "--tasks-dir",
                    str(suite_dir),
                    "--output-dir",
                    str(self.tmp_dir / "cli_strict_res"),
                    "--strict-tasks",
                ]
            )
        self.assertEqual(rc_strict, 2)
        self.assertIn("Error:", err_strict.getvalue())
        self.assertIn("TASK-002", err_strict.getvalue())
        self.assertIn("swe-ai-bench refine-tasks", err_strict.getvalue())
        mock_sb.assert_not_called()
        mock_adp.assert_not_called()
        mock_run_all.assert_not_called()

        # 4. Default CLI run prints single [Warning] on stderr and proceeds
        err_warn = io.StringIO()
        out_warn = io.StringIO()
        with patch("sys.stderr", err_warn), patch("sys.stdout", out_warn), patch.object(
            BenchmarkOrchestrator, "run_all", return_value=[]
        ) as mock_run_all:
            rc_warn = cli_main(
                [
                    "run",
                    "--repo",
                    str(self.repo_dir),
                    "--tasks-dir",
                    str(suite_dir),
                    "--output-dir",
                    str(self.tmp_dir / "cli_warn_res"),
                ]
            )
        self.assertEqual(rc_warn, 0)
        self.assertEqual(err_warn.getvalue().count("[Warning]"), 1)
        self.assertIn("TASK-002", err_warn.getvalue())
        mock_run_all.assert_called_once()

        # 5. CLI run --strict-tasks with legacy unknown task folder proceeds with zero warnings
        legacy_dir = self.tmp_dir / "legacy_suite"
        ld = legacy_dir / "TASK-LEGACY"
        ld.mkdir(parents=True)
        (ld / "base_commit.txt").write_text(f"{self.base_sha}\n", encoding="utf-8")
        (ld / "prompt.md").write_text("# Legacy task\n", encoding="utf-8")
        err_leg = io.StringIO()
        out_leg = io.StringIO()
        with patch("sys.stderr", err_leg), patch("sys.stdout", out_leg), patch.object(
            BenchmarkOrchestrator, "run_all", return_value=[]
        ) as mock_run_leg:
            rc_leg = cli_main(
                [
                    "run",
                    "--repo",
                    str(self.repo_dir),
                    "--tasks-dir",
                    str(legacy_dir),
                    "--output-dir",
                    str(self.tmp_dir / "cli_leg_res"),
                    "--strict-tasks",
                ]
            )
        self.assertEqual(rc_leg, 0)
        self.assertEqual(err_leg.getvalue(), "")
        mock_run_leg.assert_called_once()

        # 6. CLI run --strict-tasks auto-mining a needs_review commit blocks with exit 2
        _commit_files(
            self.repo_dir,
            {
                "src/auto_unready.py": (
                    "def auto_val() -> str:\n"
                    "    mode = 'configured (not probed)'\n"
                    "    prefix = 'status:'\n"
                    "    label = prefix + mode\n"
                    "    return mode\n"
                ),
                "tests/test_auto_unready.py": (
                    "from src.auto_unready import auto_val\n"
                    "def test_auto_val():\n"
                    "    assert auto_val() == 'configured (not probed)'\n"
                ),
            },
            "feat: auto unready",
            timestamp=1700010500,
        )
        empty_tasks_dir = self.tmp_dir / "auto_mine_empty_tasks"
        err_auto = io.StringIO()
        out_auto = io.StringIO()
        with patch("sys.stderr", err_auto), patch("sys.stdout", out_auto), patch.object(
            BenchmarkOrchestrator, "run_all"
        ) as mock_run_auto:
            rc_auto = cli_main(
                [
                    "run",
                    "--repo",
                    str(self.repo_dir),
                    "--tasks-dir",
                    str(empty_tasks_dir),
                    "--output-dir",
                    str(self.tmp_dir / "cli_auto_res"),
                    "--strict-tasks",
                ]
            )
        self.assertEqual(rc_auto, 2)
        self.assertIn("Error:", err_auto.getvalue())
        mock_run_auto.assert_not_called()


class TestRefineTasksCLI(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="swe_refine_cli_"))
        self.tasks_dir = self.tmp_dir / "tasks"
        self.tasks_dir.mkdir(parents=True)
        for tid, quality in (("TASK-001", "ready"), ("TASK-002", "needs_review")):
            tdir = self.tasks_dir / tid
            tdir.mkdir()
            (tdir / "base_commit.txt").write_text("0" * 40 + "\n", encoding="utf-8")
            (tdir / "prompt.md").write_text(f"# Task: {tid}\n", encoding="utf-8")
            (tdir / "meta.json").write_text(
                json.dumps(
                    {
                        "short_id": tid,
                        "prompt_quality": quality,
                        "prompt_gaps": [] if quality == "ready" else ["sparse_commit_message: empty"],
                        "prompt_source": "mined",
                        "prompt_synthesizer": None,
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            (tdir / "test_patch.diff").write_text("", encoding="utf-8")
            (tdir / "ground_truth.diff").write_text("", encoding="utf-8")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_refine_tasks_parser_defaults_and_all_flags(self) -> None:
        parser = build_parser()
        ns_def = parser.parse_args(["refine-tasks"])
        self.assertEqual(ns_def.subcommand, "refine-tasks")
        self.assertEqual(ns_def.tasks_dir, Path(".evals/tasks"))
        self.assertEqual(ns_def.tool, "antigravity")
        self.assertEqual(ns_def.model, "gemini-4-neon-high")
        self.assertIsNone(ns_def.command_template)
        self.assertIsNone(ns_def.argv)
        self.assertFalse(ns_def.only_needs_review)
        self.assertEqual(ns_def.task_id, [])
        self.assertEqual(ns_def.timeout, 180)
        self.assertEqual(ns_def.max_retries, 1)
        self.assertFalse(ns_def.dry_run)
        self.assertFalse(ns_def.fail_on_error)

        ns_full = parser.parse_args(
            [
                "refine-tasks",
                "--tasks-dir",
                str(self.tasks_dir),
                "--tool",
                "template",
                "--model",
                "demo-model",
                "--argv",
                "python3",
                "--argv=-c",
                "--only-needs-review",
                "--task-id",
                "TASK-001",
                "--task-id",
                "TASK-002",
                "--timeout",
                "60",
                "--max-retries",
                "2",
                "--dry-run",
                "--fail-on-error",
            ]
        )
        self.assertEqual(ns_full.tasks_dir, self.tasks_dir)
        self.assertEqual(ns_full.tool, "template")
        self.assertEqual(ns_full.model, "demo-model")
        self.assertEqual(ns_full.argv, ["python3", "-c"])
        self.assertTrue(ns_full.only_needs_review)
        self.assertEqual(ns_full.task_id, ["TASK-001", "TASK-002"])
        self.assertEqual(ns_full.timeout, 60)
        self.assertEqual(ns_full.max_retries, 2)
        self.assertTrue(ns_full.dry_run)
        self.assertTrue(ns_full.fail_on_error)

    def test_refine_tasks_validation_errors_exit_2_without_adapter_calls(self) -> None:
        bad_cases = [
            ["refine-tasks", "--tasks-dir", str(self.tmp_dir / "missing_dir"), "--model", "m"],
            ["refine-tasks", "--tasks-dir", str(self.tasks_dir), "--model", ""],
            ["refine-tasks", "--tasks-dir", str(self.tasks_dir), "--model", "   "],
            ["refine-tasks", "--tasks-dir", str(self.tasks_dir), "--model", "m", "--max-retries", "4"],
            ["refine-tasks", "--tasks-dir", str(self.tasks_dir), "--model", "m", "--max-retries", "-1"],
            ["refine-tasks", "--tasks-dir", str(self.tasks_dir), "--model", "m", "--timeout", "0"],
            ["refine-tasks", "--tasks-dir", str(self.tasks_dir), "--model", "m", "--timeout", "86401"],
            ["refine-tasks", "--tasks-dir", str(self.tasks_dir), "--tool", "unsupported-cli", "--model", "m"],
            ["refine-tasks", "--tasks-dir", str(self.tasks_dir), "--tool", "unsupported-cli", "--dry-run"],
            [
                "refine-tasks",
                "--tasks-dir",
                str(self.tasks_dir),
                "--tool",
                "template",
                "--model",
                "m",
                "--command-template",
                "echo {prompt}",
                "--argv",
                "echo",
            ],
            ["refine-tasks", "--tasks-dir", str(self.tasks_dir), "--model", "m", "--task-id", "../escape"],
        ]
        for argv in bad_cases:
            err_buf = io.StringIO()
            with self.subTest(argv=argv):
                with patch("sys.stderr", err_buf):
                    rc = cli_main(argv)
                self.assertEqual(rc, 2)
                self.assertIn("Error:", err_buf.getvalue())

    def test_refine_tasks_dry_run_only_needs_review_and_exit_codes_0_and_1(self) -> None:
        from swe_ai_bench.cli import _format_refine_summary

        # 1. --dry-run exits 0, writes 0 files, prints [DRY RUN] preview table
        out_dry = io.StringIO()
        with patch("sys.stdout", out_dry):
            rc_dry = cli_main(
                [
                    "refine-tasks",
                    "--tasks-dir",
                    str(self.tasks_dir),
                    "--only-needs-review",
                    "--dry-run",
                ]
            )
        self.assertEqual(rc_dry, 0)
        dry_txt = out_dry.getvalue()
        self.assertIn("[DRY RUN]", dry_txt)
        self.assertIn("Task ID | Status | Attempts | Quality | Notes", dry_txt)
        self.assertIn("TASK-001 | skipped", dry_txt)
        self.assertIn("TASK-002 | dry_run", dry_txt)
        self.assertFalse((self.tasks_dir / "TASK-002" / "prompt.raw.md").exists())

        # 2. All skipped (--only-needs-review targeting TASK-001 which is already ready) -> exit 0
        out_skip = io.StringIO()
        with patch("sys.stdout", out_skip):
            rc_skip = cli_main(
                [
                    "refine-tasks",
                    "--tasks-dir",
                    str(self.tasks_dir),
                    "--task-id",
                    "TASK-001",
                    "--only-needs-review",
                    "--model",
                    "demo-model",
                ]
            )
        self.assertEqual(rc_skip, 0)
        self.assertIn("skipped=1", out_skip.getvalue())

        # 3. Partial success (1 refined, 1 failed): exit 0 without --fail-on-error, exit 1 with --fail-on-error
        partial_summary = RefineSummary(
            tasks_dir=self.tasks_dir,
            tool="antigravity",
            model="demo-model",
            results=[
                TaskRefineResult(task_id="TASK-001", status="refined", attempts=1, prompt_quality="ready"),
                TaskRefineResult(
                    task_id="TASK-002",
                    status="failed",
                    attempts=2,
                    prompt_quality="needs_review",
                    violations=("structure:missing_section",),
                    error="gate failed",
                ),
            ],
        )
        formatted = _format_refine_summary(partial_summary, dry_run=False)
        self.assertIn("Task ID | Status | Attempts | Quality | Notes", formatted)
        self.assertIn("refined=1", formatted)
        self.assertIn("failed=1", formatted)
        self.assertIn("TASK-002 | failed | 2 | needs_review", formatted)

        out_partial = io.StringIO()
        with patch("sys.stdout", out_partial), patch.object(
            TaskPromptRefiner, "refine_tasks", return_value=partial_summary
        ):
            rc_partial = cli_main(["refine-tasks", "--tasks-dir", str(self.tasks_dir), "--model", "demo-model"])
        self.assertEqual(rc_partial, 0)

        out_strict = io.StringIO()
        with patch("sys.stdout", out_strict), patch.object(
            TaskPromptRefiner, "refine_tasks", return_value=partial_summary
        ):
            rc_strict = cli_main(
                [
                    "refine-tasks",
                    "--tasks-dir",
                    str(self.tasks_dir),
                    "--model",
                    "demo-model",
                    "--fail-on-error",
                ]
            )
        self.assertEqual(rc_strict, 1)

        # 4. All attempted tasks failed -> exit 1 even without --fail-on-error
        all_failed_summary = RefineSummary(
            tasks_dir=self.tasks_dir,
            tool="antigravity",
            model="demo-model",
            results=[
                TaskRefineResult(
                    task_id="TASK-002",
                    status="failed",
                    attempts=2,
                    prompt_quality="needs_review",
                    error="timeout",
                )
            ],
        )
        out_fail = io.StringIO()
        with patch("sys.stdout", out_fail), patch.object(
            TaskPromptRefiner, "refine_tasks", return_value=all_failed_summary
        ):
            rc_fail = cli_main(["refine-tasks", "--tasks-dir", str(self.tasks_dir), "--model", "demo-model"])
        self.assertEqual(rc_fail, 1)

        # 5. All attempted succeeded -> exit 0
        all_ok_summary = RefineSummary(
            tasks_dir=self.tasks_dir,
            tool="antigravity",
            model="demo-model",
            results=[
                TaskRefineResult(task_id="TASK-002", status="refined", attempts=1, prompt_quality="ready")
            ],
        )
        out_ok = io.StringIO()
        with patch("sys.stdout", out_ok), patch.object(
            TaskPromptRefiner, "refine_tasks", return_value=all_ok_summary
        ):
            rc_ok = cli_main(["refine-tasks", "--tasks-dir", str(self.tasks_dir), "--model", "demo-model"])
        self.assertEqual(rc_ok, 0)

        # 6. A1.3: omitting --tool and --model resolves antigravity / gemini-4-neon-high and exits 0 in --dry-run
        out_default_dry = io.StringIO()
        with patch("sys.stdout", out_default_dry):
            rc_default_dry = cli_main(["refine-tasks", "--tasks-dir", str(self.tasks_dir), "--dry-run"])
        self.assertEqual(rc_default_dry, 0)
        self.assertIn("tool=antigravity", out_default_dry.getvalue())
        self.assertIn("model=gemini-4-neon-high", out_default_dry.getvalue())


class TestAmendmentA1Calibration(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="swe_prompt_quality_a1_"))
        self.repo_dir = self.tmp_dir / "repo"
        _init_repo(self.repo_dir)
        self.base_sha = _commit_files(
            self.repo_dir,
            {"README.md": "# A1 repo\n"},
            "chore: init",
            timestamp=1700020000,
        )

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_a1_1_ground_truth_backed_literals_drop_test_only_fixtures_with_fallback(self) -> None:
        from swe_ai_bench.miner import _extract_test_contract_literals

        test_diff = (
            "diff --git a/pkg/cli_test.go b/pkg/cli_test.go\n"
            "+++ b/pkg/cli_test.go\n"
            "@@ -0,0 +1,6 @@\n"
            '+assert.Equal(t, "configured (not probed)", out)\n'
            '+assert.Equal(t, "v0.2.0-dev", defaultVer)\n'
            '+assert.Equal(t, "v0.3.0", sampleVer)\n'
            '+assert.Contains(t, prompt, "Explain issues for pods/sample/app-1")\n'
        )
        src_diff = (
            "diff --git a/pkg/cli.go b/pkg/cli.go\n"
            "--- a/pkg/cli.go\n"
            "+++ b/pkg/cli.go\n"
            "@@ -1,3 +1,5 @@\n"
            ' const DefaultVersion = "v0.2.0-dev"\n'
            '+func StatusLabel() string {\n'
            '+    return "Configured (Not Probed)"\n'
            "+}\n"
        )
        # Non-empty src_diff filters to production-backed contracts (exact version, case-insensitive phrase)
        backed = _extract_test_contract_literals(test_diff, src_diff)
        self.assertEqual(backed, ["configured (not probed)", "v0.2.0-dev"])

        # Version matching against src_diff stays case-sensitive ("V0.2.0-dev" does not back "v0.2.0-dev")
        wrong_case_src = (
            "diff --git a/pkg/cli.go b/pkg/cli.go\n"
            "+++ b/pkg/cli.go\n"
            "@@ -0,0 +1,1 @@\n"
            '+const DefaultVersion = "V0.2.0-dev"\n'
        )
        self.assertEqual(_extract_test_contract_literals(test_diff, wrong_case_src), [])

        # Fallback when src_diff is None or empty returns all extracted assertion literals
        expected_all = [
            "configured (not probed)",
            "v0.2.0-dev",
            "v0.3.0",
            "Explain issues for pods/sample/app-1",
        ]
        self.assertEqual(_extract_test_contract_literals(test_diff, None), expected_all)
        self.assertEqual(_extract_test_contract_literals(test_diff, ""), expected_all)

        # End-to-end via GitTaskMiner: commit with fixture version in test only stays prompt_quality="ready"
        ready_sha = _commit_files(
            self.repo_dir,
            {
                "src/render.py": (
                    "def render_banner(version: str) -> str:\n"
                    "    return f'banner:{version}'\n"
                ),
                "tests/test_render.py": (
                    "from src.render import render_banner\n"
                    "def test_render_banner():\n"
                    "    assert render_banner('v0.3.0') == 'banner:v0.3.0'\n"
                    "    assert 'v0.3.0' in render_banner('v0.3.0')\n"
                ),
            },
            "feat(render): add banner helper\n\nRenders a formatted banner string for the provided version.\n",
            timestamp=1700020100,
        )
        summary = GitTaskMiner(self.repo_dir).mine_tasks_with_summary(
            output_dir=self.tmp_dir / "mined_a1_1",
            config=MineConfig(max_tasks=5, min_src_lines=1, rev_range=f"{self.base_sha}..{ready_sha}", strategy="recent"),
        )
        self.assertEqual(len(summary.selected_tasks), 1)
        self.assertEqual(summary.selected_tasks[0].prompt_quality, "ready")
        self.assertEqual(summary.selected_tasks[0].prompt_gaps, [])

    def test_a1_2_duplicate_enclosing_merge_body_is_suppressed(self) -> None:
        from swe_ai_bench.miner import _harvest_enclosing_merge_body, _normalize_commit_headline

        self.assertEqual(
            _normalize_commit_headline("  Feat(cli): Add Batch Export (#42).  "),
            "feat(cli): add batch export",
        )
        self.assertEqual(
            _normalize_commit_headline("feat(cli): add batch export!"),
            "feat(cli): add batch export",
        )

        # Branch commit with empty body merged by PR whose body repeats subject + PR number + punctuation
        _git(self.repo_dir, "checkout", "-b", "feat/dup-merge")
        branch_sha = _commit_files(
            self.repo_dir,
            {
                "src/export.py": "def export_batch(items: list[str]) -> int:\n    return len(items)\n",
                "tests/test_export.py": (
                    "from src.export import export_batch\n"
                    "def test_export_batch():\n"
                    "    assert export_batch(['a']) == 1\n"
                ),
            },
            "feat(cli): add batch export",
            timestamp=1700020200,
        )
        _git(self.repo_dir, "checkout", "main")
        _git(
            self.repo_dir,
            "merge",
            "--no-ff",
            "feat/dup-merge",
            "-m",
            "Merge pull request #42 from org/feat/dup-merge\n\nfeat(cli): add batch export (#42).\n",
            env_extra={"GIT_AUTHOR_DATE": "1700020300 +0000", "GIT_COMMITTER_DATE": "1700020300 +0000"},
        )

        git_env = _clean_git_env()
        self.assertEqual(
            _harvest_enclosing_merge_body(
                self.repo_dir,
                branch_sha,
                git_env,
                tip_ref="HEAD",
                commit_subject="feat(cli): add batch export",
            ),
            "",
        )

        out_dir = self.tmp_dir / "mined_a1_2"
        summary = GitTaskMiner(self.repo_dir).mine_tasks_with_summary(
            output_dir=out_dir,
            config=MineConfig(max_tasks=5, min_src_lines=1, rev_range=f"{self.base_sha}..HEAD", strategy="recent"),
        )
        by_sha = {m.commit_sha: (t, m) for t, m in zip(summary.selected_tasks, summary.selected_summaries)}
        task, cand = by_sha[branch_sha]
        self.assertIn("sparse_commit_message", cand.warnings)
        self.assertNotIn("## Problem Context", task.prompt)
        meta = json.loads((out_dir / cand.task_id / "meta.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["prompt_source"], "mined")


if __name__ == "__main__":
    unittest.main()
