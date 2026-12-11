---
slug: benchmark-matrix-hardening
kind: plan
status: shipped
shipped: 23841ec
approved_by: "@cc4i"
approved_on: 2026-12-10
parent: docs/specs/2026-12-10-benchmark-matrix-hardening-design.md
---

# Plan: Benchmark Matrix Hardening

**Linked Spec**: [`2026-12-10-benchmark-matrix-hardening-design.md`](../specs/2026-12-10-benchmark-matrix-hardening-design.md)  
**Author**: @cc4i (with Plan Author)  
**Date**: 2026-12-10  

---

## 1. Scope & Strategy

- **Objective**: Implement all P0 and P1 contracts in `docs/specs/2026-12-10-benchmark-matrix-hardening-design.md` — contamination-free `base_commit` sandboxes, process-group timeout cleanup, safe CLI argv/native adapters (`antigravity`, `claude-code`, `codex`), normalized prompt-cache telemetry & configurable pricing, polyglot test parsing with lazy per-task `FAIL_TO_PASS`/`PASS_TO_PASS` baselines, content-hashed resume & per-run forensic artifacts, `--repeats k`, `--concurrency N`, and fair Pareto/stratified reporting — using pure Python 3.14+ stdlib with zero external runtime dependencies.
- **Strategy**: Strict behavioral TDD (`Red -> Green -> Refactor` ending with `make verify`) across 6 sequential build/documentation execution groups ordered along the true acyclic module dependency graph (`models.py` -> `sandbox.py` -> `adapters.py` -> `telemetry.py` -> `report.py` -> `runner.py` -> `cli.py`), plus Group 7 (`Ship`, Stage 5 only).
- **Estimated Execution Groups**: 6 sequential TDD implementation/documentation groups + Group 7 (`Ship`).

### Affected Callers & Blast Radius

Verified via direct source inspection across `src/swe_ai_bench/` and `tests/`:

- `src/swe_ai_bench/models.py` (`MatrixEntry`, `TaskSpec`, `RunMeta`, `CorrectnessMetrics`, `EfficiencyMetrics`, `EconomicsMetrics`, `HygieneMetrics`, `BenchmarkRunRecord`): imported by `adapters.py`, `cli.py`, `miner.py`, `report.py`, `runner.py`, `tests/test_models_and_telemetry.py`, `tests/test_runner_and_report.py`.
- `src/swe_ai_bench/sandbox.py` (`WorktreeSandbox`, `run_command_in_worktree`, `_clean_git_env`): imported by `runner.py`, `miner.py`, `tests/test_sandbox_and_miner.py`, `tests/test_miner_representative.py` (`miner.py` stays untouched and continues using `WorktreeSandbox`'s unchanged public interface). New planned internal import edge: `adapters.py -> sandbox.py` (`_terminate_process_group`).
- `src/swe_ai_bench/adapters.py` (`BaseToolAdapter`, `AntigravityAdapter`, `ClaudeCodeAdapter`, `CommandTemplateAdapter`, `create_adapter`, `_resolve_transcript_file`, `resolve_brain_dirs`): imported by `runner.py`, `telemetry.py`, `cli.py`, `tests/test_models_and_telemetry.py`, `tests/test_runner_and_report.py`.
- `src/swe_ai_bench/telemetry.py` (`MODEL_PRICING_PER_1M`, `estimate_cost_usd`, `parse_agent_telemetry`, `parse_test_runner_output`, `calculate_diff_churn_score`, `detect_dependency_hallucinations`): imported by `runner.py`, `tests/test_models_and_telemetry.py` (patched via `swe_ai_bench.runner.parse_agent_telemetry` in `tests/test_runner_and_report.py:597`). New planned internal import edge: `report.py -> telemetry.py` (`is_telemetry_measured`).
- `src/swe_ai_bench/report.py` (`generate_reports`, `load_records_from_jsonl`, `load_task_catalog`, `DEFAULT_TASK_CATALOG`): imported by `runner.py`, `cli.py`, `tests/test_runner_and_report.py`, `tests/test_sandbox_and_miner.py`.
- `src/swe_ai_bench/runner.py` (`BenchmarkOrchestrator`): imported by `cli.py`, `tests/test_runner_and_report.py`.
- `src/swe_ai_bench/cli.py` (`DEFAULT_MATRIX`, `_load_matrix_file`, `build_parser`, `main`): imported by `src/swe_ai_bench/__main__.py`, `tests/test_runner_and_report.py`.

### Zero-Decision Technical Pins

Every contract below mirrors the approved spec with zero open implementation decisions:

1. **Models (`src/swe_ai_bench/models.py`)**:
   - `normalize_canonical_model(model: str) -> str`: `strip().lower()`, strip one trailing effort suffix from `("-xhigh", "-high", "-medium", "-low", "-max", "-none")`, then normalize `re.match(r"^(?:claude-)?(opus|sonnet|haiku)-(\d+)[.-](\d+)$", norm)` to `f"claude-{family}-{major}-{minor}"`; return normalized string.
   - `MatrixEntry` (frozen dataclass): add optional `id: str | None = None`, `label: str | None = None`, `canonical_model: str | None = None`, `argv: tuple[str, ...] | None = None`, `timeout_seconds: int | None = None`, `pricing: dict[str, float] | None = None`; add properties `config_id`, `display_label`, `effective_canonical_model`.
   - `RunMeta`: add `config_id: str = ""`, `label: str = ""`, `canonical_model: str = ""`, `trial_index: int = 1`, `content_hash: str = ""`, `artifact_dir: str = ""`; add `__post_init__()` backfilling empty `config_id` (`f"{self.tool}:{self.model}"`), empty `label` (`f"{self.tool} / {self.model}"`), and empty `canonical_model` (`normalize_canonical_model(self.model)`).
   - `CorrectnessMetrics`: add `failure_reason: str = "passed"`, `fail_to_pass_passed: int = 0`, `fail_to_pass_total: int = 0`, `pass_to_pass_passed: int = 0`, `pass_to_pass_total: int = 0`, `test_framework: str = "generic"`.
   - `EconomicsMetrics`: add `uncached_input_tokens: int = 0`, `cache_read_tokens: int = 0`, `cache_creation_tokens: int = 0`, `cache_hit_rate: float = 0.0`, `telemetry_source: str = "unknown"`, `cost_source: str = "estimated"`.
   - `BenchmarkRunRecord.from_dict(data)`: filter each nested sub-dict strictly to known dataclass field names; backfill missing `failure_reason` (`"passed"` if `pass_at_1` else `"timeout"` if `economics.timed_out` else `"test_failed"`), missing `uncached_input_tokens` (`max(0, prompt_tokens - cache_read_tokens - cache_creation_tokens)`), and missing `cache_hit_rate` (`round(cache_read_tokens / float(prompt_tokens), 4) if prompt_tokens > 0 else 0.0`).

2. **Isolated Sandbox & Process-Group Timeout Cleanup (`src/swe_ai_bench/sandbox.py`)**:
   - Module-level `_VENV_PTH_LOCK = threading.Lock()` and `_terminate_process_group(proc: subprocess.Popen[str]) -> None`:
     - Return early if `proc.poll() is not None`.
     - On POSIX (`os.name == "posix"` and `hasattr(os, "killpg")`): capture `pgid = os.getpgid(proc.pid)` before signaling; send `os.killpg(pgid, signal.SIGTERM)`; wait `proc.wait(timeout=1.0)`; ONLY inside `except subprocess.TimeoutExpired:` send `os.killpg(pgid, signal.SIGKILL)` and `proc.wait(timeout=2.0)`. Non-POSIX fallback uses `proc.terminate()` -> `TimeoutExpired(1.0)` -> `proc.kill()`.
   - Rewrite `run_command_in_worktree()` to spawn `subprocess.Popen(cmd, cwd=worktree_path, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=(os.name == "posix"))`, call `proc.communicate(timeout=timeout_seconds)`, and on `subprocess.TimeoutExpired` call `_terminate_process_group(proc)` followed by bounded drain `proc.communicate(timeout=2.0)` returning `(124, combined, True)`.
   - `WorktreeSandbox.__init__()`: initialize `self._snapshot_head_sha: str = ""` and `self.last_patch_error: str = ""`.
   - `WorktreeSandbox.__enter__()`:
     - Validate `self.base_commit` (reject empty, whitespace, `"\x00"`, or leading `"-"` with `ValueError`); resolve `resolved_sha` via `git rev-parse --verify --end-of-options <base_commit>^{commit}` and `resolved_git_dir` via `git rev-parse --absolute-git-dir` (using `_clean_git_env()`).
     - Create `self._parent_tmp = Path(tempfile.mkdtemp(prefix=self.prefix))` and `self.worktree_path = self._parent_tmp / "workspace"` inside a `try/except` that cleans up `self._parent_tmp` on failure.
     - Export tracked tree read-only from `resolved_git_dir` using private `tmp_index = self._parent_tmp / "export.index"` and `export_env = _clean_git_env() | {"GIT_DIR": resolved_git_dir, "GIT_WORK_TREE": str(self.worktree_path), "GIT_INDEX_FILE": str(tmp_index)}`: run `git -c core.autocrlf=false read-tree <resolved_sha>` and `git -c core.autocrlf=false checkout-index -a -f` with `cwd=self.worktree_path`, then `tmp_index.unlink(missing_ok=True)`.
     - Initialize standalone single-commit repo inside `self.worktree_path` (`git init -b main`, local `user.email`/`user.name`/`commit.gpgsign=false`/`core.autocrlf=false`, `git add -f -A`, `git commit --allow-empty --no-verify -m "Base snapshot (<resolved_sha[:12]>)"`), store `self._snapshot_head_sha = git rev-parse HEAD`, then call `self._ensure_venv_symlink()`.
   - `WorktreeSandbox.capture_diff_stats()`: reset tracked `uv.lock` from `base_ref = self._snapshot_head_sha or "HEAD"` (`git checkout <base_ref> -- uv.lock`), run `git add -N .`, and diff against `base_ref` (`git diff --numstat <base_ref>` and `git diff <base_ref>`) so agent `git add`/`git commit` edits are counted accurately and committed `uv.lock` edits remain excluded.
   - `WorktreeSandbox.apply_patch()`: reset `self.last_patch_error = ""`, reset validated patch targets from `base_ref = self._snapshot_head_sha or "HEAD"` (`git checkout <base_ref> -- <rel_target>`), and record containment error or `git apply` stderr into `self.last_patch_error` when returning `False`.
   - `WorktreeSandbox.__exit__()`: acquire `_VENV_PTH_LOCK` around `_restore_parent_venv_editable_pths()`, unlink `.venv` symlink, and `shutil.rmtree(self._parent_tmp, ignore_errors=True)` (zero `git worktree remove`/`prune` calls on `self.repo_path`).

3. **Adapters & Concurrent Transcript Isolation (`src/swe_ai_bench/adapters.py`)**:
   - Module-level `_CLAIMED_TRANSCRIPTS_LOCK = threading.Lock()` and `_CLAIMED_TRANSCRIPTS: set[str] = set()`.
   - `BaseToolAdapter.execute(..., concurrent_mode: bool = False)`:
     - Spawn `subprocess.Popen(..., start_new_session=(os.name == "posix"))`; on timeout call `_terminate_process_group(proc)`.
     - When `concurrent_mode=True`, suppress raw unlocked `print(...)` calls inside `execute()` (route step updates strictly through `step_callback`).
     - Maintain per-invocation `owned_conv_key: str | None = None`: when `concurrent_mode and brain_dir is None`, match a candidate conversation only if `conv_key == owned_conv_key` OR (`conv_key not in pre_existing_convs`, not in `_CLAIMED_TRANSCRIPTS`, and transcript text contains `str(worktree_path)` or `str(worktree_path.resolve())`), atomically claiming `conv_key` under `_CLAIMED_TRANSCRIPTS_LOCK` and assigning `owned_conv_key = conv_key` so subsequent live polls and the post-exit scan continue matching it while blocking sibling workers.
   - `ClaudeCodeAdapter`: `["claude", "-p", prompt, "--model", model, "--output-format", "json", "--dangerously-skip-permissions"]`, retaining `ANTHROPIC_MODEL` and `CLAUDE_MODEL` env vars.
   - `CodexAdapter`: `["codex", "exec", "--json", "--model", model, "--sandbox", "workspace-write", "--", prompt]`.
   - `CommandTemplateAdapter(command_template: str | None = None, argv: tuple[str, ...] | list[str] | None = None)`: raise `ValueError` if both are `None` or both are non-`None`; tokenize `command_template` via `shlex.split` once (or copy `argv`), validate non-empty `tokens` and `tokens[0].strip()`, and substitute per token in a single pass via `re.sub(r"\{model\}|\{prompt\}", lambda m: model if m.group(0) == "{model}" else prompt, tok)`.
   - `create_adapter(entry)`: `entry.argv` -> `CommandTemplateAdapter(argv=entry.argv)`; `entry.command_template` -> `CommandTemplateAdapter(command_template=entry.command_template)`; `antigravity`/`agy` -> `AntigravityAdapter()`; `claude-code`/`claude` -> `ClaudeCodeAdapter()`; `codex`/`codex-cli` -> `CodexAdapter()`; else `ValueError`.

4. **Prompt-Cache Telemetry, Pricing & Polyglot Parser (`src/swe_ai_bench/telemetry.py`)**:
   - Keep `MODEL_PRICING_PER_1M` keys and `(input, output)` 2-tuples intact.
   - Add `is_telemetry_measured(source: str) -> bool` (`source not in ("estimated", "missing")`).
   - Add `resolve_model_pricing(model, pricing_override=None, custom_pricing_catalog=None) -> tuple[float, float, float, float, str]`:
     - Returns `(input_rate, output_rate, cache_read_rate, cache_write_rate, rate_source)` where `rate_source` is `"custom_pricing"` (when matched via `pricing_override` or `custom_pricing_catalog`) or `"pricing_table"` (built-in `MODEL_PRICING_PER_1M`).
     - Lookup order: exact lowercased `model` -> exact `normalize_canonical_model(model)` -> longest non-`"default"` substring (case-insensitive) -> built-in `"default"`.
     - Default cache multipliers applied to both built-in rates and any override entry omitting `cache_read` or `cache_write`: Anthropic (`claude*`, `opus*`, `sonnet*`, `haiku*`) `0.10`/`1.25`, `gpt-4.1*` `0.25`/`1.00`, Gemini/other `gpt-*`/fallback `0.10`/`1.00`.
   - Extend `estimate_cost_usd(...)` with keyword-only `cache_read_tokens=0, cache_creation_tokens=0, uncached_input_tokens=None, pricing_override=None, custom_pricing_catalog=None` (`uncached = max(0, prompt_tokens - cache_read_tokens - cache_creation_tokens)` when `uncached_input_tokens is None`).
   - Extend `parse_agent_telemetry(..., *, tool_exit_code=0, pricing_override=None, custom_pricing_catalog=None)` with disjoint (`disjoint_read > 0 or disjoint_create > 0`) vs subset (`cached_input_tokens` / `cached_content_token_count` / `*_tokens_details.cached_tokens`) normalization, non-zero `obj_has_usage` guard, independent stdout vs transcript accumulators with exclusive merge (`max(t_out, s_out)`), provider `total_cost_usd` / `cost_usd` extraction, 6-value `telemetry_source`, 5-value `cost_source` precedence (`missing` -> `estimated` -> `custom_pricing` -> `provider` -> `pricing_table`), and returned fields `uncached_input_tokens`, `cache_read_tokens`, `cache_creation_tokens`, `cache_hit_rate`, `telemetry_source`, `cost_source`.
   - Add `parse_test_runner_details(output: str, exit_code: int) -> dict[str, Any]` (ANSI strip; ordered detection: strict JUnit XML root -> `go_test` JSONL/`-v` -> `cargo_test` -> `vitest`/`jest` -> `pytest` summing `failed` + `error` -> `unittest` -> `generic`; duration/`[ 50%]` stripping; non-zero exit floor `tests_failed >= 1`) and delegate `parse_test_runner_output()` to it.

5. **Fair Reports, Statistics, Stratification & SVG Pareto (`src/swe_ai_bench/report.py`)**:
   - Group summaries by `config_id = rec.meta.config_id or f"{rec.meta.tool}:{rec.meta.model}"`; group Axis 2 by `canonical_model = rec.meta.canonical_model or normalize_canonical_model(rec.meta.model)`.
   - Compute `repeats_observed = max((len(t_runs) for t_runs in by_task.values()), default=1)` per config.
   - Split `tok_eligible = (resolved > 0) and all(is_telemetry_measured(r.economics.telemetry_source) for r in resolved_runs)` vs `cprt_eligible = (resolved > 0) and all(is_telemetry_measured(r.economics.telemetry_source) for r in runs)`.
   - Compute cohort bounds strictly over resolved configs (`resolved == 0` gets `has_resolved_scores = False`, `0.0` scores, `N/A` sub-score rendering, `⚖️ Contender` badge); non-`tok_eligible` configs render `"N/A (est.)"` for Token Efficiency and are excluded from `min_tok`; non-`cprt_eligible` configs are excluded from `Lowest CPRT` and Pareto.
   - Symmetric `1.0x` churn `round(100.0 / (1.0 + abs(math.log(resolved_avg_churn))), 1)`; per-repeat `hygiene_clean_score = round(max(0.0, 100.0 - ((total_regressions / max(1, repeats_observed)) * 15.0) - ((total_lint_warnings / max(1, repeats_observed)) * 10.0)), 1)`.
   - Match winner badges strictly by `s["config_id"] == winner_a1["config_id"]` / `winner_a2["config_id"]`; decouple scorecard grid rendering from `winner_a1`/`winner_a2` presence (rendering neutral `"No configuration resolved any task"` banner plus all `⚖️ Contender` scorecards when zero configs resolve).
   - Render `Cache Hit %`, `Failure Reason`, Wilson 95% CI, `pass@k`, and `pass^k` in `report.md` and `report.html`; key Per-Task HTML chart by `(task_id, config_id)` with multi-trial aggregation (`c_t/n_t` pass count + mean latency/tokens/churn).
   - Extend `load_task_catalog()` allowlist with `category` (default `"other"`) and `language` (inferred from `files` after stripping `" (+more)"` and splitting `,`/`|`, frequency + alphabetical tie-break, fallback `"unknown"`). Add stratified Category, Difficulty, and Language breakdown sections.
   - Add `compute_pareto_frontier(summaries: list[dict[str, Any]]) -> set[str]` returning Pareto-optimal `config_id` strings; render inline offline `<svg>` Pareto chart in `report.html` (empty-state notice on 0 eligible; padded X-axis `[max(0.0, cprt * 0.8), max(0.01, cprt * 1.2)]` when `min_cprt == max_cprt`) and `⭐ Pareto` tags in `report.md`/`report.html`.
   - Escape ALL dynamic HTML/SVG strings with `html.escape()` (fixing `report.py:528` and `report.py:382`) and escape Markdown cells with `_escape_md_cell()` (`|` and `\r`/`\n`); write `results.jsonl`, `report.md`, and `report.html` atomically via sibling temp file + `os.replace()`.

6. **Hardened Orchestrator, Baselines, Artifacts, Resume & Parallelism (`src/swe_ai_bench/runner.py`)**:
   - Extend `BenchmarkOrchestrator.__init__()` with default `timeout_seconds: int = 600` and optional `repeats: int = 1`, `concurrency: int = 1`, `pricing_overrides: dict[str, dict[str, float]] | None = None`, `run_baseline: bool = True`; validate `1 <= repeats <= 100`, `1 <= concurrency <= 64`, `1 <= timeout_seconds <= 86400`, and unique `config_id` when `matrix` is non-empty (preserving `matrix=[]` support).
   - Add `_run_command_with_timeout(self, worktree_path: Path, cmd: list[str], timeout_seconds: int | None = None) -> tuple[int, str, bool]` delegating to `run_command_in_worktree(..., timeout_seconds=timeout_seconds or self.timeout_seconds)`, and keep `_run_command_in_worktree(self, worktree_path: Path, cmd: list[str]) -> tuple[int, str]` returning its existing 2-tuple (`rc, out`) by delegating to `_run_command_with_timeout(...)[:2]`.
   - Extend `evaluate_single_run(..., trial_index: int = 1, content_hash: str = "", concurrent_mode: bool = False)`:
     - Use `effective_timeout = entry.timeout_seconds or self.timeout_seconds` for agent execution, verification command, and `content_hash`.
     - Compute `benchmark_run_id = f"{entry.config_id}-{task.task_id}".replace("/", "_")` when `self.repeats == 1 and trial_index == 1`, else `f"{entry.config_id}-{task.task_id}-t{trial_index}".replace("/", "_")`.
     - Compute `_make_safe_run_id(config_id, task_id, trial_index) -> str` (`<= 149` chars, `[A-Za-z0-9._-]`, 8-char SHA-256 suffix, `.resolve().relative_to()` verified under `output_dir/runs/`).
     - Forward `tool_exit_code=exec_res["tool_exit_code"]`, `pricing_override=entry.pricing`, and `custom_pricing_catalog=self.pricing_overrides` to `parse_agent_telemetry()`, reading new keys via `.get(..., default)` to preserve `_spy_parse` 10-key mock compatibility.
     - Persist `runs/<safe_run_id>/{agent.patch,verify.log,stdout.log,stderr.log}` with relative `meta.artifact_dir = f"runs/{safe_run_id}"`.
   - Add `_compute_run_content_hash(...) -> str` (16-char SHA-256 over canonical JSON with `test_patch_sha256`, `env_sha256`, `effective_timeout`, and `resolve_model_pricing(...)[:4]`).
   - Add `_get_or_compute_baseline(task)` guarded by per-task `threading.Lock`, called lazily ONLY inside `patch_ok is True` when `self.run_baseline is True` (never on `cli_missing` or `patch_apply_failed`). Apply node-ID completeness guard + aggregate fallback for non-verbose runners (`pytest -q`).
   - Enforce `cli_missing` (`tool_exit_code == 127`) short-circuit (`v_code=127, tests_passed=0, tests_failed=0, pass_at_1=False`), strict timeout-as-fail (`pass_at_1 = patch_ok and (not exec_res["timed_out"]) and (not v_timed_out) and (v_code == 0) and (regression_delta == 0)` while still running post-kill diff capture and diagnostic test verification + `agent.patch`/`verify.log`), and deterministic 7-value `failure_reason` precedence (`cli_missing` -> `patch_apply_failed` -> `timeout` -> `passed` -> `tool_error` -> `no_edits` -> `test_failed`).
   - Implement `run_all()` with slot map keyed by `(task_id, config_id, trial_index)` (cache hit requires matching non-empty `content_hash` AND `failure_reason != "cli_missing"`; completed jobs supersede stale slot records; deterministic sort `(task_idx, config_idx, trial_index)` + preserved unrelated pre-existing records), `ThreadPoolExecutor(max_workers=self.concurrency)` when `concurrency > 1`, `_io_lock`, atomic sibling-temp + `os.replace()` for `LIVE_STATUS.md`, and multi-active `LIVE_STATUS.md` board keyed by `(task_id, config_id, trial_index)`.

7. **CLI Validation & Matrix Examples (`src/swe_ai_bench/cli.py`, `examples/matrix.example.json`)**:
   - Raise `--timeout` default to `600` (`1..86400`) and add `--repeats` (`1..100`, default `1`), `--concurrency` (`1..64`, default `1`), and `--pricing <Path>` (default `None`) to `swe-ai-bench run`.
   - Add `_load_pricing_file(path: Path | None) -> dict[str, dict[str, float]] | None` and extend `_load_matrix_file()` with strict schema/bound validation (`id` `^[A-Za-z0-9._:-]{1,128}$` rejecting `"."`/`".."` and `".."` segments, `label` `1..160`, `canonical_model`/`model` `1..128`, `tool` `1..64`, `argv` non-empty list with `argv[0].strip() != ""`, load-time `shlex.split(command_template)` non-empty token check, `command_template`+`argv` mutual exclusion, unique effective `config_id`, `timeout_seconds` `1..86400` rejecting `bool`, `pricing` finite non-negative numbers rejecting `bool`/`NaN`/`Inf`).
   - Validate `--timeout` (`1..86400`), `--repeats`, `--concurrency`, `--test-cmd` (`shlex.split` non-empty), and `--lint-cmd` (`shlex.split` non-empty if supplied) in the fail-fast exit-2 block BEFORE mining tasks or creating output directories, and forward `repeats`, `concurrency`, and `pricing_overrides` to `BenchmarkOrchestrator(...)`.
   - Update `examples/matrix.example.json` so the `codex` entry uses native `CodexAdapter` (removing the superseded `command_template` while preserving the 4 `(tool, model)` pairs).

---

## 2. File Change Map

| Path | Change Type | Purpose / Description |
| :--- | :--- | :--- |
| `src/swe_ai_bench/models.py` | Modify | Add `normalize_canonical_model()`, extend `MatrixEntry`, `RunMeta` (with `__post_init__`), `CorrectnessMetrics`, `EconomicsMetrics`, and backward-compatible `BenchmarkRunRecord.from_dict()` |
| `src/swe_ai_bench/sandbox.py` | Modify | Replace attached `git worktree add` with read-only `git read-tree`/`checkout-index` single-commit snapshot, `_snapshot_head_sha` diff/reset base, `last_patch_error`, `_VENV_PTH_LOCK`, `_terminate_process_group()`, and `Popen`-based `run_command_in_worktree()` |
| `src/swe_ai_bench/adapters.py` | Modify | Fix `CommandTemplateAdapter` single-pass substitution + `argv` support, upgrade `ClaudeCodeAdapter` (`--model`, `--output-format json`), add `CodexAdapter`, PGID timeout kill, `concurrent_mode` print suppression, and `owned_conv_key` + `_CLAIMED_TRANSCRIPTS_LOCK` transcript attribution |
| `src/swe_ai_bench/telemetry.py` | Modify | Add disjoint/subset prompt-cache normalization, stdout/transcript double-count guard, `telemetry_source`/`cost_source`, `is_telemetry_measured()`, `resolve_model_pricing()`, cache-aware `estimate_cost_usd()`, and polyglot `parse_test_runner_details()` |
| `src/swe_ai_bench/report.py` | Modify | Group by `config_id`, Axis 2 by `canonical_model`, resolved-only cohort bounds & symmetric `1.0x` churn, split `tok_eligible`/`cprt_eligible`, `repeats_observed` hygiene normalization, Wilson 95% CI/`pass@k`/`pass^k`, decoupled zero-resolved cards, `Cache Hit %` & `Failure Reason`, stratified Category/Difficulty/Language tables, `compute_pareto_frontier()` + inline SVG Pareto chart, HTML/SVG/MD escaping fixes, atomic report writes |
| `src/swe_ai_bench/runner.py` | Modify | Add `_run_command_with_timeout()`, lazy once-per-task baseline (`_get_or_compute_baseline`), exact F2P/P2P regression & 7-value `failure_reason`, `content_hash` slot-supersede cache, per-run `runs/<safe_run_id>/` forensic artifacts, per-entry timeout & pricing forwarding, `--repeats k`, `--concurrency N` (`ThreadPoolExecutor`, `_io_lock`, atomic multi-active `LIVE_STATUS.md`) |
| `src/swe_ai_bench/cli.py` | Modify | Add `--repeats`, `--concurrency`, `--pricing` flags, `_load_pricing_file()`, extended `_load_matrix_file()` validation, fail-fast exit-2 validation for `--timeout`/`--repeats`/`--concurrency`/`--test-cmd`/`--lint-cmd`, and orchestrator wiring |
| `examples/matrix.example.json` | Modify | Switch `codex` entry to native `CodexAdapter` (removing superseded `command_template`) |
| `tests/test_matrix_hardening.py` | Create | Comprehensive unit and integration TDD test suite covering Spec Stories 1–5 (isolated sandbox, PGID kill, adapters/argv, prompt-cache normalization & pricing, polyglot parsers, fair scoring/stratification/SVG Pareto/XSS escaping, lazy baseline & F2P/P2P, `failure_reason`, forensic artifacts, content-hashed cache/supersede, `--repeats`, `--concurrency`, CLI validation) |
| `tests/test_models_and_telemetry.py` | Modify | Update `test_create_adapter_public_surface_only` for native `codex`/`codex-cli` support |
| `tests/test_sandbox_and_miner.py` | Modify | Verify `WorktreeSandbox` future-history isolation alongside existing `.venv`/`uv.lock`/`apply_patch` tests |
| `tests/test_runner_and_report.py` | Modify | Update `test_adapter_command_construction` for intact `CommandTemplateAdapter` prompt arg, `ClaudeCodeAdapter` JSON/`--model`, and `CodexAdapter` |
| `README.md` | Modify | Document isolated sandboxes, expanded `matrix.json` schema, native `codex` adapter, `--repeats`, `--concurrency`, `--pricing`, cache telemetry, polyglot parsing, fair scoring, and stratified/Pareto reports |
| `docs/FEATURE-MAP.md` | Modify | Update Section 3 CLI inventory for hardened `run` and `report` |
| `docs/INDEX.md` | Modify | Regenerate via `python3 .sdlc/scripts/generate_docs_index.py` |
| `src/swe_ai_bench/miner.py` | Modify | Amendments A1 & A2: Python interface-hint suppression requires name and all parameter names in commit text (A1-9); strip verification-stat lines (A1-10); Go `go test -v` auto-cmd, `--history-mode auto` merge-commit deduplication, and zero-body `sparse_commit_message` flagging (A2-5) |
| `tests/test_miner_representative.py` | Modify | Amendments A1 & A2: interface-hint/stat-line stripping tests (A1-9, A1-10) and Go `-v`/merge-dedup/zero-body tests (A2-5) |

---

## 3. Micro-Stepped Execution Groups

### Execution Group 1: Data Models, Contamination-Free Sandbox & Process-Group Timeout Cleanup (TDD)
- [x] **Step 1.1 (Red)**: Create `tests/test_matrix_hardening.py` (Group 1 tests) and extend `tests/test_sandbox_and_miner.py` with failing tests for `normalize_canonical_model`, extended `MatrixEntry`/`RunMeta.__post_init__`/`from_dict()` legacy backfills (including `timed_out` -> `"timeout"`), isolated `WorktreeSandbox` (1-commit history, future SHA unreachable, `.gitattributes` `export-ignore` preserved, bare repo, `base_commit` validation + cleanup, staged/committed agent edits & `uv.lock`/patch resets against `_snapshot_head_sha`, `last_patch_error`, `_VENV_PTH_LOCK`), and POSIX PGID grandchild termination in `run_command_in_worktree()`. Run `make test` to verify expected failures.
- [x] **Step 1.2 (Green)**: Implement `src/swe_ai_bench/models.py` and `src/swe_ai_bench/sandbox.py` to satisfy all Group 1 tests.
- [x] **Step 1.3 (Refactor & Verify)**: Refine types, docstrings, and cleanup paths; run `make verify` (must exit 0).

### Execution Group 2: CLI Adapters, Prompt-Cache Telemetry, Pricing & Polyglot Test Parser (TDD)
- [x] **Step 2.1 (Red)**: Add Group 2 failing tests to `tests/test_matrix_hardening.py` covering single-pass `CommandTemplateAdapter` (`command_template` + `argv`, constructor mutual-exclusion/empty `ValueError`, quotes/newlines, no `{model}`->`{prompt}` double-expansion), `ClaudeCodeAdapter`, `CodexAdapter` (`--` prompt guard), `BaseToolAdapter.execute()` PGID grandchild kill + `concurrent_mode` print suppression + `owned_conv_key` transcript claiming (live poll + post-exit scan without self-exclusion or cross-worker theft), disjoint/subset prompt-cache normalization, `"usage": {}` non-zero guard, stdout+transcript double-count guard (`max(t_out, s_out)`), `resolve_model_pricing()` precedence & cache multipliers (5-tuple including `rate_source` and omitted override defaults), `cost_source` / `telemetry_source`, and `parse_test_runner_details()` across JUnit XML (strict root + malformed fallback + stack-trace non-match), `go test -json`/`-v`, `cargo test`, `vitest`/`jest`, `pytest` (`failed + error`), `unittest -v`, and non-zero exit floor. Update contract assertions in `tests/test_models_and_telemetry.py` (`test_create_adapter_public_surface_only`) and `tests/test_runner_and_report.py` (`test_adapter_command_construction`). Run `make test` to verify expected failures.
- [x] **Step 2.2 (Green)**: Implement `src/swe_ai_bench/adapters.py` and `src/swe_ai_bench/telemetry.py` to satisfy all Group 2 tests.
- [x] **Step 2.3 (Refactor & Verify)**: Ensure zero lint/mypy warnings and `MODEL_PRICING_PER_1M` backward compatibility; run `make verify` (must exit 0).

### Execution Group 3: Fair Cohort Scoring, Statistics, Stratification & SVG Pareto Reports (TDD)
- [x] **Step 3.1 (Red)**: Add Group 3 failing tests to `tests/test_matrix_hardening.py` covering `config_id` grouping & winner identity matching, Axis 2 `canonical_model` pairing, resolved-only cohort bounds & decoupled zero-resolved `⚖️ Contender` scorecards (`N/A` sub-scores + neutral banner), symmetric `1.0x` churn (`1.0x` vs `0.3x` vs `2.0x`), split `tok_eligible` (`"N/A (est.)"` rendering) vs `cprt_eligible`, `repeats_observed` hygiene normalization, `Cache Hit %` & `Failure Reason` rendering, Wilson 95% CI + `pass@k` + `pass^k`, multi-trial Per-Task HTML chart keyed by `(task_id, config_id)`, `load_task_catalog()` `category`/`language` inference, stratified Category/Difficulty/Language sections, `compute_pareto_frontier()` + inline SVG Pareto chart (normal, 0-eligible, identical-CPRT padding), HTML/SVG/MD XSS & pipe/newline escaping (including `best_models` & `r.meta.task`), and atomic sibling-temp report writes. Run `make test` to verify expected failures.
- [x] **Step 3.2 (Green)**: Implement `src/swe_ai_bench/report.py` to satisfy all Group 3 tests.
- [x] **Step 3.3 (Refactor & Verify)**: Verify HTML/Markdown output cleanliness and zero lint/mypy warnings; run `make verify` (must exit 0).

### Execution Group 4: Hardened Orchestrator, Lazy Baselines, Forensic Artifacts, Resume & Parallelism (TDD)
- [x] **Step 4.1 (Red)**: Add Group 4 failing tests to `tests/test_matrix_hardening.py` covering `_run_command_with_timeout()` + 2-tuple `_run_command_in_worktree()` preservation, lazy once-per-task baseline (skipped on `cli_missing` / `patch_apply_failed` / `run_baseline=False`, reused across configs and concurrent workers), exact node-ID F2P/P2P vs `pytest -q` aggregate fallback, `regression_delta > 0` failing `pass_at_1`, strict agent timeout (`timed_out=True` -> `pass_at_1=False`, `failure_reason="timeout"` while still recording diagnostic `tests_passed`/`agent.patch`/`verify.log`), all 7 `failure_reason` classifications (including `v_timed_out=True` -> `"timeout"`), per-entry `timeout_seconds` and `pricing`/`pricing_overrides` forwarding, `benchmark_run_id` formatting, `content_hash` invalidation & slot supersede without duplicates, `cli_missing` non-caching retry, `runs/<safe_run_id>/{agent.patch,verify.log,stdout.log,stderr.log}` persistence & path containment, `--repeats k`, and `--concurrency N` (`ThreadPoolExecutor`, `_io_lock`, atomic writes, multi-active `LIVE_STATUS.md`, deterministic final sort order, concurrent transcript isolation). Run `make test` to verify expected failures.
- [x] **Step 4.2 (Green)**: Implement `src/swe_ai_bench/runner.py` to satisfy all Group 4 tests (preserving `_spy_parse` 10-key mock compatibility and `matrix=[]`).
- [x] **Step 4.3 (Refactor & Verify)**: Verify zero leaked threads/temp files/warnings; run `make verify` (must exit 0).

### Execution Group 5: CLI Flags, Strict Validation & Matrix Example (TDD)
- [x] **Step 5.1 (Red)**: Add Group 5 failing tests to `tests/test_matrix_hardening.py` covering `swe-ai-bench run` CLI `--repeats`, `--concurrency`, `--pricing` wiring to `BenchmarkOrchestrator`, fail-fast exit-2 validation before mining or output creation (all new matrix schema bounds including `.`/`..` `id`, whitespace `argv[0]`, `command_template`+`argv` conflict, bad `shlex.split`, duplicate `config_id`, `timeout_seconds` bounds/bool, invalid `pricing` bool/NaN/Inf/negatives, invalid `--pricing` file, invalid `--timeout`/`--repeats`/`--concurrency`/`--test-cmd`/`--lint-cmd`), and `examples/matrix.example.json` native `CodexAdapter` resolution. Run `make test` to verify expected failures.
- [x] **Step 5.2 (Green)**: Implement `src/swe_ai_bench/cli.py` and update `examples/matrix.example.json` to satisfy all Group 5 tests.
- [x] **Step 5.3 (Refactor & Verify)**: Verify zero lint/mypy warnings; run `make verify` (must exit 0).

### Execution Group 6: Documentation, Feature Map & Full Verification
- [x] **Step 6.1**: Update `README.md` to document isolated `base_commit` sandboxes, expanded `matrix.json` fields, native `codex` adapter, `--repeats`, `--concurrency`, `--pricing`, prompt-cache telemetry, polyglot parsing, fair scoring, and stratified/Pareto reporting.
- [x] **Step 6.2**: Update `docs/FEATURE-MAP.md` Section 3 CLI inventory for hardened `run` and `report`.
- [x] **Step 6.3**: Regenerate `docs/INDEX.md` with `python3 .sdlc/scripts/generate_docs_index.py` and run full static/unit verification (`make verify`, `make eval`, `python3 .sdlc/scripts/check_docs_chain.py --require-plan-for-code --base main`, `python3 .sdlc/scripts/check_agents_md.py`, `python3 .sdlc/scripts/agent_surfaces.py check`).
- [x] **Step 6.4 (Live E2E Benchmark Verification before Stage 5 `pr-review`)**: Run an end-to-end live benchmark via `swe-ai-bench run --repo "$BENCH_TARGET_REPO"` (operator-supplied local target repository; never hardcoded in tracked files) with `--matrix examples/matrix.antigravity.example.json --concurrency 2 --timeout 600` into gitignored `bench-results/live-verify/` (using a 1–2 task gitignored subset). Verify: (a) target repo `git status` is untouched, (b) `results.jsonl`, `report.md`, `report.html`, `LIVE_STATUS.md`, and `runs/<safe_run_id>/{agent.patch,verify.log,stdout.log,stderr.log}` are emitted cleanly, (c) prompt-cache telemetry (`cache_read_tokens`, `cache_hit_rate`, `telemetry_source`), exact baseline F2P/P2P fields, `failure_reason`, stratified tables, and SVG Pareto chart populate as specified, and (d) zero private artifacts appear in `git status`.

### Execution Group 8: Amendment A1 Live-Verify Validity Fixes (TDD, before Ship)
- [x] **Step 8.1 (Red)**: Add `TestAmendmentA1ValidityFixes` to `tests/test_matrix_hardening.py` and miner cases to `tests/test_miner_representative.py` covering spec §8.2 Scenarios A1.1–A1.6: unique `swebench_<hex>` sandbox roots; detached in-sandbox process reaped after `evaluate_single_run()` while an unrelated process survives; editable `.pth` remapping so sandbox imports resolve inside the worktree (verification command and agent env); `detect_verification_env_error()` reasons; baseline env error not cached and run classified `verification_error` (precedence after `timeout`), never a cache hit, excluded from report scoring with the exclusion note; source-only churn with `lines_added` counting all files; agent prompt ends with the constraints block naming the effective timeout; `HARNESS_SCHEMA_VERSION` changes `content_hash`; Per-Task `timeout (tests pass)` label and `F2P` column; Python interface hint kept when parameters are unmentioned; verification-stat lines stripped. Run the new tests to confirm expected failures.
- [x] **Step 8.2 (Green)**: Implement A1-1..A1-10 in `src/swe_ai_bench/{sandbox,runner,telemetry,report,miner}.py` to satisfy all Group 8 tests.
- [x] **Step 8.3 (Refactor & Verify)**: Update `README.md` (sandbox naming side effect, reaping, `verification_error`, source-only churn, prompt constraints) and `docs/FEATURE-MAP.md`; regenerate `docs/INDEX.md`; run `make verify`, `make eval`, `check_docs_chain.py --require-plan-for-code --base main`, `check_agents_md.py`, `agent_surfaces.py check` (all exit 0).
- [x] **Step 8.4 (Live E2E Re-run)**: Re-mine the 2 live-smoke tasks by exact commit (`mine-tasks --rev-range <sha>^..<sha>`), re-run Step 6.4 into a fresh gitignored `bench-results/live-verify/`, and confirm: valid TASK-004 baseline (P2P 3, F2P 2), zero `Another test suite is already running` aborts, zero surviving agent processes after each run, unchanged target-repo `git status`, and clean `git status` here. Then tick Step 6.4.

### Execution Group 9: Amendment A2 Sandbox Isolation, Hook-Denial Telemetry & Go/Merge Miner Hardening (TDD, before Ship)
- [x] **Step 9.1 (Red)**: Add `TestAmendmentA2SandboxIsolationAndDiagnostics` to `tests/test_matrix_hardening.py` and A2 miner tests (plus updated Go `-v` assertion) to `tests/test_miner_representative.py` covering Spec §9.2 Scenarios A2.1–A2.5: `WorktreeSandbox` `hooks`/`full`/`none` isolation, `.claude/settings.json` `"hooks"` stripping, symlink stash/restore, `exempt_paths`, clean `git status` during agent run and exact pre-verify restore, `detect_active_user_hooks()`, `HARNESS_SCHEMA_VERSION == "2026-12-11.a2"`, autonomous prompt override bullet, `sandbox_isolation` in `content_hash`, CLI `--sandbox-isolation`, `EfficiencyMetrics.hook_denials`, `parse_agent_telemetry()` hook-denial counting, `hook_blocked` classification when zero production source code was edited, report labels `hook_blocked (N denials)` and `timeout (N hook denials)`, Go `go test -v`, `--history-mode auto` merge deduplication, and zero-body `sparse_commit_message`. Run tests to verify expected failures.
- [x] **Step 9.2 (Green)**: Implement A2-1..A2-5 in `src/swe_ai_bench/{models,sandbox,telemetry,runner,report,cli,miner}.py` to satisfy all Group 9 tests.
- [x] **Step 9.3 (Refactor & Verify)**: Update `README.md`, `docs/FEATURE-MAP.md`, and regenerate `docs/INDEX.md`; run `make verify`, `make eval`, `check_docs_chain.py --require-plan-for-code --base main`, `check_agents_md.py`, and `agent_surfaces.py check` (all exit 0).
- [x] **Step 9.4 (Live E2E Smoke & Fresh-Context Audit)**: Re-mine target Go repo into gitignored `bench-tasks/` with `--history-mode auto --auto-test-cmd --verify` (verifying merge deduplication and `go test -v`), run a live smoke benchmark on a hooked task into gitignored `bench-results/` confirming zero `hook_denials`, real source edits, granular `go_test` counts, and clean repo hygiene, and complete independent read-only Stage 4 verification of the Amendment A2 diff.

### Execution Group 7: Ship (Stage 5, `pr-review` only)
- [x] **Ship**: `pr-review` ticks this box and, in the same edit, sets `status: shipped` and `shipped: <sha>` (the implementation commit) on the feature branch before the merge. The engineer never ticks it.

---

## 4. Risk Matrix & Mitigations

| Risk | Severity | Mitigation Strategy |
| :--- | :--- | :--- |
| Concurrent `agy` timeouts misattributing sibling transcripts or self-excluding on post-exit scan | High | Track per-invocation `owned_conv_key` alongside `_CLAIMED_TRANSCRIPTS_LOCK` and unique `worktree_path` matching; unit-test concurrent live poll + timeout post-exit attribution explicitly in Group 2/4. |
| `git read-tree`/`checkout-index` edge cases on bare repos, CRLF repos, `.gitattributes` `export-ignore`, or agent `git commit` | High | Pass `GIT_DIR`, `GIT_WORK_TREE`, private `GIT_INDEX_FILE`, `cwd=worktree_path`, and `-c core.autocrlf=false`; diff and reset (`uv.lock`, patch targets) against `_snapshot_head_sha`; test bare repo + `export-ignore` + agent commit in Group 1. |
| Non-verbose test runners (`pytest -q`) emptying `passed_tests` and under-reporting regressions | High | Gate node-ID set-diff strictly on `len(passed_tests) == tests_passed` for both baseline and run; fall back cleanly to aggregate count diff and test `pytest -q` explicitly in Group 4. |
| Parallel workers racing on `results.jsonl`, `LIVE_STATUS.md`, `report.*`, or `.venv` `.pth` files | High | Implement atomic sibling-temp + `os.replace()` report writes in Group 3 before concurrent `runner.py` in Group 4; serialize all output mutations under `_io_lock` and `.venv` `.pth` restoration under `_VENV_PTH_LOCK`; stress-test `--concurrency 4 --repeats 2` in Group 4. |
| Post-reap `os.killpg` signaling a recycled PGID on timeout | Medium | Capture `pgid` before signaling, check `proc.poll() is not None`, and send `SIGKILL` strictly inside `except subprocess.TimeoutExpired:` before reaping; test grandchild process cleanup in Groups 1–2. |
| Legacy `results.jsonl` records or existing tests breaking on new dataclass fields, 2-tuple `_run_command_in_worktree()`, or winner gating | Medium | Default all new fields, backfill `RunMeta` in `__post_init__`, filter unknown keys in `from_dict()`, keep `_run_command_in_worktree()` returning 2-tuple, read new telemetry keys with `.get()` in `runner.py`, and decouple zero-resolved scorecard rendering from `winner_a1`/`winner_a2`. |

---

## 5. Proof of Correctness & Harness

- [x] **Command**: `make verify` exits code 0 (zero test failures, zero Ruff/mypy warnings, zero TODO stubs, docs-chain and feature-map green).
- [x] **Command**: `make eval` exits code 0.
- [x] **Command**: `python3 .sdlc/scripts/check_docs_chain.py --require-plan-for-code --base main` exits code 0.
- [x] **Command**: `python3 .sdlc/scripts/check_agents_md.py && python3 .sdlc/scripts/agent_surfaces.py check` exits code 0.
- [x] **Test Suite**: All existing unit/integration tests plus new `tests/test_matrix_hardening.py` suite pass with zero skipped or weakened assertions.
- [x] **Live E2E Benchmark**: `swe-ai-bench run` against operator-supplied local `$BENCH_TARGET_REPO` into gitignored `bench-results/live-verify/` completes cleanly with prompt-cache telemetry, forensic artifacts, untouched target repo, and clean `git status`.
- [x] **Zero Anti-Shortcuts**: Zero `TODO`, `FIXME`, placeholder stubs, or `shell=True` calls in production code.
