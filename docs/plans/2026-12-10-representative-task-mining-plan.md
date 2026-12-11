---
slug: representative-task-mining
kind: plan
status: shipped
shipped: 8f7c0f1
approved_by: "@cc4i"
approved_on: 2026-12-10
parent: docs/specs/2026-12-10-representative-task-mining-design.md
---

# Plan: Representative Task Mining

**Linked Spec**: [`2026-12-10-representative-task-mining-design.md`](../specs/2026-12-10-representative-task-mining-design.md)  
**Author**: @cc4i (with Plan Author)  
**Date**: 2026-12-10  

---

## 1. Scope & Strategy

- **Objective**: Implement all Phase 1 and Phase 2 contracts in `docs/specs/2026-12-10-representative-task-mining-design.md`, upgrading `swe-ai-bench mine-tasks`, `WorktreeSandbox`, `BenchmarkOrchestrator`, `report.py`, and `cli.py` so mined benchmark suites contain valid, non-leaking, balanced, reproducible coding tasks with zero external runtime dependencies.
- **Strategy**: Strict behavioral TDD (`Red -> Green -> Refactor` ending with `make verify`) across 4 sequential implementation and documentation groups plus final Stage 5 `Ship`. Every module boundary, helper signature, data model, regex/precedence rule, CLI flag, and exit code is pinned below with zero unresolved decisions.
- **Estimated Execution Groups**: 4 sequential TDD implementation/documentation groups + Group 5 (`Ship`).

### Affected Callers & Blast Radius

Verified via repository-wide `git grep` across `src/swe_ai_bench/` and `tests/`:

- `sandbox.py` (`WorktreeSandbox.apply_patch`, `_clean_git_env`): called by `src/swe_ai_bench/runner.py:229`, `src/swe_ai_bench/miner.py:11,171`, `tests/test_sandbox_and_miner.py:12,138,312`.
- `runner.py` (`BenchmarkOrchestrator._run_command_in_worktree`, `evaluate_single_run`): called by `src/swe_ai_bench/runner.py:224,233,361`, `tests/test_runner_and_report.py:511,522,542,553,564,598`.
- `miner.py` (`_is_test_path`, `_extract_files_from_diff`, `_build_mined_meta`, `TaskLoader.load_tasks`, `GitTaskMiner.mine_tasks`): called by `src/swe_ai_bench/cli.py:11,267-268,278,281`, `tests/test_sandbox_and_miner.py:10,92-93,115,267,296-306`, `tests/test_runner_and_report.py:18,75,574`.
- `report.py` (`load_task_catalog`, `_build_html_report` CSS `.diff-easy`/`.diff-medium`/`.diff-hard`): called by `src/swe_ai_bench/runner.py:20,314`, `src/swe_ai_bench/cli.py:13,301`, `src/swe_ai_bench/report.py:31,968-970`, `tests/test_sandbox_and_miner.py:11,291`, `tests/test_runner_and_report.py:28,349-378`.
- `cli.py` (`build_parser`, `main`): called by `src/swe_ai_bench/__main__.py:8`, `tests/test_runner_and_report.py:17`.

### Zero-Decision Technical Pins

- **Sandbox & Runner (`src/swe_ai_bench/sandbox.py`, `src/swe_ai_bench/runner.py`)**:
  - Module-level function `run_command_in_worktree(worktree_path: Path, cmd: list[str], timeout_seconds: int = 300) -> tuple[int, str, bool]` in `src/swe_ai_bench/sandbox.py`:
    - Starts from `_clean_git_env()` (stripping inherited `GIT_*` hook vars).
    - Prepends `str(worktree_path / "src")` only when `(worktree_path / "src").is_dir()`, followed by `str(worktree_path)` to `PYTHONPATH`.
    - When `(worktree_path / ".venv" / "bin").is_dir()`, sets `VIRTUAL_ENV = str(worktree_path / ".venv")` and prepends `.venv/bin` to `PATH` (handling empty `PATH` cleanly).
    - Executes `subprocess.run(cmd, cwd=worktree_path, env=env, capture_output=True, text=True, timeout=timeout_seconds)` (`shell=False`).
    - Returns `(124, combined_partial_output, True)` on `subprocess.TimeoutExpired`, `(1, str(exc), False)` on `OSError`/`Exception`, and `(proc.returncode, f"{proc.stdout}\n{proc.stderr}", False)` otherwise.
  - `WorktreeSandbox.run_command(self, cmd: list[str], timeout_seconds: int = 300) -> tuple[int, str, bool]` delegates directly to `run_command_in_worktree(self.worktree_path, cmd, timeout_seconds=timeout_seconds)`.
  - `BenchmarkOrchestrator._run_command_in_worktree(self, worktree_path: Path, cmd: list[str]) -> tuple[int, str]` delegates to `run_command_in_worktree(worktree_path, cmd, timeout_seconds=self.timeout_seconds)` and returns `(rc, output)`.
  - Helper `_extract_patch_reset_targets(patch_text: str) -> list[str]` in `src/swe_ai_bench/sandbox.py`:
    - Parses header lines strictly between `diff --git ` and the first `@@ ` hunk line.
    - Extracts both `+++ ` and `--- ` paths (unquoting optional double quotes before stripping `a/` / `b/` prefixes, ignoring `/dev/null`).
  - `WorktreeSandbox.apply_patch(self, patch_path: Path | None) -> bool`:
    - Validates every extracted target before any checkout/unlink: rejects (`return False`, zero disk mutations) if empty, contains `"\x00"`, `Path(rel_target).is_absolute()`, `".."` in `Path(rel_target).parts`, or `(worktree_root / rel_target).resolve()` is not contained within `worktree_root.resolve()` (`relative_to` raises `ValueError`).
    - Resets every validated target with `git checkout HEAD -- <rel_target>`, unlinking only inside the validated worktree if checkout returns non-zero and `target_file.exists()` (or `target_file.is_symlink()`).
    - Runs `git apply --whitespace=nowarn <resolved_patch_path>` and returns `res.returncode == 0`.
  - `BenchmarkOrchestrator.evaluate_single_run()`: captures `patch_ok = sandbox.apply_patch(task.test_patch_path)`. When `not patch_ok`, skips verification execution and sets `v_code = 1`, `tests_passed = 0`, `tests_failed = 1`, `pass_at_1 = False`.

- **Report Badge CSS (`src/swe_ai_bench/report.py`)**:
  - Insert `.diff-standard {{ background: rgba(148, 163, 184, 0.2); color: #cbd5e1; }}` immediately after `.diff-hard` in `_build_html_report()` (preserving `.diff-easy`, `.diff-medium`, `.diff-hard` unchanged).

- **Task Miner Architecture (`src/swe_ai_bench/miner.py`)**:
  - Keep all mining types and pure helpers cleanly sectioned inside `src/swe_ai_bench/miner.py` (matching the repository's 8-module layout without introducing circular imports):
    - Data models: `MineConfig`, `MinedCandidateSummary`, `MiningSummary`, plus internal `_CandidateRecord` dataclass holding raw commit metadata, diffs, classification buckets, warnings, and score.
    - Public/testable helpers: `validate_mine_config(config: MineConfig, repo_path: Path) -> None`, `classify_changed_path(file_path: str) -> str`, `_is_test_path(file_path: str) -> bool`, `_matches_repo_glob(path: str, pattern: str) -> bool`, `_extract_files_from_diff(diff_text: str) -> list[str]`, `_strip_git_trailers(body: str) -> str`, `_extract_expected_interfaces(...) -> list[str]`, `_classify_category(...) -> str`, `_grade_difficulty(...) -> str`, `_score_candidate(...) -> int`, `_select_candidates(...) -> list[_CandidateRecord]`, `_infer_test_cmd(...) -> list[str] | None`, `_scan_existing_tasks(output_dir: Path) -> tuple[set[str], dict[str, list[Path]], int]`, `_build_mined_meta(...) -> dict[str, Any]`.
    - Exact 16 fixed keys in `MiningSummary.rejection_counts`: `root_commit`, `already_mined`, `noise_commit`, `binary_or_empty_diff`, `manifest_change`, `no_source_code`, `no_test_code`, `path_filter`, `mixed_stacks`, `size_bounds`, `no_test_additions`, `verify_no_test_cmd`, `patch_check_failed`, `verify_base_passed`, `verify_oracle_failed`, `verify_timeout`.
    - Exact 7-step `classify_changed_path()` precedence and case-sensitive CamelCase checks (`*Test.java`, `*Tests.java`, `*IT.java`, `*Test.kt`, `*Spec.kt`, `*Test.cs`, `*Tests.cs`, `*Test.php`) per Spec Section 3.4.1.
    - Exact 12-gate canonical static order per Spec Section 3.4.2; every `git` subprocess in `miner.py` (including `validate_mine_config()`'s `git rev-parse --is-inside-work-tree`, `git log`, `git diff --raw`, `git diff`, and `git show`) passes `env=_clean_git_env()`; all Git diffs pass `-c core.quotepath=false` and `--no-renames`; `git log` uses `--format=%H|%P|%ct|%s` (`split("|", 3)`), passes `--since=<val>` / `--until=<val>` single-arg forms, and terminates with `--` after optional `<rev_range>`.
    - Exact 10-key `MinedTaskMetaV12` (`short_id`, `title`, `difficulty`, `summary`, `criteria`, `files`, `category`, `commit_sha`, `verified`, `warnings`); `_build_mined_meta()` strips a leading duplicate subject line if present so both `%b` and `%B` inputs work identically.
    - Backward-compatible `GitTaskMiner.mine_tasks(self, output_dir: Path, max_tasks: int = 10, *, config: MineConfig | None = None) -> list[TaskSpec]` (`config` takes precedence when supplied; otherwise `MineConfig(max_tasks=max_tasks)`) delegating to `mine_tasks_with_summary(self, output_dir: Path, config: MineConfig | None = None) -> MiningSummary`.
    - Verification activation & `test_cmd.txt` serialization: `effective_verify = config.verify or (config.verify_cmd is not None)`. When `effective_verify` is `True`, create temporary patch files inside `tempfile.TemporaryDirectory(prefix="swe_ai_bench_verify_")` outside the worktree, apply `test_patch.diff` then `ground_truth.diff` via `WorktreeSandbox.apply_patch()`, and run `sandbox.run_command(cmd, timeout_seconds=config.verify_timeout)`. Whenever a per-task command is resolved (via `config.auto_test_cmd` or `effective_verify`), populate `TaskSpec.test_cmd = list(cmd)` and (when `not config.dry_run`) write `shlex.join(cmd) + "\n"` to `test_cmd.txt`.
    - When `config.dry_run` is `True`, zero directories or files are created, modified, or deleted (even if `config.overwrite` is `True`), and returned `TaskSpec` objects set `test_patch_path = None` and `ground_truth_patch_path = None`.

- **CLI Surface (`src/swe_ai_bench/cli.py`)**:
  - Add 23 optional flags to `mine-tasks`: `--max-commits` (`500`), `--rev-range`, `--since`, `--until`, `--history-mode` (`auto|commits|merges`), `--strategy` (`balanced|recent`), `--min-lines` (`1`), `--max-lines` (`400`), `--max-files` (`10`), `--min-test-lines` (`1`), `--prompt-hints` (`dir|none|files`), `--include-path` (`action="append"`), `--exclude-path` (`action="append"`), `--lang` (`action="append"`), `--allow-mixed-stacks`, `--allow-manifest-changes`, `--include-noise`, `--auto-test-cmd`, `--verify`, `--verify-cmd`, `--verify-timeout` (`120`), `--dry-run`, `--overwrite`.
  - Check `if args.verify_cmd is not None:` (not truthiness) and tokenize via `shlex.split(args.verify_cmd)` (so `--verify-cmd ""` yields `()` and fails `validate_mine_config()` with `ValueError`); catch `(FileNotFoundError, ValueError)` from parsing, `validate_mine_config()`, or `git log` bad-ref failures, print `f"Error: {exc}"` to `sys.stderr`, and return exit code `2`.
  - Print structured summary output:
    - Header: `[DRY RUN] Scanned {N} commits; would mine {K} tasks from {repo}` (on `--dry-run`) OR `Mined {K} benchmark tasks from {repo} into {output} (scanned {N} commits)` (normal mode).
    - Candidate table lines showing `task_id`, `commit_sha[:7]`, `category`, `difficulty`, `src_files_count`, `src_lines`, `verified`, and `warnings` (when `selected_summaries` is non-empty).
    - Rejection summary listing all non-zero `rejection_counts` entries sorted by `(-count, reason)`.

- **Docs, Packaging & Hygiene (`pyproject.toml`, `README.md`, `docs/FEATURE-MAP.md`, `docs/INDEX.md`)**:
  - At the end of implementation (Group 4 Step 4.3), update `pyproject.toml` (`requires-python = ">=3.14"`, `[tool.ruff] target-version = "py314"`, `[tool.mypy] python_version = "3.14"`) and `README.md` (badge `[![Python 3.14+](https://img.shields.io/badge/Python-3.14%2B-3776ab.svg)](pyproject.toml)` and Requirements `- **Python 3.14+**`) together in lockstep so `check_agents_md.py` reports `Python 3.14 consistent`.
  - Keep all edited docs free of literal Rule 8 legacy dot-directory tokens (`agent_surfaces.py`) and bare non-existent inline path backticks (`check_agents_md.py`).

---

## 2. File Change Map

| Path | Change Type | Purpose / Description |
| :--- | :--- | :--- |
| `src/swe_ai_bench/sandbox.py` | Modify | Add `run_command_in_worktree()`, `WorktreeSandbox.run_command()`, header-only `_extract_patch_reset_targets()`, and worktree-root containment + deleted-target reset in `WorktreeSandbox.apply_patch()` |
| `src/swe_ai_bench/runner.py` | Modify | Delegate `_run_command_in_worktree()` to `run_command_in_worktree()` and hard-fail `evaluate_single_run()` when `sandbox.apply_patch()` returns `False` |
| `src/swe_ai_bench/report.py` | Modify | Add `.diff-standard` fallback CSS badge rule alongside `.diff-easy`, `.diff-medium`, and `.diff-hard` |
| `src/swe_ai_bench/miner.py` | Modify | Implement `MineConfig`, `MinedCandidateSummary`, `MiningSummary`, `validate_mine_config()`, 7-step file classifier, 12-gate static filter, fixed diff parser, anti-leakage prompt builder + AST/regex interface extractor, category/difficulty/quality scoring, 2-pass balanced selection, PR merge history mode, auto `test_cmd.txt`, optional worktree oracle verification, idempotent SHA-aware indexing/`--overwrite`/`--dry-run`, and 10-key `MinedTaskMetaV12` |
| `src/swe_ai_bench/cli.py` | Modify | Add 23 optional `mine-tasks` CLI flags, fail-fast validation (exit code `2`), `mine_tasks_with_summary()` wiring, and formatted suite summary + rejection diagnostics output |
| `tests/test_miner_representative.py` | Create | Unit and temporary-Git-repo integration tests covering Spec Stories 1–6 (classification, diff integrity, prompts/interfaces, PR merges, taxonomy/balanced selection, monorepo scoping, auto `test_cmd.txt`, `--verify` oracle/timeout/cleanup, `--dry-run`, and idempotent re-mining/`--overwrite`) |
| `tests/test_sandbox_and_miner.py` | Modify | Add tests for `run_command_in_worktree()` (`_clean_git_env`, `src` guard, `.venv`, timeout), `apply_patch()` deleted-target reset and traversal containment, and update v1.2 `meta.json` + `_build_mined_meta()` `%b`/`%B` assertions |
| `tests/test_runner_and_report.py` | Modify | Add tests for runner hard-fail when `apply_patch()` returns `False`, `.diff-standard` CSS in `report.html`, and `mine-tasks` CLI flags, summary output, `--dry-run`, and fail-fast exit code `2` |
| `pyproject.toml` | Modify | Raise `requires-python` to `">=3.14"`, `[tool.ruff] target-version` to `"py314"`, and `[tool.mypy] python_version` to `"3.14"` (keeping `dependencies = []`) |
| `README.md` | Modify | Document upgraded `mine-tasks` workflow, CLI flags, default quality/diversity gates, `--prompt-hints`, `--history-mode`, `--auto-test-cmd`, `--verify` / `--verify-cmd`, `--dry-run`, v1.2 `meta.json` schema, and Python `3.14+` badge/requirement alignment |
| `docs/FEATURE-MAP.md` | Modify | Update Section 3 CLI inventory for upgraded `mine-tasks`, `run` patch-apply hard-fail, and `report` `.diff-standard` fallback badge styling |
| `docs/INDEX.md` | Modify | Regenerate via `python3 .sdlc/scripts/generate_docs_index.py` |

---

## 3. Micro-Stepped Execution Groups

### Execution Group 1: Sandbox Runner Helper, Patch Containment, Runner Hard-Fail & Report CSS (TDD)
- [x] **Step 1.1 (Red)**: Add failing tests in `tests/test_sandbox_and_miner.py` and `tests/test_runner_and_report.py` covering:
  - `run_command_in_worktree()` stripping inherited `GIT_*` hook vars, prepending `<wt>/src` only when present, activating `.venv/bin` `PATH`/`VIRTUAL_ENV`, returning `(124, ..., True)` on timeout, and `(1, ..., False)` on `FileNotFoundError`.
  - `WorktreeSandbox.apply_patch()` resetting agent-edited deleted test files (`--- a/tests/test_legacy.py` / `+++ /dev/null`) before applying, ignoring `+++ b/` lines inside `@@ ` diff hunks, and returning `False` with zero filesystem mutations on `../../outside.py` traversal headers.
  - `BenchmarkOrchestrator.evaluate_single_run()` returning `pass_at_1 = False`, `tests_passed = 0`, `tests_failed = 1`, `verification_exit_code = 1` without executing `test_cmd` when `sandbox.apply_patch()` returns `False`.
  - `report.html` containing `.diff-standard` CSS alongside `.diff-easy`, `.diff-medium`, `.diff-hard`.
  Confirm new tests fail before editing production code.
- [x] **Step 1.2 (Green)**: Implement `run_command_in_worktree()`, `WorktreeSandbox.run_command()`, `_extract_patch_reset_targets()`, and hardened `WorktreeSandbox.apply_patch()` in `src/swe_ai_bench/sandbox.py`; delegate `_run_command_in_worktree()` and add `patch_ok` hard-fail in `src/swe_ai_bench/runner.py`; add `.diff-standard` CSS in `src/swe_ai_bench/report.py`. Confirm all tests pass.
- [x] **Step 1.3 (Refactor & Verify)**: Clean up types/helpers and run `make verify`.

### Execution Group 2: Phase 1 Core Miner — 7-Step Classifier, Diff Integrity, Prompts, Interfaces & v1.2 `meta.json` (TDD)
- [x] **Step 2.1 (Red)**: Create `tests/test_miner_representative.py` (Phase 1 test classes) and update `tests/test_sandbox_and_miner.py` (`test_git_task_miner_writes_meta_json_with_truncation_and_first_paragraph` using `MineConfig(max_tasks=3, strategy="recent")` and v1.2 10-key `meta.json` + `_build_mined_meta()` `%b`/`%B` tests) covering Spec Stories 1, 2, and 3:
  - `validate_mine_config()` unit tests covering all spec validation branches (missing repo `FileNotFoundError`, non-Git dir, numeric bounds `max_tasks`/`max_commits`/`min_src_lines`/`max_src_lines`/`max_src_files`/`min_test_added_lines`/`verify_timeout`, invalid enums, invalid `languages`, `rev_range` leading `-`/whitespace/NUL, empty/NUL `since`/`until`, empty/blank `verify_cmd`, and clean operation under inherited `GIT_DIR`/`GIT_INDEX_FILE` hook env vars).
  - 7-step `classify_changed_path()` across 14 stacks, CamelCase case-sensitive Java/Kotlin/C#/PHP (`Audit.java` vs `AuditTest.java`), `tests/README.md` -> `non_code_noise`, `tests/fixtures/package.json` & `tests/fixtures/sample.txt` -> `test_support`.
  - Static gates: `root_commit`, `noise_commit` (including `chore:`, `Revert`, excluding `Merge pull request`), submodule mode `160000` -> `binary_or_empty_diff`, `tests/fixtures/sample.png` binary test support -> `binary_or_empty_diff`, mode-only/empty diff -> `binary_or_empty_diff`, `manifest_change` (and `--allow-manifest-changes` keeping manifests out of `ground_truth.diff` + adding `"manifest_modified"` warning), `no_source_code`, `no_test_code`, `size_bounds`, and `no_test_additions`.
  - Diff integrity: `--no-renames` preserving old-file deletions on renamed source/test files, `-c core.quotepath=false` non-ASCII filenames (`café.py`), and header-only `_extract_files_from_diff()` handling `/b/`, quoted paths with spaces, deleted files, and hunk lines starting with `+++ b/`.
  - Prompts & interfaces: separate `%s`/`%b`, Git trailer stripping, empty-body omitting `## Problem Context` + `"sparse_commit_message"` warning, `--prompt-hints dir|none|files`, anti-churn `## Instructions`, Python AST `def`/`async def`/`class`/existing-class method signatures, and TS/JS/Go/Rust/Java signatures truncated at `{`, `;`, or top-level `=` (paren depth 0, excluding `=>`, `==`, `!=`, `<=`, `>=`) with zero implementation or assertion leakage.
  - Category (`bugfix`/`feature`/`refactor`/`other`) and difficulty (`Easy`/`Medium`/`Hard`) grading in 10-key `MinedTaskMetaV12`.
  Confirm new tests fail before editing `src/swe_ai_bench/miner.py`.
- [x] **Step 2.2 (Green)**: Implement `MineConfig`, `MinedCandidateSummary`, `MiningSummary`, `validate_mine_config()` (with `env=_clean_git_env()`), 7-step classifier, `_extract_files_from_diff()`, Phase 1 static gates, prompt builder, interface extractor, category/difficulty graders, v1.2 `_build_mined_meta()`, and updated `GitTaskMiner.mine_tasks(..., *, config=...)` + `GitTaskMiner.mine_tasks_with_summary()` (running `--no-merges` reverse-chronological baseline in Group 2 before Group 3 adds merge history and balanced selection) in `src/swe_ai_bench/miner.py`. Confirm all tests pass.
- [x] **Step 2.3 (Refactor & Verify)**: Refine helper separation and run `make verify`.

### Execution Group 3: Phase 2 Miner — PR Merges, Balanced Diversity, Monorepo Scoping, Auto `test_cmd.txt`, `--verify` & Idempotency (TDD)
- [x] **Step 3.1 (Red)**: Add Phase 2 tests in `tests/test_miner_representative.py` covering Spec Stories 4, 5, and 6:
  - `--history-mode merges` and `auto` fallback on `--no-ff` merge-commit repos where code and tests live in separate commits (`base_commit = merge^1`, `%ct` timestamp ordering), plus positive history-window filtering tests for `--rev-range`, `--max-commits`, and `--since`/`--until`.
  - Quality scoring (including assertion regex verified across Python/JS/TS/Go/Rust/Java) and 2-pass `balanced` selection (category round-robin, difficulty + directory diversity, soft disjoint-file preference, Pass 2 fill on small repos) vs `--strategy recent`.
  - Repo-root-anchored `_matches_repo_glob()`, `--include-path` (confirming `other/backend/api.py` is rejected under `backend/**`), `--exclude-path` (rejecting commits touching excluded `source_code`/`test_code`/`test_support`), `--lang`, and `mixed_stacks` rejection vs `--allow-mixed-stacks` (with `.ts` + `.js` sharing `"js_ts"`).
  - `--auto-test-cmd` for Python (`pytest` nested/root & `unittest`, excluding deleted tests and `conftest.py`), JS/TS (`vitest`/`jest`/`npm test` root & nested `--prefix`), Go (`./pkg/...`), and Rust (`cargo test`), verifying `shlex.join()` serialization in `test_cmd.txt` and `TaskSpec.test_cmd` population.
  - Opt-in `--verify` / `--verify-cmd` / `--verify-timeout` (including `--verify-cmd` alone without `--verify` activating `effective_verify`): valid `FAIL_TO_PASS` + oracle pass (`verified: true`, `test_cmd.txt` written via `shlex.join()`), trivial pass (`verify_base_passed`), broken oracle (`verify_oracle_failed`), timeout (`verify_timeout`), unsupported stack (`verify_no_test_cmd`), `patch_check_failed` (both test-patch and ground-truth apply failures), and target repo/worktree cleanup verification.
  - `--dry-run` (and `--dry-run --overwrite`) zero disk mutations + `TaskSpec` `None` patch paths; idempotent re-mining (`already_mined` via `meta.json` `commit_sha` and v1.1 directory suffix, continuing `TASK-NNN` past manual folders, preserving curated `prompt.md`); `--overwrite` replacing prior mined SHA folders starting at `TASK-001` while preserving manual non-SHA folders.
  Confirm new tests fail before editing `src/swe_ai_bench/miner.py`.
- [x] **Step 3.2 (Green)**: Implement Phase 2 history modes, path/stack/lang filters, quality scorer, 2-pass selector, `_infer_test_cmd()`, worktree oracle verifier (`effective_verify` + `shlex.join()` `test_cmd.txt`), and `_scan_existing_tasks()` idempotent writer in `src/swe_ai_bench/miner.py`. Confirm all tests pass.
- [x] **Step 3.3 (Refactor & Verify)**: Check lint/typing cleanliness and run `make verify`.

### Execution Group 4: CLI Surface Wiring, Documentation & Final Verification (TDD)
- [x] **Step 4.1 (Red)**: Add CLI tests in `tests/test_runner_and_report.py` covering:
  - `build_parser()` parsing all 23 new `mine-tasks` flags and defaults.
  - `cli.main(["mine-tasks", ...])` printing the suite summary table and non-zero rejection counts for normal and `--dry-run` invocations (exit `0`).
  - Fail-fast exit code `2` with stderr diagnostics and zero directory/worktree creation on invalid `--max-tasks 0`, `--min-lines 50 --max-lines 10`, `--verify-timeout 0`, `--verify-cmd ""`, malformed `--verify-cmd "unterminated 'quote"`, `--rev-range=--exec=id`, `--rev-range "a b"`, unknown `--rev-range`, missing `--repo`, and non-Git `--repo`.
  - `swe-ai-bench run` auto-mining fallback invoking `GitTaskMiner.mine_tasks()` cleanly when `--tasks-dir` is empty.
  Confirm new CLI tests fail before editing `src/swe_ai_bench/cli.py`.
- [x] **Step 4.2 (Green)**: Implement all 23 `mine-tasks` flags, `shlex.split` validation, `MineConfig` construction, `mine_tasks_with_summary()` invocation, and formatted stdout/stderr output in `src/swe_ai_bench/cli.py`. Confirm all tests pass.
- [x] **Step 4.3 (Python 3.14+ Bump, Docs & Final Gate)**: Update `pyproject.toml` (`requires-python = ">=3.14"`, `[tool.ruff] target-version = "py314"`, `[tool.mypy] python_version = "3.14"`), `README.md` (Python `3.14+` badge/requirements plus upgraded `mine-tasks` documentation, zero Rule 8 tokens, zero broken inline backtick paths), and `docs/FEATURE-MAP.md`; add a unit check in `tests/test_runner_and_report.py` verifying `pyproject.toml` declares `>=3.14`/`py314`/`3.14`; regenerate `docs/INDEX.md`; and run all proof commands (`make verify`, `make eval`, `python3 .sdlc/scripts/check_docs_chain.py --require-plan-for-code --base main`, `python3 .sdlc/scripts/agent_surfaces.py check`, `python3 .sdlc/scripts/check_agents_md.py` verifying `Python 3.14 consistent`).

### Execution Group 5: Ship (Stage 5, `pr-review` only)
- [x] **Ship**: `pr-review` ticks this box and, in the same edit, sets `status: shipped` and `shipped: <sha>` (the implementation commit) on the feature branch before the merge. The engineer never ticks it.

---

## 4. Risk Matrix & Mitigations

| Risk | Severity | Mitigation Strategy |
| :--- | :--- | :--- |
| Breaking existing `tests/test_sandbox_and_miner.py` or `tests/test_runner_and_report.py` expectations when `meta.json` gains 4 keys, `difficulty` shifts to `Easy`/`Medium`/`Hard`, or `balanced` becomes default | Medium | Update `test_git_task_miner_writes_meta_json_with_truncation_and_first_paragraph` intentionally in Step 2.1 (`MineConfig(max_tasks=3, strategy="recent")`, 10-key `MinedTaskMetaV12` assertions); keep `_build_mined_meta()` tolerant of `%B` and `report.py` tolerant of legacy 6-key `meta.json` |
| `WorktreeSandbox.apply_patch()` unlinking files outside worktree on crafted `--- a/../../` patch headers | High | Enforce resolved `relative_to(worktree_root)` containment and reject absolute/`..`/NUL paths before any `git checkout` or `unlink`; cover with dedicated traversal unit test in Step 1.1 |
| Git flag injection via `--rev-range` or `--since`/`--until` | High | Reject `rev_range` starting with `-` or containing whitespace/NUL; pass `--since=<val>` / `--until=<val>` as single args and terminate refs with `--`; always use `shell=False` |
| Inherited `GIT_DIR`/`GIT_INDEX_FILE` hook env vars corrupting `run_command_in_worktree()` during `git commit` pre-commit hook execution | High | Build `run_command_in_worktree()` environment from `_clean_git_env()` and verify with `patch.dict(os.environ, {"GIT_DIR": ".git", ...})` regression test in Step 1.1 |
| Temporary verification worktrees leaking on test timeout or exception during `--verify` | Medium | Execute every `--verify` candidate inside `with WorktreeSandbox(...)` and `with tempfile.TemporaryDirectory(...)` so cleanup runs unconditionally on timeout or error; verify zero leftover temp dirs in Step 3.1 |
| `README.md` or `docs/FEATURE-MAP.md` introducing Rule 8 legacy dot-dir tokens, broken inline backticks, or Python version drift against `pyproject.toml` | Medium | Update `pyproject.toml` (`>=3.14`, `py314`, `3.14`) and `README.md` (`Python 3.14+`) in the same step (Step 4.3) and run `make verify` (`agent_surfaces.py check` + `check_agents_md.py`) at the end of every execution group |

---

## 5. Proof of Correctness & Harness

- [x] **Full Verification Gate**: `make verify` exits `0` (docs chain, index, directives, agent surfaces, boundaries, feature map, syntax/lint, full test suite, diff-scoped TODO gate).
- [x] **Eval Suite**: `make eval` exits `0`.
- [x] **Branch Docs Chain**: `python3 .sdlc/scripts/check_docs_chain.py --require-plan-for-code --base main` exits `0`.
- [x] **Test Suite**: All 34 baseline tests plus comprehensive new unit and temporary-Git-repo integration tests across `tests/test_miner_representative.py`, `tests/test_sandbox_and_miner.py`, and `tests/test_runner_and_report.py` pass with zero skips or warnings.
- [x] **Real-Repo Smoke Check**: Run `PYTHONPATH=src python3 -m swe_ai_bench mine-tasks --repo . --output /tmp/swe_ai_bench_smoke_tasks --dry-run` confirming `5402334` is rejected under `noise_commit` (Gate 3), `fa44681` under `size_bounds` (Gate 11), `2383965` (via `auto` merge fallback) under `no_source_code` (Gate 6), and `a3890de` (`bugfix`, `Medium`) is selected with zero disk writes.
- [x] **Python 3.14+ Lockstep**: `python3 .sdlc/scripts/check_agents_md.py` reports `Python 3.14 consistent` and exits `0`.
- [x] **Zero Anti-Shortcuts**: Zero `TODO`/`FIXME` stubs, zero fake mocks in production paths, zero third-party runtime dependencies, and zero hardcoded workstation paths or private repo identifiers.
