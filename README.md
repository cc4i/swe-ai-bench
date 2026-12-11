# `swe-ai-bench`

[![SDLC: AI-Native](https://img.shields.io/badge/SDLC-AI--Native-brightgreen.svg)](docs/plans/README.md)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.14+](https://img.shields.io/badge/Python-3.14%2B-3776ab.svg)](pyproject.toml)

An automated, zero-dependency software engineering AI benchmark harness that evaluates coding agents on **any Git repository** using contamination-free `base_commit` sandboxes and the **Snapshot-Patch-Verify** workflow across two axes:

1. **Model-vs-Model (Same Tool)**: Compare frontier models or A/B prompt/env variants inside the same harness (e.g. `opus-5.5-high` vs. `gemini-4-neon-high` in `antigravity`).
2. **Cross-Tool (Cross Harness)**: Compare native `antigravity` (`agy`), `claude-code` (`claude`), and `codex` (`codex` / `codex-cli`) adapters, or any custom CLI via safe `argv` / `command_template`.

---

## Snapshot-Patch-Verify Workflow

```mermaid
flowchart LR
    Repo["Target Git Repo<br/>(Read-Only)"] -->|"git read-tree + checkout-index<br/>(base_commit -> 1-commit git init)"| WT["Contamination-Free Sandbox<br/>(Zero Future History/Refs)"]
    Task["TaskSpec<br/>(prompt.md + optional test_cmd.txt)"] --> Agent["Tool Adapter (PGID-Guarded)<br/>(antigravity / claude-code / codex / argv)"]
    WT --> Agent
    Agent -->|"1. Agent edits code"| Diff["Pre-Test Diff Capture<br/>(vs. base snapshot SHA)"]
    Diff -->|"2. Optional --lint-cmd"| Patch["Apply Hidden test_patch.diff"]
    Patch -->|"3. Cached Baseline + test_cmd"| Verify["Polyglot F2P/P2P + Cache Telemetry"]
    Verify -->|"4. Atomic Writes + Cleanup"| Out["results.jsonl + runs/ + report.md + report.html"]
```

---

## Requirements, Installation & Quickstart

### Requirements

- **Python 3.14+** (pure standard library; `dependencies = []` in `pyproject.toml`)
- **git** (read-only `git read-tree` / `checkout-index` isolation; never mutates the target repo or creates attached worktrees)

### Installation

```bash
# Editable install via pip (or inside an active virtualenv)
pip install -e .

# Or install into a local virtualenv with uv (recommended on macOS / PEP 668 systems)
uv pip install -e .

# Or run directly from the repository root without installing
PYTHONPATH=src python3 -m swe_ai_bench --help
```

### Quickstart

```bash
# 1. Verify harness integrity and unit/integration tests
make verify

# 2. Mine reproducible tasks (including meta.json) from an existing Git repo with commit history
swe-ai-bench mine-tasks \
  --repo /path/to/existing-repo \
  --output bench-tasks \
  --max-tasks 10

# 3. Run the benchmark matrix (parallel execution, multi-trial repeats, custom pricing optional)
swe-ai-bench run \
  --repo /path/to/existing-repo \
  --tasks-dir bench-tasks \
  --matrix examples/matrix.antigravity.example.json \
  --output-dir bench-results \
  --concurrency 2 \
  --repeats 1 \
  --timeout 600 \
  --test-cmd "pytest -q"

# 4. Regenerate Markdown and interactive HTML reports with task metadata
swe-ai-bench report \
  --input bench-results/results.jsonl \
  --output-dir bench-results \
  --tasks-dir bench-tasks
```

> **Quickstart tips**:
> - **Check installed CLI harnesses**: Every tool in `--matrix` must be installed and authenticated on `PATH` (verify with `which agy claude codex`); missing binaries exit with code `127`. Start with `examples/matrix.antigravity.example.json` (`agy` only: `opus-5.5-high` vs. `gemini-4-neon-high`) if `claude` or `codex` is not installed on your machine, and switch to `examples/matrix.example.json` once all three CLIs are available.
> - **Target an existing repo with commit history**: `mine-tasks` scans up to 500 commits (`--max-commits`) with balanced stratified diversity (`--strategy balanced`), automatic PR merge fallback (`--history-mode auto`), 3-way code/test/noise separation, subsystem-level prompt hints (`--prompt-hints dir`), and optional worktree oracle validation (`--verify` / `--verify-cmd`). Point `--repo` at an existing active repository (rather than a fresh 1–2 commit starter repo) and use `--dry-run` to preview candidates before writing task folders.
> - **CLI invocation & monorepo scoping**: If `swe-ai-bench` is not on your `PATH`, substitute `PYTHONPATH=src python3 -m swe_ai_bench`. Run `agy models` to inspect valid `antigravity` (`agy`) slugs and effort tiers. On polyglot monorepos, pass `--include-path <PREFIX/**>`, `--lang <LANG>`, and `--auto-test-cmd` (or `--verify-cmd`) to generate scoped `test_cmd.txt` overrides automatically.

---

## 4-Layer Telemetry Metrics

Every benchmark run writes a structured JSONL record (`results.jsonl`), persists per-run forensic artifacts (`agent.patch`, `verify.log`, `stdout.log`, `stderr.log` under the run's `artifact_dir`), and atomically generates `report.md`, `report.html`, and `LIVE_STATUS.md`.

### Layer 1: Functional Correctness

| Metric | How Measured | Goal | Weight (`A1 / A2`) |
| :--- | :--- | :---: | :---: |
| `pass_at_1` | Strict: `patch_ok`, not timed out (agent or verify), exit `0`, and `regression_delta == 0`. Timed-out runs always fail (`failure_reason = "timeout"`) while still running post-kill diagnostics (`agent.patch`, `verify.log`). | `↑ 100%` | **45% / 65%** |
| `failure_reason` | 9-state classifier (precedence order): `cli_missing`, `patch_apply_failed`, `timeout`, `verification_error`, `passed`, `hook_blocked`, `tool_error`, `no_edits`, `test_failed`. `verification_error` marks environment failures (`pytest.exit` session aborts, `INTERNALERROR>`, test command exit `126`/`127`) in the baseline or the run (excluded from scoring and re-executed on the next run); `hook_blocked` marks runs where pre-tool hooks denied edits and zero production source lines were modified | `passed` | Diagnostics & cache |
| `fail_to_pass_*` / `pass_to_pass_*` / `regression_delta` | Diffed against a lazy once-per-task `base_commit` + `test_patch.diff` baseline (exact node-ID comparison when complete; aggregate fallback for quiet runners) | `↑ F2P / ↓ 0 reg` | `—` / **10%** (`-15`/reg/repeat) |
| `tests_passed` / `tests_failed` / `test_framework` | Polyglot parser: JUnit XML, `go test -json`/`-v`, `cargo test`, `vitest`/`jest`, `pytest` (`failed + error`), `unittest -v`, or generic exit-code fallback | `↑ / 0` | Feeds `pass_at_1` |
| `verification_exit_code` | Return code of `test_cmd` (`127` short-circuit on `cli_missing`; `124` on verify timeout) | `0` | Gates `pass_at_1` |

### Layer 2: Trajectory & Navigation Efficiency

| Metric | How Measured | Goal | Weight (`A1 / A2`) |
| :--- | :--- | :---: | :---: |
| `file_relevance_precision` | `min(1.0, relevant_inspected / files_inspected)` (`1.0` if `0` opened) | `↑ 1.00` | **15% / —** |
| `total_turns` | Agent step count from JSON/transcript (fallback: `max(1, files_edited)`) | `↓` | Info |
| `files_inspected` / `files_edited` | Unique paths in logs/transcript vs. `git diff --name-only <snapshot_base>` | Targeted | Feeds precision |
| `patch_application_failures` | Failed `replace`/`patch`/`edit`/`diff` calls in agent logs | `↓ 0` | Info |
| `error_self_correction_ratio` | `min(1.0, errors_resolved / errors_triggered)` (`1.0` if `0` errors) | `↑ 1.00` | Info |

### Layer 3: Context Dynamics & Economics

| Metric | How Measured | Goal | Weight (`A1 / A2`) |
| :--- | :--- | :---: | :---: |
| `wall_clock_seconds` / `timed_out` | Wall-clock subprocess duration and `--timeout` flag (default `600s`; POSIX process-group `SIGTERM -> SIGKILL` cleanup; visible `TIMEOUT` badges in reports) | `↓ / false` | **20% / —** |
| `prompt_tokens` / `uncached_input_tokens` / `cache_read_tokens` / `cache_creation_tokens` / `cache_hit_rate` | Disjoint vs. subset prompt-cache normalization across JSON stdout and transcripts (`prompt_tokens = uncached + cache_read + cache_creation`, `cache_hit_rate = cache_read / prompt_tokens`), exclusive stdout/transcript merge (zero double-counting) | `↓ / ↑ cache%` | **10% / —** (measured only) |
| `telemetry_source` / `cost_source` | Provenance labels (`native`, `transcript`, `regex`, `estimated`, `missing`, `unknown`; `provider`, `custom_pricing`, `pricing_table`, `estimated`, `missing`) | `native` | Eligibility gating |
| `estimated_cost_usd` & **CPRT** | Cache-aware `resolve_model_pricing()` (`--pricing`, per-entry `pricing`, provider cost, or `MODEL_PRICING_PER_1M`); `CPRT = total_cost / resolved` | `↓ $` | Lowest-CPRT & Pareto |
| `token_in_out_ratio` | `prompt_tokens / completion_tokens` | Balanced | Info |

### Layer 4: Code Quality & Surgical Hygiene

| Metric | How Measured | Goal | Weight (`A1 / A2`) |
| :--- | :--- | :---: | :---: |
| `diff_churn_score` | Source-only `(src_lines_added + src_lines_deleted) / ground_truth_lines_changed`: files classified as tests (the same classifier that builds `ground_truth.diff`) are excluded so agent-written tests never inflate churn; anchored to the base snapshot SHA so agent commits still count | `~1.0x` | **10% / 25%** |
| `new_linter_warnings` | Non-empty lines when optional `--lint-cmd` exits non-zero | `↓ 0` | `—` / **10%** (`-10`/warn/repeat) |
| `lines_added` / `lines_deleted` | `git diff --numstat <snapshot_base>` captured **before** applying `test_patch.diff` (excluding `uv.lock`) | Minimal | Feeds churn |
| `dependency_hallucination_count` | Edits to manifest files (`pyproject.toml`, `package.json`, etc.) + installs | `0` | Info |

---

## Dual-Angle Scoring, Multi-Trial Statistics & Pareto Reporting

`swe-ai-bench` evaluates configurations (keyed by `config_id`; paired across tools in Axis 2 via `canonical_model`) on a `0–100` scale across two independent engineering lenses:

| Dimension | Angle 1: Speed & Engineering (`composite_score`) | Angle 2: Pure Accuracy & Quality (`quality_score`) | Resolved-Only Cohort Normalization Formula |
| :--- | :---: | :---: | :--- |
| **Target Use Case** | Interactive pair-programming | Autonomous / background PRs | — |
| **Pass@1 Rate** | `45%` | `65%` | `pass_rate_pct` (`0–100`) with 95% Wilson CI, plus `pass@k` & `pass^k` for multi-trial runs |
| **Wall-Clock Speed** | `20%` | `0%` | `min(100, (min_resolved_latency / resolved_avg_latency_sec) * 100)` |
| **File Precision** | `15%` | `0%` | `min(100, (resolved_avg_precision / max_resolved_precision) * 100)` |
| **Token Efficiency** | `10%` | `0%` | `min(100, (min_measured_tokens / resolved_avg_total_tokens) * 100)` (`N/A (est.)` if unmeasured) |
| **Diff Surgicality (Churn)** | `10%` | `25%` | Symmetric `1.0x` optimum: `100 / (1 + |ln(resolved_avg_churn)|)` |
| **Zero-Regression & Lint Hygiene** | `0%` | `10%` | `max(0, 100 - 15 * (regressions / repeats) - 10 * (lint_warnings / repeats))` |

- **Resolved-Only Fair Cohort Bounds**: Configurations with `0` resolved tasks receive `0.0` scores (`N/A` sub-scores, `Contender` badge) and never distort cohort minimums for passing configurations. Speed, Precision, Token Efficiency, and Churn are averaged strictly over resolved runs.
- **Measured-Telemetry Eligibility Split**: Configurations with `"estimated"` or `"missing"` telemetry on resolved runs render `N/A (est.)` for Token Efficiency and cannot anchor `min_tok`; configurations with any estimated/missing run cannot win `Lowest CPRT` or enter the Accuracy-vs-CPRT Pareto frontier.
- **Stratified & Pareto Reports**: `report.md` and `report.html` include per-Category, per-Difficulty, and per-Language pass-rate tables (inferring language from `meta.json` `files` when omitted), `Cache Hit %`, `Failure Reason`, multi-trial Per-Task summaries, and an offline inline SVG Accuracy-vs-CPRT Pareto chart (`compute_pareto_frontier()`).
- **Content-Hashed Resume Cache**: Re-running `swe-ai-bench run` against an existing `--output-dir` skips completed `(task_id, config_id, trial_index)` slots whose 16-char `content_hash` (covering the harness schema version, `sandbox_isolation`, the effective agent prompt, `test_patch.diff`, `test_cmd`, `lint_cmd`, `effective_timeout`, pricing rates, and hashed `env`) still matches, while automatically retrying `cli_missing` and `verification_error` entries and superseding invalidated slots without duplicates.
- **Environment-Failure Exclusion**: Runs classified `verification_error` stay in the Per-Task matrix but are excluded from scorecards, leaderboards, stratified tables, and the Pareto chart; both reports print `Excluded from scoring: N run(s) with verification_error`.
- **Diagnostic Visibility**: The Per-Task matrix shows `timeout (tests pass)` when a timed-out run's post-kill verification passes, `timeout (N hook denials)` / `hook_blocked (N denials)` when pre-tool hooks denied edits, plus an `F2P` column (`fail_to_pass_passed/fail_to_pass_total`), so strict timeout failures or hook denials are immediately visible alongside `EfficiencyMetrics.hook_denials`.

---

## Agent Execution Constraints & Sandbox Hygiene

- **Prompt constraints**: Every agent prompt ends with a `## Benchmark Execution Constraints` block stating the hard wall-clock limit (`--timeout`, default `600` s, strict timeout-as-fail), autonomous benchmark mode (implement changes directly without waiting for human approval or creating/updating workflow docs, branches, commits, or PRs, while still following repository code-architecture and safety rules), targeted tests only (no full suite, repository-wide type checks, or repository-wide linters), foreground commands only, and stopping once targeted tests pass.
- **Sandbox control isolation (`--sandbox-isolation hooks|full|none`, default `hooks`)**: Target repositories often ship interactive SDLC hooks (`.agents/hooks.json`, `_agents/hooks.json`, `.claude/settings.json` `"hooks"`, `.githooks/`) that block edits without human-approved plans. In default `hooks` mode, `WorktreeSandbox` stashes and neutralizes repo hook configs (and sets `core.hooksPath /dev/null`) before the initial `Base snapshot` commit so `git status` stays clean and `diff_churn_score` has zero noise, while preserving `AGENTS.md` architectural rules. In `full` mode, repo instruction/rule surfaces (`AGENTS.md`, `CLAUDE.md`, `.agents/`, `.claude/`, editor rules) are also stashed during agent execution. In both modes, any path touched by `test_patch.diff`/`ground_truth.diff` is auto-exempt, and all stashed controls (including symlinks) are restored byte-for-byte after diff capture and before verification so repo self-tests see the authentic `base_commit` tree. Startup also emits a read-only warning if active user-global hooks exist outside the repository.
- **Process reaping**: Each sandbox carries a random run token in the agent environment. After the agent exits or times out, and again before the sandbox is deleted, the harness kills every process whose working directory is inside the sandbox or whose environment carries the token (a whole process group is signalled only when its leader also matches), so background test runs started by agents cannot outlive the run or interfere with the baseline and verification.
- **Unique sandbox roots**: Sandboxes are created as `<tmp>/swe_ai_bench_wt_*/swebench_<8 hex>`. Target repositories that derive per-checkout resources from the checkout directory name (for example a per-worktree test database or lock file) therefore get an isolated resource per sandbox. Such repositories may accumulate one test database per sandbox; drop them periodically.
- **Sandbox-local workspace packages**: Editable installs in the shared `.venv` whose `.pth` paths point inside the target repository are remapped to the sandbox copy (prepended to `PYTHONPATH` for the agent and for baseline/verification), so sandbox code imports workspace packages at `base_commit` instead of the parent checkout's `HEAD`.

---

## Interpreting `diff_churn_score`

`WorktreeSandbox.capture_diff_stats()` measures git diffs against the base snapshot SHA **before** applying `test_patch.diff`.

| `diff_churn_score` | Meaning | Scoring & Practical Notes |
| :---: | :--- | :--- |
| **`0.0x`** | Zero lines added or deleted | Indicates a no-op (`no_edits`) or failed run. Assigned `0.0` churn score (and excluded from resolved cohort bounds when unresolved). |
| **`< 1.0x`** | Fewer lines changed than `ground_truth.diff` | Symmetric log-distance penalizes extreme under-editing (e.g. `0.3x` -> `45.4%`) symmetrically with over-editing (`3.33x` -> `45.4%`). |
| **`1.0x`** | Matches reference patch size | Optimal surgical fix (`100.0%` churn score). |
| **`> 2.0x`** | Over-editing or agent-written tests | Penalized smoothly (`2.0x` -> `59.1%`); often caused by unrelated refactoring or agent-written unit tests left in the sandbox. |

> If a task omits `ground_truth.diff` (`ground_truth_lines_changed == 0`), `diff_churn_score` records the raw count `lines_added + lines_deleted`.

---

## Built-in Model Pricing (`MODEL_PRICING_PER_1M`) & Custom Overrides

`resolve_model_pricing()` resolves `(input, output, cache_read, cache_write)` USD/1M rates in order: per-entry `pricing` override -> `--pricing <JSON>` catalog -> exact `model` / `canonical_model` / longest-prefix match in `MODEL_PRICING_PER_1M` -> `default`. When `cache_read` or `cache_write` is omitted, default multipliers apply (Anthropic `0.10x` read / `1.25x` write; `gpt-4.1*` `0.25x` read / `1.00x` write; Gemini, other `gpt-*`, and fallback `0.10x` read / `1.00x` write).

| Model Key | Input ($ / 1M tokens) | Output ($ / 1M tokens) | Alias / Prefix Notes |
| :--- | :---: | :---: | :--- |
| `claude-opus-5-5` | `$4.00` | `$20.00` | Also matches `claude-opus-5.5`, `claude-opus`, `opus-5-5`, and `opus-5.5` (e.g. `opus-5.5-high`) |
| `claude-sonnet-5-5` | `$2.00` | `$10.00` | Also matches `claude-sonnet-5.5`, `claude-sonnet`, `sonnet-5-5`, and `sonnet-5.5` |
| `claude-haiku-5-5` | `$0.10` | `$0.50` | Also matches `claude-haiku-5.5`, `claude-haiku`, `haiku-5-5`, and `haiku-5.5` |
| `claude-opus-4-6` | `$5.00` | `$25.00` | Exact version key |
| `claude-sonnet-4-6` | `$3.00` | `$15.00` | Exact version key |
| `gemini-4-carbon` | `$4.00` | `$20.00` | Exact version key |
| `gemini-4-neon` | `$3.00` | `$15.00` | Exact version key |
| `gemini-4-hydrogen` | `$1.50` | `$7.50` | Exact version key |
| `gemini-3.8-flash` | `$0.75` | `$3.75` | Family prefix `gemini-flash` also uses `$0.75 / $3.75` |
| `gemini-3.5-flash-lite` | `$0.30` | `$2.50` | Exact version key |
| `gemini-3.1-pro` | `$2.00` | `$12.00` | Family prefix `gemini-pro` also uses `$2.00 / $12.00` |
| `gpt-5.4` | `$2.50` | `$15.00` | Exact version key |
| `gpt-5.2-pro` | `$21.00` | `$168.00` | Matched before `gpt-5.2` |
| `gpt-5.2` | `$1.75` | `$14.00` | Matched before `gpt-5` |
| `gpt-5` | `$1.25` | `$10.00` | Family prefix |
| `gpt-4.1` | `$2.00` | `$8.00` | Exact version key |
| `default` | `$2.50` | `$10.00` | Fallback for any unrecognized model slug |

---

## How to Define Tasks

Each task is a subdirectory under `--tasks-dir` (see the synthetic 6-file example in `examples/tasks/TASK-001-fix-discount-rounding/`).

| File | Required | Example | Purpose |
| :--- | :---: | :--- | :--- |
| `base_commit.txt` (or `base_sha.txt`) | Yes | [base_commit.txt](examples/tasks/TASK-001-fix-discount-rounding/base_commit.txt) | Git commit SHA checked out into the ephemeral worktree |
| `prompt.md` (or `prompt.txt`) | Yes | [prompt.md](examples/tasks/TASK-001-fix-discount-rounding/prompt.md) | Task prompt passed to the coding agent |
| `test_patch.diff` (or `eval_patch.diff`) | Recommended | [test_patch.diff](examples/tasks/TASK-001-fix-discount-rounding/test_patch.diff) | Hidden verification test patch applied **after** agent exit and diff capture |
| `ground_truth.diff` | Optional | [ground_truth.diff](examples/tasks/TASK-001-fix-discount-rounding/ground_truth.diff) | Reference patch used for `ground_truth_lines_changed`, `diff_churn_score`, and `relevant_files` |
| `test_cmd.txt` | Optional | [test_cmd.txt](examples/tasks/TASK-001-fix-discount-rounding/test_cmd.txt) | Per-task verification command overriding `--test-cmd` |
| `meta.json` | Optional | [meta.json](examples/tasks/TASK-001-fix-discount-rounding/meta.json) | Display and provenance metadata (`short_id`, `title`, `difficulty`, `summary`, `criteria`, `files`, plus mined `category`, `commit_sha`, `verified`, `warnings`) |

### Creating Tasks: `mine-tasks` vs. `init-task`

| Method | Best For | What It Creates |
| :--- | :--- | :--- |
| `swe-ai-bench mine-tasks` | Bootstrapping balanced, reproducible tasks from Git history | Scans up to 500 commits (`commits` + PR `merges` fallback), filters non-code noise/size/mixed-stack commits, grades `category` and `Easy`/`Medium`/`Hard` difficulty, extracts anti-leakage prompts + public interface hints, and writes `base_commit.txt`, `prompt.md`, `test_patch.diff`, `ground_truth.diff`, `meta.json`, and optional `test_cmd.txt` (`--auto-test-cmd` / `--verify`) |
| `swe-ai-bench init-task` | Authoring curated or synthetic tasks by hand | Scaffolds `base_commit.txt`, `prompt.md`, empty `test_patch.diff`, and empty `ground_truth.diff` |

---

## How to Test Different Repositories & Language Stacks

Pass a global `--test-cmd` to `swe-ai-bench run` or place a per-task override in `test_cmd.txt`. For Python repositories, `BenchmarkOrchestrator` automatically prepends `<worktree>/src` (if present) and `<worktree>` to `PYTHONPATH`, and when `<target-repo>/.venv` exists, preserves the `<worktree>/.venv` symlink across diff capture while prepending `<worktree>/.venv/bin` to `PATH` and setting `VIRTUAL_ENV` (so `--test-cmd "pytest -q"` and `<worktree>/.venv/bin/pytest` work without hardcoding workstation paths). For polyglot monorepos (e.g., separate `backend/` Python and `frontend/` TypeScript packages), set a per-task `test_cmd.txt` such as `pytest -c backend/pyproject.toml -o pythonpath=backend backend/tests/test_target.py -q`.

| Language / Stack | Example `--test-cmd` / `test_cmd.txt` | How `parse_test_runner_details()` Scores Results |
| :--- | :--- | :--- |
| **Python (`pytest`)** | `pytest -v` (or `pytest -q`) | **Granular counts + node IDs**: extracts `passed`, `failed + error`, and per-test node IDs in `-v` mode (aggregate fallback in `-q`) |
| **Python (`unittest`)** | `python3 -m unittest discover -s tests -v` | **Granular counts + node IDs**: extracts `Ran N tests`, `failures=X`, `errors=Y`, and individual `test_name (module) ... ok/FAIL/ERROR` IDs |
| **Node / TypeScript (`vitest` / `jest`)** | `npx vitest run` / `npx jest` | **Granular counts + node IDs**: parses `Tests: N passed, M failed` summary and `✓`/`×` test lines |
| **Go (`go test`)** | `go test -json ./...` / `go test -v ./...` | **Granular counts + node IDs**: parses NDJSON `pass`/`fail` events or `--- PASS:`/`--- FAIL:` lines |
| **Rust (`cargo test`)** | `cargo test` | **Granular counts + node IDs**: parses `test <name> ... ok/FAILED` lines and `test result:` summary |
| **Any JUnit XML Runner** | Any runner emitting `<testsuite>` / `<testsuites>` | **Strict XML parsing**: extracts `<testcase>` pass/failure/error node IDs cleanly (malformed XML falls back safely) |

> Add `--lint-cmd "<CMD>"` on `swe-ai-bench run` (e.g. `--lint-cmd "ruff check ."`) to populate `new_linter_warnings` for Angle 2 hygiene scoring.

---

## How to Configure Models & Tool Harnesses

Pass `--matrix <path>` to `swe-ai-bench run` using a JSON array of objects (see `examples/matrix.antigravity.example.json` for a fast `agy`-only comparison, or `examples/matrix.example.json` for cross-tool runs when `agy`, `claude`, and `codex` are all installed). Explicit `--matrix`, `--pricing`, `--timeout`, `--repeats`, `--concurrency`, `--test-cmd`, and `--lint-cmd` options are validated fail-fast before task loading, auto-mining, or creating `--output-dir` (invalid arguments exit with code `2`). If `--matrix` is omitted, `DEFAULT_MATRIX` runs `antigravity` (`opus-5.5-high`, `gemini-4-neon-high`) and `claude-code` (`claude-opus-5-5`). Use `agy models` to list available `antigravity` model slugs and effort levels (`-low`, `-medium`, `-high`, `-xhigh`, `-max`).

### `matrix.json` Schema

| Field | Type | Required | Description |
| :--- | :--- | :---: | :--- |
| `tool` | `string` (`1..64`) | Yes | Built-in harness (`antigravity`, `agy`, `claude-code`, `claude`, `codex`, `codex-cli`) or label for custom `argv` / `command_template` |
| `model` | `string` (`1..128`) | Yes | Model identifier passed to the harness and used for pricing lookup |
| `id` | `string \| null` | No | Unique config ID (`^[A-Za-z0-9._:-]{1,128}$`, no `..`) for A/B testing identical `(tool, model)` pairs with distinct `env` or timeouts |
| `label` | `string \| null` | No | Human-readable display label (`1..160` chars) shown in reports |
| `canonical_model` | `string \| null` | No | Cross-tool pairing slug for Axis 2 (defaults to normalized `model`, e.g. `opus-5.5-high` -> `claude-opus-5-5`) |
| `argv` | `string[] \| null` | No | Direct argument array (`shell=False`, mutually exclusive with `command_template`); supports single-pass `{model}` and `{prompt}` substitution per element |
| `command_template` | `string \| null` | No | Custom CLI template (`shell=False`, mutually exclusive with `argv`), tokenized once via `shlex.split` before single-pass `{model}` / `{prompt}` substitution |
| `env` | `object` (`string -> string`) | No | Extra environment variables merged into the agent subprocess environment (hashed in `content_hash`, never logged in plaintext) |
| `timeout_seconds` | `int \| null` | No | Per-entry timeout override (`1..86400`), overriding `--timeout` |
| `pricing` | `object \| null` | No | Per-entry USD/1M token rates: `{"input": float, "output": float, "cache_read"?: float, "cache_write"?: float}` |

### Built-in Adapters & Custom CLIs

| `tool` / Mode | Invoked Command (`shell=False`) | Environment Variables Set |
| :--- | :--- | :--- |
| `antigravity` / `agy` | `agy -p <prompt> --model <model> --output-format json --dangerously-skip-permissions` | Inherits env + `entry.env` (auto-scans Antigravity CLI and IDE brain directories unless `ANTIGRAVITY_BRAIN_DIR` is set; concurrent-safe transcript ownership) |
| `claude-code` / `claude` | `claude -p <prompt> --model <model> --output-format json --dangerously-skip-permissions` | `ANTHROPIC_MODEL=<model>`, `CLAUDE_MODEL=<model>` + `entry.env` |
| `codex` / `codex-cli` | `codex exec --json --model <model> --sandbox workspace-write -- <prompt>` | Inherits env + `entry.env` |
| `argv` / `command_template` | Tokenized template or explicit `argv` with single-pass `{model}` / `{prompt}` substitution | `BENCHMARK_MODEL=<model>`, `BENCHMARK_PROMPT=<prompt>` + `entry.env` |

Example `examples/matrix.example.json`:

```json
[
  { "tool": "antigravity", "model": "opus-5.5-high" },
  { "tool": "antigravity", "model": "gemini-4-neon-high" },
  { "tool": "claude-code", "model": "claude-opus-5-5" },
  { "tool": "codex", "model": "gpt-5.2" }
]
```

---

## CLI Subcommands Reference

| Subcommand | Key Flags & Defaults | Purpose |
| :--- | :--- | :--- |
| `mine-tasks` | `--repo <DIR>` (req), `--output <DIR>`, `--max-tasks <N>` (`10`), `--max-commits <N>` (`500`), `--history-mode auto\|commits\|merges`, `--strategy balanced\|recent`, `--prompt-hints dir\|none\|files`, `--include-path`/`--exclude-path`, `--lang`, `--auto-test-cmd`, `--verify`/`--verify-cmd`, `--dry-run`, `--overwrite` | Mine representative, deduplicated, noise-filtered tasks (`base_commit.txt`, `prompt.md`, diffs, v1.2 `meta.json`, optional `test_cmd.txt` including `go test -v` for Go) with optional `FAIL_TO_PASS` + oracle worktree validation and idempotent re-mining |
| `init-task` | `--tasks-dir <DIR>`, `--id <TASK_ID>` (req), `--base-commit <SHA>` (`HEAD`) | Scaffold an empty 4-file task directory for manual authoring |
| `run` | `--repo <DIR>` (req), `--tasks-dir <DIR>`, `--output-dir <DIR>`, `--matrix <JSON>`, `--pricing <JSON>`, `--test-cmd <CMD>`, `--lint-cmd <CMD>`, `--timeout <SEC>` (`600`), `--repeats <K>` (`1`), `--concurrency <N>` (`1`), `--sandbox-isolation hooks\|full\|none` (`hooks`) | Validate inputs fail-fast, execute `(Tool x Model x Task x Trial)` matrix in contamination-free `base_commit` sandboxes with repo hook isolation (restored before verify), PGID timeout cleanup, cached baselines, forensic artifacts, content-hashed resume, and fair Pareto reports |
| `report` | `--input <RESULTS.jsonl>` (req), `--output-dir <DIR>` (req), `--tasks-dir <DIR>` (opt) | Regenerate `report.md` and `report.html` (Wilson 95% CI, `pass@k`/`pass^k`, `Cache Hit %`, `Failure Reason`, stratified breakdowns, SVG Pareto chart) |
| `monitor` | `--brain-dir <DIR>` (defaults to `$ANTIGRAVITY_BRAIN_DIR`, or auto-scans Antigravity CLI and IDE brain dirs), `--limit <N>` (`5`), `--follow` / `--no-follow`, `--full` | Inspect or live-stream active conversation transcripts (`BENCHMARK_FULL_TRANSCRIPT=1` for full steps) |

---

## Repository Structure

| Path | Contents |
| :--- | :--- |
| `src/swe_ai_bench/` | Core package (`cli.py`, `runner.py`, `sandbox.py`, `adapters.py`, `miner.py`, `telemetry.py`, `report.py`, `models.py`) |
| `tests/` | Unit and isolated-sandbox integration tests |
| `examples/matrix.antigravity.example.json` | Fast 2-entry `antigravity`-only (`agy`) model comparison matrix (`opus-5.5-high` vs. `gemini-4-neon-high`) |
| `examples/matrix.example.json` | Sample 4-entry cross-tool and cross-model benchmark matrix (`agy`, `claude`, `codex`) |
| `examples/tasks/TASK-001-fix-discount-rounding/` | Complete 6-file synthetic benchmark task template |
| `docs/specs/001-initial-mvp.md` | Initial MVP specification ([roadmap](docs/plans/00-ROADMAP.md)) |
| `docs/specs/2026-12-10-public-release-hardening-design.md` | Public release hardening specification |
| `docs/specs/2026-12-10-benchmark-matrix-hardening-design.md` | Benchmark matrix hardening specification |
