---
slug: fair-task-scoping-difficulty-quotas-and-commit-slicing
kind: plan
status: shipped
approved_by: @cc4i
approved_on: 2026-12-12
shipped: f7f18e5
parent: docs/specs/2026-12-12-fair-task-scoping-difficulty-quotas-and-commit-slicing-design.md
---

# Plan: Fair Task Scoping, Difficulty Quotas, and Quality-First Commit Slicing

**Linked Spec**: [`2026-12-12-fair-task-scoping-difficulty-quotas-and-commit-slicing-design.md`](../specs/2026-12-12-fair-task-scoping-difficulty-quotas-and-commit-slicing-design.md)  
**Author**: `@cc4i` (with Planner)  
**Date**: `2026-12-12`

---

## 1. Scope & Strategy

- **Objective**: Implement the `v1.7.0` fair task mining, language-normalized effort grading, `30/50/20` non-backfill difficulty quota selection for `N > 3`, LLM-default Hybrid Hunk-Indexed Commit Slicing (`src/swe_ai_bench/slicer.py`), and effort-aligned `--timeout auto` execution (`300s / 600s / 900s`) across `models.py`, `sandbox.py`, `miner.py`, `slicer.py`, `runner.py`, and `cli.py` with full legacy backward compatibility.
- **Strategy**: Strict behavioral Test-Driven Development (`Red -> Green -> Refactor/Verify`, ending every build group with `make verify`) across 3 sequential TDD build groups, 1 documentation/evals group, and Group 5 (`Ship`, Stage 5 `pr-review` only).
- **Estimated Execution Groups**: 3 TDD build groups + Group 4 (Documentation, Feature Map & Proof) + Group 5 (`Ship`).

### Affected Callers & Blast Radius

Verified via direct `grep` and file inspection across `src/swe_ai_bench/` and `tests/`:

- `src/swe_ai_bench/models.py`: `TaskSpec` (`lines 64-77`) is constructed in `miner.py` (`TaskLoader.load_tasks` line `2218`, `mine_tasks_with_summary` line `2816`), `runner.py`, and tests. Adding 6 defaulted fields (`difficulty`, `effort_score`, `recommended_timeout_seconds`, `task_origin`, `parent_commit`, `slicer_model`) preserves all existing constructors.
- `src/swe_ai_bench/sandbox.py`: `WorktreeSandbox` is instantiated in `runner.py` (lines `297`, `456`), `miner.py` (`_verify_candidate_in_worktree` line `2647`), and test suites (`tests/test_sandbox_and_miner.py`, `tests/test_isolation_adapters_v16.py`). Extracting global-config isolation into shared context manager `IsolatedGlobalAgentEnv` and delegating `WorktreeSandbox._provision_isolated_global` / `agent_env` / properties (`isolated_home`, `isolated_brain_dir`, `isolated_codex_home`, `empty_mcp_config_path`) preserves every existing WorktreeSandbox contract while allowing `CommitSlicer` to reuse identical isolation inside an empty temporary directory.
- `src/swe_ai_bench/miner.py`:
  - Changing `MineConfig` defaults (`min_src_lines: 1 -> 5`, `max_src_lines: 400 -> 250`, `max_src_files: 10 -> 6`), adding language-normalized `effort_score` grading, enabling `difficulty_mix=(30, 50, 20)` + `slice_on_shortfall=True` for `max_tasks > 3`, and extending `_build_mined_meta()` from `14` to `20` keys affects existing synthetic test fixtures in `tests/test_runner_and_report.py`, `tests/test_sandbox_and_miner.py`, `tests/test_matrix_hardening.py`, `tests/test_miner_representative.py`, and `tests/test_prompt_quality.py` (exact line-by-line migrations are pinned below).
  - `_grade_difficulty(src_lines, src_files, src_diff)` stays exported as a thin wrapper calling `_grade_difficulty_and_effort(...)` so any existing import remains valid.
  - Because `src/swe_ai_bench/refiner.py` imports helpers from `swe_ai_bench.miner` at module load time (lines `17-29`), `miner.py` imports `CommitSlicer, SliceConfig` lazily inside `mine_tasks_with_summary()` and `adapters.create_adapter` cleanly (`adapters.py` only imports `models.py` and `sandbox.py`), preventing circular imports.
- `src/swe_ai_bench/refiner.py`: consumed read-only by `slicer.py` (`extract_synthesized_markdown`, `extract_public_contracts_from_diff`, `verify_synthesized_prompt`, `_format_retry_feedback`). No modifications to `refiner.py` are needed.
- `src/swe_ai_bench/adapters.py`: consumed read-only via `create_adapter` and `BaseToolAdapter.execute(..., isolate_global_config=True, sandbox_isolation="full", mcp_config_path=iso.empty_mcp_config_path)`. No modifications to `adapters.py` are needed.
- `src/swe_ai_bench/runner.py`:
  - `BenchmarkOrchestrator.__init__` (`line 148`), `_compute_run_content_hash()` (`line 219`), `_compute_baseline_for_task()` (`line 300`), `evaluate_single_run()` (`line 436`), and `run_all._execute_job()` (`line 790`) all resolve per-task timeout via `_resolve_effective_timeout(task, entry)` when `timeout_seconds == "auto"`.
- `src/swe_ai_bench/cli.py`:
  - `build_parser()` (`line 272`), `main()` (`line 741`), and `_format_mining_summary()` (`line 675`) update `mine-tasks` defaults/flags, update `run --timeout` (`int` or `"auto"`), and add `slice-tasks`.
  - `_coerce_timeout_cli_value()` parses integer strings to `int` (preserving `parser.parse_args(["run", ...]).timeout == 600` in `tests/test_matrix_hardening.py:1506`), keeps `"auto"` as `"auto"`, and leaves invalid tokens as raw `str` so `cli_main()` exits cleanly with `2` (`tests/test_matrix_hardening.py:1590-1591`).

### Zero-Decision Technical Pins

Every symbol, schema, signature, flag, constant, and test migration is settled below with zero open choices:

1. **Task Metadata & Sandbox Isolation (`src/swe_ai_bench/models.py`, `src/swe_ai_bench/sandbox.py`)**:
   - `TaskSpec` (`src/swe_ai_bench/models.py:64-77`) adds 6 defaulted fields:
     - `difficulty: str = "Medium"`
     - `effort_score: int = 0`
     - `recommended_timeout_seconds: int | None = None`
     - `task_origin: str = "commit"`
     - `parent_commit: str | None = None`
     - `slicer_model: str | None = None`
   - `IsolatedGlobalAgentEnv` (`src/swe_ai_bench/sandbox.py`):
     - Context manager initialized with `(parent_dir: Path | None = None)`. When `parent_dir is None`, creates and owns `Path(tempfile.mkdtemp(prefix="swe_iso_global_"))`; when provided, uses `parent_dir / "isolated_global"`.
     - `__enter__()` provisions `0o700` `isolated_home` (`home/.config`), `isolated_brain_dir` (`home/.gemini/antigravity-cli/brain`), `isolated_codex_home` (`codex_home`), `empty_mcp_config_path` (`empty_mcp.json`, `0o600`, `{"mcpServers":{}}\n`), copies `_AGY_ALLOWLISTED_AUTH_FILES` and Codex `auth.json` via `_copy_allowlisted_regular_file` (`0o600`), writes `codex_home/config.toml` (`mcp_servers = {}\n`, `0o600`), and symlinks macOS `~/Library/Keychains`.
     - `build_env(base_env: dict[str, str] | None = None, *, tool: str = "") -> dict[str, str]` applies tool-aware `HOME`, `XDG_CONFIG_HOME`, `ANTIGRAVITY_BRAIN_DIR`, non-symlink toolchain cache vars (`GOPATH`, `GOMODCACHE`, `GOCACHE`, `CARGO_HOME`, `RUSTUP_HOME`), `CODEX_HOME`, `SWE_AI_BENCH_ISOLATED_HOME`, leaving `claude` `HOME` untouched.
     - `__exit__()` unlinks `_isolated_keychains_link` prior to `shutil.rmtree` cleanup.
     - `WorktreeSandbox` delegates `_provision_isolated_global()`, `isolated_home`, `isolated_brain_dir`, `isolated_codex_home`, `empty_mcp_config_path`, `agent_env()`, and cleanup to `IsolatedGlobalAgentEnv(parent_dir=self._parent_tmp)`.

2. **Size Bounds, Effort Grading, Quotas, & Shortfall Mining (`src/swe_ai_bench/miner.py`)**:
   - Module constants:
     - `DEFAULT_DIFFICULTY_MIX: tuple[int, int, int] = (30, 50, 20)`
     - `DIFFICULTY_TIERS: tuple[str, str, str] = ("Easy", "Medium", "Hard")`
     - `DIFFICULTY_TIMEOUT_SECONDS: dict[str, int] = {"Easy": 300, "Medium": 600, "Hard": 900}`
     - `DEFAULT_SLICE_TOOL: str = "antigravity"`
     - `DEFAULT_SLICE_MODEL: str = "gemini-4-neon-high"`
     - `_LANGUAGE_VERBOSITY_FACTOR: dict[str, float] = {"python": 1.0, "ruby": 1.0, "javascript": 1.0, "shell": 1.0, "php": 1.0, "go": 1.3, "typescript": 1.3, "rust": 1.3, "java": 1.3, "kotlin": 1.3, "cpp": 1.3, "csharp": 1.3, "scala": 1.3, "swift": 1.3}`
     - `_TASK_MINED_SHA_RE = re.compile(r"^TASK-(\d+)-([0-9a-fA-F]{7,40})(?:-s\d+)?$")`
   - Helpers:
     - `parse_difficulty_mix(raw: str) -> tuple[int, int, int]`: parses 3 comma-separated non-negative integer strings summing to `100`, raising `ValueError` otherwise.
     - `_count_diff_changed_lines_by_file(diff_text: str) -> dict[str, int]`: uses direct unified-diff header parsing inside `miner.py` (following `_extract_files_from_diff` at `src/swe_ai_bench/miner.py:704-741` with `diff --git` / `---` / `+++` / `@@ ` tracking, without importing `_split_diff_sections` from `refiner.py`) and counts non-header `+` and `-` lines per file.
     - `_grade_difficulty_and_effort(src_lines: int, src_files: list[str], src_diff: str) -> tuple[str, int, int, int]`: computes per-file normalized `effective_src_lines` (using mean `_LANGUAGE_VERBOSITY_FACTOR` across `src_files` and `hunk_count = 1 if src_lines > 0 else 0` when `src_diff` is empty), exact `effort_score` (`0..100` Spec §3.4.1 formula), tier (`Easy <= 30 & eff <= 45 & files <= 2 & hunks <= 5`, `Medium` not Easy & `score <= 70 & eff <= 120 & files <= 4 & hunks <= 14`, else `Hard`), and `DIFFICULTY_TIMEOUT_SECONDS[difficulty]`. `_grade_difficulty()` calls `_grade_difficulty_and_effort(...)[0]`.
     - `compute_difficulty_quotas(max_tasks: int, strategy: str, difficulty_mix: tuple[int, int, int] | None) -> dict[str, int] | None`: returns `None` when `max_tasks <= 3` or `strategy != "balanced"` or `difficulty_mix is None`; otherwise applies exact Spec §3.4.2 Hamilton Largest Remainder with `hard_cap` and `Medium > Easy > Hard` tie-break.
   - `MineConfig` (`line 410`): updates `min_src_lines=5`, `max_src_lines=250`, `max_src_files=6` and adds `max_hunks=24`, `max_test_added_lines=1000`, `difficulty_mix=DEFAULT_DIFFICULTY_MIX`, `slice_on_shortfall=True`, `slice_tool=DEFAULT_SLICE_TOOL`, `slice_model=DEFAULT_SLICE_MODEL`, `slice_command_template=None`, `slice_timeout_seconds=180`, `slice_max_attempts=2`, `slice_max_parents=3`.
   - `validate_mine_config()` (`line 501`): rejects `bool` on all integer config fields, enforces `max_hunks >= 1`, `max_test_added_lines >= min_test_added_lines`, validates `difficulty_mix` (when `config.difficulty_mix is not None`) as 3 non-bool ints `>= 0` summing to `100`, `slice_timeout_seconds` `1..86400`, `slice_max_attempts` `1..5`, `slice_max_parents >= 1`, and when `slice_on_shortfall` is `True`, validates non-empty `slice_model` and `create_adapter(MatrixEntry(tool=config.slice_tool, model=config.slice_model, command_template=config.slice_command_template))`.
   - Gate 11 & Gate 12 (`line 2513`): check `src_lines < config.min_src_lines`, `effective_src_lines > config.max_src_lines`, `len(src_files) > config.max_src_files`, `hunk_count > config.max_hunks` under `size_bounds`, and `test_added_lines < config.min_test_added_lines` under `no_test_additions` vs `test_added_lines > config.max_test_added_lines` under `size_bounds`. When a commit passes Gates 1-10 and `test_added_lines >= config.min_test_added_lines` with `60 <= src_lines <= 1200` and (`src_lines > config.max_src_lines` or `effective_src_lines > config.max_src_lines` or `hunk_count >= 2` or `len(src_files) >= 2`), record a `_SliceableParent` candidate (`quality_score`, `commit_ts`, `scan_order`, `commit_sha`, `test_code_files`, `file_statuses`), excluding any commit already selected as a direct task (`commit_sha in selected_shas`).
   - `history_mode == "auto"` (`line 2735`): run merge fallback whenever `len(candidates) < cfg.max_tasks` OR (when `quotas is not None`) any tier `t` has fewer candidates in `candidates` than `quotas[t]`.
   - Stratified selection & shortfall slicing (`line 2740`): when `quotas is not None`, run category-balanced selection per tier `("Easy", "Medium", "Hard")` sharing `used_src_files`/`seen_dirs`, verifying candidates on demand when `effective_verify`; never backfill unmet `Easy`/`Medium` slots with `Hard`; compute `remaining_shortfall` for `"Easy"` and `"Medium"`. If any `"Easy"`/`"Medium"` shortfall remains and `cfg.slice_on_shortfall and not cfg.dry_run` and `cfg.min_src_lines <= 120` (skipping slicing rather than raising if caller set `min_src_lines > 120`), invoke `CommitSlicer` with `SliceConfig(target_difficulties=tuple(t for t in ("Easy", "Medium") if remaining_shortfall.get(t, 0) > 0), min_src_lines=cfg.min_src_lines, max_src_files=min(cfg.max_src_files, 4), max_hunks=min(cfg.max_hunks, 14), max_test_added_lines=cfg.max_test_added_lines, verify_cmd=cfg.verify_cmd, verify_timeout=cfg.verify_timeout, ...)` on up to `cfg.slice_max_parents` eligible parents sorted by `(-quality_score, -commit_ts, scan_order)` (excluding `selected_shas`; catching missing CLI / runtime exceptions into `slicer_warnings` non-fatally), accepting slices only while `remaining_shortfall.get(slice.difficulty, 0) > 0` until `Easy`/`Medium` shortfalls hit `0`; record remaining deficits in `summary.difficulty_shortfalls`.
   - Meta & TaskLoader: extend `_build_mined_meta()` (`line 2234`) to all `20` Spec §3.3.A keys; extend `MinedCandidateSummary` and `MiningSummary` with Spec §3.3.C.2 fields; write `TASK-NNN-<parent_sha7>-sK` (`commit_sha=parent_sha`, `short_id=TASK-NNN`) and `test_cmd.txt` for sliced tasks; harden `TaskLoader.load_tasks()` (`line 2166`) with strict `not isinstance(val, bool) and isinstance(val, int)` bounds for `effort_score` (`0..100`, default `0`) and `recommended_timeout_seconds` (`1..86400`, default `None`), plus optional `difficulty`, `task_origin`, `parent_commit`, `slicer_model`.

3. **Hybrid Hunk-Indexed Commit Slicer (`src/swe_ai_bench/slicer.py`)**:
   - Export `IndexedHunk`, `SliceConfig`, `VerifiedSlice`, `SliceSummary`, `CommitSlicer`, `write_verified_slices`, and schema constants per Spec §3.3.B and §3.3.C.3.
   - `index_commit_hunks(sliced_commit_sha)`: resolves `git rev-parse --verify <ref>^{commit}` (rejecting root commits, empty/binary diffs, and commits missing either source or test code via `classify_changed_path`), determines immediate `base_sha` (`<sliced_commit_sha>^`), and indexes source hunks `H1..Hk` and test hunks `T1..Tm` from `git diff --no-renames <base_sha> <sliced_commit_sha>` with 1-based local `line_idx` over `+`/`-` lines.
   - `_extract_slice_plan_json(stdout, transcript_path)`: strips optional Markdown fences (`_unwrap_outer_markdown_fence`), checks first for a direct `CommitSlicePlan` JSON object (`"slices"` in root dict or dict-valued `"result"` / `"response"` / `"output"` / `"content"` envelope), and falls back to `refiner.extract_synthesized_markdown(stdout, transcript_path=...)` + fence stripping + JSON parse.
   - Strict validation & path safety: reject additional keys, bad regexes/ranges, empty `src_selections`/`test_selections`, unknown or duplicated `hunk_id`, duplicate or out-of-range `line_indices` (`bool` rejected), `..`/leading `/` paths, and files not in the sliced commit.
   - Deterministic diff reconstruction: inside clean `WorktreeSandbox(repo_path, base_sha, isolation="none")`, reconstruct each touched file from its `base_sha` snapshot by applying selected hunk/line edits in forward hunk order (supporting `A`/`M`/`D` and partial hunk subsets via offset tracking), `git add -N -- <newly_added_paths>`, and run `git diff --no-renames -- <selected_src_files>` + `git diff --no-renames -- <selected_test_files>`.
   - Enforce all 4 Spec §3.4.3 gates:
     1. Per-file `Counter[(op, line_text)]` multiset subset `<=` original commit diff.
     2. `_grade_difficulty_and_effort` tier matches `config.target_difficulties` (preventing unwanted `Hard` slices) and `SliceConfig` size bounds.
     3. Fresh `WorktreeSandbox(repo_path, base_sha, isolation="none")` base-fail (`apply_patch(slice_test_diff)` -> exit `!= 0`) then oracle-pass (`apply_patch(slice_src_diff)` -> exit `== 0`) using `config.verify_cmd` or `_infer_test_cmd`.
     4. `refiner.verify_synthesized_prompt` using `refiner.extract_public_contracts_from_diff`, `miner._extract_test_cli_flags`, and `miner._extract_test_contract_literals`; retry up to `config.max_attempts` with compiler/test stderr + `refiner._format_retry_feedback` inside a fresh empty `tempfile.TemporaryDirectory` wrapped in `IsolatedGlobalAgentEnv` with `isolate_global_config=True`, `sandbox_isolation="full"`, `mcp_config_path=iso.empty_mcp_config_path`.
   - `slice-tasks` overwrite/append handling via `write_verified_slices(output_dir, slices, *, overwrite=False)`: scans `_scan_existing_tasks(output_dir)`, deletes old folders matching `sliced_commit_sha[:7]` (`slice.parent_sha[:7]`) when `overwrite=True`, allocates strictly monotonic `TASK-{idx:03d}-{slice.parent_sha[:7]}-s{k}`, writes all task files (`base_commit.txt`, `prompt.md`, `test_patch.diff`, `ground_truth.diff`, `meta.json` v1.7.0, optional `test_cmd.txt`), and returns `list[TaskSpec]`.

4. **Runner `--timeout auto` & CLI Contracts (`src/swe_ai_bench/runner.py`, `src/swe_ai_bench/cli.py`)**:
   - `BenchmarkOrchestrator.__init__`: accepts `timeout_seconds: int | str = 600` (exact `"auto"` or non-bool `int` in `1..86400`; raises `ValueError` on `bool`, floats, or numeric strings like `"600"`). Stores `self.timeout_auto: bool = (timeout_seconds == "auto")` and `self.timeout_seconds: int = 600 if self.timeout_auto else int(timeout_seconds)`.
   - `_resolve_effective_timeout(task: TaskSpec, entry: MatrixEntry) -> int`: returns `entry.timeout_seconds` if not `None`; else `task.recommended_timeout_seconds or DIFFICULTY_TIMEOUT_SECONDS.get(task.difficulty, self.timeout_seconds)` when `self.timeout_auto`; else `self.timeout_seconds`.
   - Wire `_resolve_effective_timeout` at `_compute_run_content_hash` (`line 219`), `evaluate_single_run` (`line 436`), `run_all._execute_job` (`line 790`), and `_compute_baseline_for_task` (`line 300`).
   - `cli.py`:
     - Add `_coerce_timeout_cli_value(raw: str) -> int | str` so `run --timeout` defaults to `600` (`int`), parses `"auto"` to `"auto"`, parses valid integer strings to `int`, and leaves malformed strings as `str` validated in `main()` (`exit 2`).
     - Update `mine-tasks` defaults (`--min-lines 5`, `--max-lines 250`, `--max-files 6`), add `--max-hunks`, `--max-test-lines`, `--difficulty-mix`, explicit paired `--slice-on-shortfall`/`--no-slice` (`default=True`), `--slice-tool`, `--slice-model`, `--slice-command-template`, `--slice-timeout`, `--slice-max-attempts`, `--slice-max-parents`, and format shortfalls/sliced counts/warnings in `_format_mining_summary()`.
     - Add `slice-tasks` subcommand implementing all Spec §3.4.4 flags and exit codes (`0`, `1`, `2`).

5. **Bounded Legacy-Test Migrations**:
   - `tests/test_runner_and_report.py`: update `lines 784-786` default assertions to `(5, 250, 6)` + assert new `mine-tasks` & `--timeout auto` defaults; pass `min_src_lines=1` at `lines 107, 606` and `--min-lines 1` at `lines 876, 889`; at `line 938`, add a `>=5`-line commit in that test's local repo setup without changing shared `_init_demo_git_repo` (preserving `tests/test_matrix_hardening.py:2062`).
   - `tests/test_sandbox_and_miner.py`: update `expected_meta_keys` (`lines 284-299`) to `20` keys and pass `min_src_lines=1` at `lines 93, 115, 280, 349`.
   - `tests/test_matrix_hardening.py`: pass `MineConfig(max_tasks=1, min_src_lines=1)` at `lines 1132, 1391, 1757`, and pre-populate `tasks_dir` at `line 1546` (`test_cli_run_defaults_wiring_pricing_and_matrix_example_native_codex`) with `GitTaskMiner(self.repo_dir).mine_tasks(output_dir=tasks_dir, config=MineConfig(max_tasks=1, min_src_lines=1))` so `pass_code` targets `c1_sha` without changing `_init_demo_git_repo` or `line 2062` (`ground_truth_lines_changed == 2`).
   - `tests/test_miner_representative.py`: update `test_category_and_difficulty_grading_in_meta_json` (`lines 737-793`) to pass `min_src_lines=1`, expand `med_sha` (`line 737`) to `>45` production lines (`<=120`, `<=4` files, `<=14` hunks, e.g., `24` helpers `= 48` + `2 = 50` lines, `effort_score = 29`, `effective_src_lines = 50 > 45 -> "Medium"`), expand `hard_sha` (`line 749`) to span `5` source files (or `>120` lines) for `"Hard"`, and assert all `20` `meta.json` keys; update `line 1002` (`difficulty_mix=None, slice_on_shortfall=False, min_src_lines=1`) and remaining `<5`-line fixture calls (`lines 143, 177, 474, 498, 541, 583, 674, 707, 716, 884, 891, 900, 907, 914, 922, 991, 1009, 1113, 1143, 1160, 1231, 1270, 1287, 1308, 1342, 1364, 1374, 1384, 1419, 1449, 1570, 1618, 1628`) with `min_src_lines=1`.
   - `tests/test_prompt_quality.py`: pass `--min-lines 1` at `line 964` (`cli_main(["mine-tasks", ...])`), pass `min_src_lines=1` on `<5`-line `MineConfig` calls (`lines 214, 511, 603, 918, 954, 1546, 1605`), and expand `src/auto_unready.py` at `line 1184` to `>=5` production lines while keeping `'configured (not probed)'` so `cli_main(["run", ... "--strict-tasks"])` (`lines 1200-1214`) auto-mines it cleanly and exits `2`.

---

## 2. File Change Map

*Target Scope & File Boundary (`Create | Modify | Delete`) & Zero-Decision Rule: Every path, helper, and test file touched by `v1.7.0` is settled below.*

| Path | Change Type | Purpose / Description |
| :--- | :--- | :--- |
| `src/swe_ai_bench/models.py` | Modify | Add `difficulty`, `effort_score`, `recommended_timeout_seconds`, `task_origin`, `parent_commit`, and `slicer_model` with backward-compatible defaults on `TaskSpec` |
| `src/swe_ai_bench/sandbox.py` | Modify | Extract reusable `IsolatedGlobalAgentEnv` context manager from `WorktreeSandbox` (`isolated_home`, `isolated_brain_dir`, `isolated_codex_home`, `empty_mcp_config_path`, `build_env`) |
| `src/swe_ai_bench/miner.py` | Modify | Add language verbosity normalization, composite `effort_score` & `_grade_difficulty_and_effort`, `5..250` / `6f` / `24h` / `1000` test-line bounds, `compute_difficulty_quotas`, strict non-backfill shortfall selection, shortfall slicing hookup, `20`-key `meta.json`, `_TASK_MINED_SHA_RE` slice support, and hardened `TaskLoader` |
| `src/swe_ai_bench/slicer.py` | Create | Implement `CommitSlicer`, `IndexedHunk`, `SliceConfig`, `VerifiedSlice`, `SliceSummary`, `write_verified_slices`, deterministic hunk indexing, isolated CLI execution, strict line-subset reconstruction, 4 verification gates with bounded retry, and path/schema validation |
| `src/swe_ai_bench/runner.py` | Modify | Support `timeout_seconds="auto"` in `BenchmarkOrchestrator` and wire `_resolve_effective_timeout` into `_compute_run_content_hash`, `_compute_baseline_for_task`, `evaluate_single_run`, and `run_all._execute_job` |
| `src/swe_ai_bench/cli.py` | Modify | Update `mine-tasks` defaults and add `--max-hunks`, `--max-test-lines`, `--difficulty-mix`, `--slice-on-shortfall`/`--no-slice`, `--slice-*` options + summary output; add `slice-tasks` subcommand; support `run --timeout auto` with fail-fast exit `2` |
| `tests/test_runner_and_report.py` | Modify | Migrate default CLI bounds (`5, 250, 6`), pass `--min-lines 1` / `min_src_lines=1` for legacy `2`-line fixture runs, and keep line `938` auto-mining working on a `>=5`-line local commit |
| `tests/test_sandbox_and_miner.py` | Modify | Migrate `expected_meta_keys` (`14 -> 20` keys) and pass `min_src_lines=1` for `2`-line `_init_demo_git_repo` miner assertions |
| `tests/test_matrix_hardening.py` | Modify | Pass `min_src_lines=1` in the `3` helper `mine_tasks` calls (`lines 1132, 1391, 1757`) and pre-populate `tasks_dir` at `line 1546` with `MineConfig(max_tasks=1, min_src_lines=1)`, leaving line `2062` (`ground_truth_lines_changed == 2`) intact |
| `tests/test_miner_representative.py` | Modify | Migrate `med_sha`, `hard_sha`, & `meta.json` `20`-key test (`lines 737-793`), preserve 6-task category Pass 2 fill invariant (`line 1002`), and pass `min_src_lines=1` on `<5`-line synthetic `MineConfig` runs |
| `tests/test_prompt_quality.py` | Modify | Pass `--min-lines 1` at `line 964`, `min_src_lines=1` on `<5`-line synthetic `MineConfig` calls (`lines 214, 511, 603, 918, 954, 1546, 1605`), and expand `src/auto_unready.py` (`line 1184`) to `>=5` production lines for auto-mining `--strict-tasks` |
| `tests/test_fair_scoping_and_quotas_v17.py` | Create | Dedicated TDD tests for Stories 1, 2, & 4 (`min_src_lines=5`, Go `1.3x` normalization & `max_test_added_lines=1000`, `effort_score` boundaries, Hamilton quotas + `hard_cap` for `N=4..10`, strict no-Hard-backfill shortfall, `TaskLoader` strict int/bool validation, `--timeout auto` precedence & `content_hash`) |
| `tests/test_commit_slicer_v17.py` | Create | Dedicated TDD tests for Stories 3 & 5 (`CommitSlicer` hunk indexing, JSON envelope unwrapping, `line_indices` partial hunk reconstruction, `git add -N` new files, 4 mandatory verification gates, bounded retry feedback, `IsolatedGlobalAgentEnv`, path traversal & fabricated-line rejection, `--no-slice`/`--dry-run`/missing CLI fallback, and standalone `slice-tasks` exit `0`/`1`/`2`) |
| `docs/FEATURE-MAP.md` | Modify | Document `v1.7.0` `mine-tasks` bounds/quotas/slicing, new `slice-tasks` command, and `run --timeout auto` |
| `README.md` | Modify | Document fair task scoping, `30/50/20` quotas, `slice-tasks`, `--no-slice`, and `run --timeout auto` in CLI & Quickstart sections |

---

## 3. Micro-Stepped Execution Groups

### Execution Group 1: `models.py`, `sandbox.py` (`IsolatedGlobalAgentEnv`), & Fair Scoping / Quota `miner.py` (TDD)
- [x] **Step 1.1 (Red)**: Create `tests/test_fair_scoping_and_quotas_v17.py` with failing tests for `TaskSpec` `v1.7` defaults, `IsolatedGlobalAgentEnv` standalone + `WorktreeSandbox` delegation, `min_src_lines=5`, Go `1.3x` normalization & `max_test_added_lines=1000`, `effort_score` tiers (`300/600/900`), `compute_difficulty_quotas` (`N <= 3` vs `N=4..10`, tie-breaks, `hard_cap`), strict no-Hard-backfill shortfall, `20`-key `meta.json`, and `TaskLoader` boolean/out-of-range rejection. Confirm new tests fail before production edits.
- [x] **Step 1.2 (Green)**: Implement `TaskSpec` additions in `src/swe_ai_bench/models.py`, extract `IsolatedGlobalAgentEnv` in `src/swe_ai_bench/sandbox.py`, and implement bounds, language normalization, `_grade_difficulty_and_effort`, `compute_difficulty_quotas`, stratified selection, `20`-key `_build_mined_meta`, `_TASK_MINED_SHA_RE`, and `TaskLoader` hardening in `src/swe_ai_bench/miner.py`.
- [x] **Step 1.3 (Migrate & Refactor)**: Update existing synthetic fixture calls across `tests/test_runner_and_report.py`, `tests/test_sandbox_and_miner.py`, `tests/test_matrix_hardening.py`, `tests/test_miner_representative.py`, and `tests/test_prompt_quality.py` per the File Change Map; run `make verify`.

### Execution Group 2: Hybrid Hunk-Indexed `CommitSlicer` (`src/swe_ai_bench/slicer.py`) & Shortfall Hookup (TDD)
- [x] **Step 2.1 (Red)**: Create `tests/test_commit_slicer_v17.py` with failing tests covering `index_commit_hunks` (`H1..Hk` / `T1..Tm`, root/binary/no-test rejection), `_extract_slice_plan_json` (direct `CommitSlicePlan` dict, nested dict `"result"`, and `extract_synthesized_markdown` fallback), partial-hunk line reconstruction + `git add -N` newly created files, strict `(op, line_text)` multiset subset check, path traversal / duplicate-index / fabricated-line rejection, base-fail/oracle-pass verification + bounded retry feedback, `verify_synthesized_prompt` leak rejection, `IsolatedGlobalAgentEnv` adapter wiring (`sandbox_isolation="full"`, `empty_mcp_config_path`), and `mine-tasks` automatic shortfall slicing (filling unmet `Easy`/`Medium` slots while keeping unmet shortfalls accurate when slicer CLI is missing or disabled via `--no-slice`/`--dry-run`). Confirm tests fail before production edits.
- [x] **Step 2.2 (Green)**: Implement `src/swe_ai_bench/slicer.py` (`IndexedHunk`, `SliceConfig`, `VerifiedSlice`, `SliceSummary`, `CommitSlicer`, `write_verified_slices`) and wire shortfall parent collection + lazy `CommitSlicer` shortfall resolution into `src/swe_ai_bench/miner.py`.
- [x] **Step 2.3 (Refactor)**: Extract small cohesive helpers (`_reconstruct_sliced_files`, `_validate_slice_selections`, `_check_line_multiset_subset`), confirm zero lint warnings and zero duplicated logic, and run `make verify`.

### Execution Group 3: Runner `--timeout auto` & CLI (`mine-tasks`, `slice-tasks`, `run`) Integration (TDD)
- [x] **Step 3.1 (Red)**: Add failing tests in `tests/test_fair_scoping_and_quotas_v17.py` and `tests/test_commit_slicer_v17.py` for `BenchmarkOrchestrator` `timeout_seconds="auto"` validation & `_resolve_effective_timeout` precedence (`MatrixEntry.timeout_seconds` > `TaskSpec.recommended_timeout_seconds` > `DIFFICULTY_TIMEOUT_SECONDS` > `600`) across `_compute_run_content_hash`, `_compute_baseline_for_task`, `evaluate_single_run`, and `run_all._execute_job`, plus CLI parser & `cli_main` tests for `mine-tasks` new flags (`--no-slice`, `--difficulty-mix`, `--max-hunks`, `--max-test-lines`), `slice-tasks` exit `0`/`1`/`2`, and `run --timeout auto` / invalid `--timeout` exit `2`.
- [x] **Step 3.2 (Green)**: Update `src/swe_ai_bench/runner.py` and `src/swe_ai_bench/cli.py` (`build_parser`, `_coerce_timeout_cli_value`, `_format_mining_summary`, `mine-tasks`, `slice-tasks`, `run`) to satisfy all Group 3 tests.
- [x] **Step 3.3 (Refactor)**: Verify `ruff` / `mypy` / `unittest` pass cleanly across all test files and run `make verify`.

### Execution Group 4: Documentation, Feature Map & Proof
- [x] **Step 4.1**: Update `docs/FEATURE-MAP.md` and `README.md` with accurate `v1.7.0` CLI flags, bounds, quota defaults, `slice-tasks` usage, and `--timeout auto` behavior (zero workstation paths).
- [x] **Step 4.2**: Regenerate docs index if needed (`python3 .sdlc/scripts/generate_docs_index.py`), run full verification proof (`make verify`, `make eval`, `python3 .sdlc/scripts/check_docs_chain.py --require-plan-for-code --base main`), and confirm `git status` is clean.

### Execution Group 5: Ship (Stage 5, `pr-review` only)
- [x] **Ship**: `pr-review` ticks this box and, in the same edit, sets `status: shipped` and `shipped: <sha>` (the implementation commit) on the feature branch before the merge. The engineer never ticks it.

---

## 4. Risk Matrix & Mitigations

| Risk | Severity | Mitigation Strategy |
| :--- | :--- | :--- |
| Tightened default miner bounds (`min_src_lines=5`) break existing `2`-line synthetic tests (`_init_demo_git_repo`) | High | Explicitly migrate each inventoried test call site (`min_src_lines=1` / `--min-lines 1`) and use a local `>=5`-line commit only in `test_runner_and_report.py:938` so `tests/test_matrix_hardening.py:2062` stays untouched. |
| Circular import between `miner.py` (`_evaluate_commit_static`, `_extract_test_*`) and `refiner.py` (`verify_synthesized_prompt`) when wiring `CommitSlicer` | Medium | `slicer.py` imports from `miner.py` and `refiner.py`; `miner.py` imports `CommitSlicer, SliceConfig` lazily inside `mine_tasks_with_summary()`. |
| LLM slicer emits partial hunk `line_indices` that collide when applied sequentially or reference non-existent lines | High | Reconstruct target files deterministically from parent commit file snapshots by applying validated 1-based hunk line operations sorted by `(old_start, new_start)`, run `git add -N` + `git diff`, verify strict `(op, line_text)` multiset subset, and verify fail-on-base/pass-on-oracle in `WorktreeSandbox`. |
| LLM slicer CLI binary absent or unauthenticated on offline/CI machines when default `slice_on_shortfall=True` triggers | High | `validate_mine_config` verifies tool adapter registration upfront (`exit 2` only for invalid tool/args), while missing binaries/timeouts/non-zero exits in `mine-tasks` shortfall slicing log `slicer_warnings` and exit `0` preserving unmet `difficulty_shortfalls` (`--no-slice` skips slicing completely). Standalone `slice-tasks` fails closed with exit `1`. |
| Python `isinstance(True, int)` bypasses `recommended_timeout_seconds` / `effort_score` / CLI bounds validation | Medium | Guard every integer validation path in `TaskLoader`, `MineConfig`, `SliceConfig`, `CommitSlicer`, and `BenchmarkOrchestrator` with `not isinstance(val, bool) and isinstance(val, int)`. |

---

## 5. Proof of Correctness & Harness

- [x] **Command**: `make verify` exits code 0 (zero test failures, zero lint warnings, zero `TODO`/`FIXME` in diff).
- [x] **Command**: `make eval` exits code 0 (`5/5` SDLC eval cases passing).
- [x] **Command**: `python3 .sdlc/scripts/check_docs_chain.py --require-plan-for-code --base main` exits code 0.
- [x] **Unit & Integration Tests**: `tests/test_fair_scoping_and_quotas_v17.py`, `tests/test_commit_slicer_v17.py`, and all existing suites pass via `make test`.
- [x] **Zero Anti-Shortcuts**: No `TODO`, `FIXME`, fake mocks in production paths, or weakened assertions.
