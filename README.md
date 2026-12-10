# `swe-ai-bench`

[![SDLC: AI-Native](https://img.shields.io/badge/SDLC-AI--Native-brightgreen.svg)](docs/plans/README.md)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.14+](https://img.shields.io/badge/Python-3.14%2B-3776ab.svg)](pyproject.toml)

An automated, zero-dependency software engineering AI benchmark harness that evaluates coding agents on **any Git repository** using isolated `git worktree` sandboxes and the **Snapshot-Patch-Verify** workflow across two axes:

1. **Model-vs-Model (Same Tool)**: Compare frontier models inside the same harness (e.g. `opus-5.5-high` vs. `gemini-4-neon-high` in `antigravity`).
2. **Cross-Tool (Cross Harness)**: Compare `antigravity` (`agy`), `claude-code` (`claude`), and any custom CLI via `command_template` (e.g. Codex CLI).

---

## Snapshot-Patch-Verify Workflow

```mermaid
flowchart LR
    Repo["Target Git Repo"] -->|"git worktree add --detach<br/>(base_commit)"| WT["Isolated Worktree Sandbox"]
    Task["TaskSpec<br/>(prompt.md + optional test_cmd.txt)"] --> Agent["Tool Adapter<br/>(antigravity / claude-code / command_template)"]
    WT --> Agent
    Agent -->|"1. Agent edits code"| Diff["Pre-Test Diff Capture<br/>(git diff --numstat)"]
    Diff -->|"2. Optional --lint-cmd"| Patch["Apply Hidden test_patch.diff"]
    Patch -->|"3. Run test_cmd"| Verify["Parse Pass/Fail + 4-Layer Telemetry"]
    Verify -->|"4. git worktree remove (finally)"| Out["results.jsonl + report.md + report.html"]
```

---

## Requirements, Installation & Quickstart

### Requirements

- **Python 3.14+** (pure standard library; `dependencies = []` in `pyproject.toml`)
- **git** with `git worktree` support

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

# 3. Run the benchmark matrix (antigravity-only quickstart; use examples/matrix.example.json for cross-tool)
swe-ai-bench run \
  --repo /path/to/existing-repo \
  --tasks-dir bench-tasks \
  --matrix examples/matrix.antigravity.example.json \
  --output-dir bench-results \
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

Every benchmark run writes a structured JSONL record (`results.jsonl`) and generates `report.md`, `report.html`, and `LIVE_STATUS.md`.

### Layer 1: Functional Correctness

| Metric | How Measured | Goal | Weight (`A1 / A2`) |
| :--- | :--- | :---: | :---: |
| `pass_at_1` | Exit `0` after `test_patch.diff` (on timeout: non-empty diff, `>0` pass, `0` fail) | `↑ 100%` | **45% / 65%** |
| `regression_delta` | `max(0, tests_failed - (0 if pass_at_1 else 1))` | `↓ 0` | `—` / **10%** (`-15`/reg) |
| `tests_passed` / `tests_failed` | Parsed from `pytest`/`unittest`, or `(1, 0)`/`(0, 1)` exit-code fallback | `↑ / 0` | Feeds `pass_at_1` |
| `verification_exit_code` | Return code of `test_cmd` | `0` | Gates `pass_at_1` |

### Layer 2: Trajectory & Navigation Efficiency

| Metric | How Measured | Goal | Weight (`A1 / A2`) |
| :--- | :--- | :---: | :---: |
| `file_relevance_precision` | `min(1.0, relevant_inspected / files_inspected)` (`1.0` if `0` opened) | `↑ 1.00` | **15% / —** |
| `total_turns` | Agent step count from JSON/transcript (fallback: `max(1, files_edited)`) | `↓` | Info |
| `files_inspected` / `files_edited` | Unique paths in logs/transcript vs. `git diff --name-only` | Targeted | Feeds precision |
| `patch_application_failures` | Failed `replace`/`patch`/`edit`/`diff` calls in agent logs | `↓ 0` | Info |
| `error_self_correction_ratio` | `min(1.0, errors_resolved / errors_triggered)` (`1.0` if `0` errors) | `↑ 1.00` | Info |

### Layer 3: Context Dynamics & Economics

| Metric | How Measured | Goal | Weight (`A1 / A2`) |
| :--- | :--- | :---: | :---: |
| `wall_clock_seconds` / `timed_out` | Wall-clock subprocess duration and `--timeout` flag (timed-out runs display visible `TIMEOUT` badges in `report.md` and `report.html`) | `↓ / false` | **20% / —** |
| `prompt_tokens` / `completion_tokens` | JSON `usage` (`output` + `thinking_tokens`), transcript fallback on timeout, regex, or `len // 4` fallback | `↓` | **10% / —** (total) |
| `estimated_cost_usd` & **CPRT** | `MODEL_PRICING_PER_1M` spend; `CPRT = total_cost / resolved` | `↓ $` | Lowest-CPRT badge |
| `token_in_out_ratio` | `prompt_tokens / completion_tokens` | Balanced | Info |

### Layer 4: Code Quality & Surgical Hygiene

| Metric | How Measured | Goal | Weight (`A1 / A2`) |
| :--- | :--- | :---: | :---: |
| `diff_churn_score` | `(lines_added + lines_deleted) / ground_truth_lines_changed` | `~1.0x` | **10% / 25%** |
| `new_linter_warnings` | Non-empty lines when optional `--lint-cmd` exits non-zero | `↓ 0` | `—` / **10%** (`-10`/warn) |
| `lines_added` / `lines_deleted` | `git diff --numstat` captured **before** applying `test_patch.diff` | Minimal | Feeds churn |
| `dependency_hallucination_count` | Edits to manifest files (`pyproject.toml`, `package.json`, etc.) + installs | `0` | Info |

---

## Dual-Angle Scoring & Normalization

`swe-ai-bench` evaluates `(tool, model)` configurations on a `0–100` scale across two independent engineering lenses:

| Dimension | Angle 1: Speed & Engineering (`composite_score`) | Angle 2: Pure Accuracy & Quality (`quality_score`) | Cohort Normalization Formula |
| :--- | :---: | :---: | :--- |
| **Target Use Case** | Interactive pair-programming | Autonomous / background PRs | — |
| **Pass@1 Rate** | `45%` | `65%` | `pass_rate_pct` (`0–100`) |
| **Wall-Clock Speed** | `20%` | `0%` | `min(100, (min_cohort_latency / avg_latency_sec) * 100)` |
| **File Precision** | `15%` | `0%` | `min(100, (avg_precision / max_cohort_precision) * 100)` |
| **Token Efficiency** | `10%` | `0%` | `min(100, (min_cohort_total_tokens / avg_total_tokens) * 100)` |
| **Diff Surgicality (Churn)** | `10%` | `25%` | `min(100, (min_cohort_churn / avg_churn) * 100)` if `avg_churn > 0` else `50.0` |
| **Zero-Regression & Lint Hygiene** | `0%` | `10%` | `max(0, 100 - 15 * total_regressions - 10 * total_lint_warnings)` |

- **Cohort-Relative Normalization**: Speed, File Precision, Token Efficiency, and Diff Surgicality are normalized against the best-performing configuration in the same report cohort (capped at `100.0`). Adding or removing configurations changes relative sub-scores for that cohort.
- **Why CPRT Is Excluded from Composite Scores**: Cost-Per-Resolved-Task (`CPRT`) is intentionally excluded from both Angle 1 and Angle 2 formulas so API pricing tiers never mask architectural speed or code quality. Instead, configurations matching the minimum non-null `cprt_usd` earn the **`Lowest CPRT ($X.XXXX/Pass)`** scorecard badge (omitted when 0 tasks resolve).

---

## Interpreting `diff_churn_score`

`WorktreeSandbox.capture_diff_stats()` measures git diffs **before** applying `test_patch.diff`.

| `diff_churn_score` | Meaning | Scoring & Practical Notes |
| :---: | :--- | :--- |
| **`0.0x`** | Zero lines added or deleted | Indicates a no-op or failed run. Cohort scoring assigns `50.0` (not `100.0`) so zero-edit failures never beat surgical patches. |
| **`< 1.0x`** | Fewer lines changed than `ground_truth.diff` | Either a more concise fix than the reference patch or an incomplete implementation — check `pass_at_1`. |
| **`~1.0x`** | Matches reference patch size | Optimal surgical fix aligned with `ground_truth.diff`. |
| **`> 2.0x`** | Over-editing or agent-written tests | Often caused by unrelated refactoring or **agent-written unit tests** left in the worktree (counted because churn is measured before `test_patch.diff`). |

> If a task omits `ground_truth.diff` (`ground_truth_lines_changed == 0`), `diff_churn_score` records the raw count `lines_added + lines_deleted`.

---

## Built-in Model Pricing (`MODEL_PRICING_PER_1M`)

`estimate_cost_usd()` matches the lowercase model string against `MODEL_PRICING_PER_1M` in order (most-specific keys before family prefixes) and falls back to `default`.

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

| Language / Stack | Example `--test-cmd` / `test_cmd.txt` | How `parse_test_runner_output()` Scores Results |
| :--- | :--- | :--- |
| **Python (`pytest`)** | `pytest -q` | **Granular count parsing**: extracts `N passed` and `M failed`/`error`/`errors` |
| **Python (`unittest`)** | `python3 -m unittest discover -s tests -v` | **Granular count parsing**: extracts `Ran N tests` and `failures=X`, `errors=Y` |
| **Node / TypeScript** | `npm test -- --run` | **Exit-code fallback**: exit `0` -> `(1 passed, 0 failed)`; non-zero -> `(0 passed, 1 failed)` |
| **Go** | `go test ./...` | **Exit-code fallback**: exit `0` -> `(1 passed, 0 failed)`; non-zero -> `(0 passed, 1 failed)` |
| **Rust** | `cargo test` | **Exit-code fallback**: exit `0` -> `(1 passed, 0 failed)`; non-zero -> `(0 passed, 1 failed)` |

> Add `--lint-cmd "<CMD>"` on `swe-ai-bench run` (e.g. `--lint-cmd "ruff check ."`) to populate `new_linter_warnings` for Angle 2 hygiene scoring.

---

## How to Configure Models & Tool Harnesses

Pass `--matrix <path>` to `swe-ai-bench run` using a JSON array of objects (see `examples/matrix.antigravity.example.json` for a fast `agy`-only comparison, or `examples/matrix.example.json` for cross-tool runs when `agy`, `claude`, and `codex` are all installed). Explicit `--matrix` paths are validated fail-fast before task loading or auto-mining (missing or schema-invalid files exit with code `2`). If `--matrix` is omitted, `DEFAULT_MATRIX` runs `antigravity` (`opus-5.5-high`, `gemini-4-neon-high`) and `claude-code` (`claude-opus-5-5`). Use `agy models` to list available `antigravity` model slugs and effort levels (`-low`, `-medium`, `-high`, `-xhigh`, `-max`).

### `matrix.json` Schema

| Field | Type | Required | Description |
| :--- | :--- | :---: | :--- |
| `tool` | `string` | Yes | Built-in harness name (`antigravity`, `agy`, `claude-code`, `claude`) or label for a custom `command_template` |
| `model` | `string` | Yes | Model identifier passed to the harness and used for `MODEL_PRICING_PER_1M` cost lookup |
| `command_template` | `string \| null` | No | Custom CLI template supporting `{model}` and `{prompt}` placeholders (`shell=False` via `shlex.split`) |
| `env` | `object` (`string -> string`) | No | Extra environment variables merged into the agent subprocess environment |

### Built-in Adapters & Custom CLIs

| `tool` / Mode | Invoked Command (`shell=False`) | Environment Variables Set |
| :--- | :--- | :--- |
| `antigravity` / `agy` | `agy -p <prompt> --model <model> --output-format json --dangerously-skip-permissions` | Inherits env + `entry.env` (auto-scans Antigravity CLI and IDE brain directories unless `ANTIGRAVITY_BRAIN_DIR` is set) |
| `claude-code` / `claude` | `claude -p <prompt> --dangerously-skip-permissions` | `ANTHROPIC_MODEL=<model>`, `CLAUDE_MODEL=<model>` + `entry.env` |
| `command_template` | `shlex.split(template.replace("{model}", model).replace("{prompt}", prompt))` | `BENCHMARK_MODEL=<model>`, `BENCHMARK_PROMPT=<prompt>` + `entry.env` |

Example `examples/matrix.example.json`:

```json
[
  { "tool": "antigravity", "model": "opus-5.5-high" },
  { "tool": "antigravity", "model": "gemini-4-neon-high" },
  { "tool": "claude-code", "model": "claude-opus-5-5" },
  { "tool": "codex", "model": "gpt-5.2", "command_template": "codex exec --model {model} {prompt}" }
]
```

---

## CLI Subcommands Reference

| Subcommand | Key Flags & Defaults | Purpose |
| :--- | :--- | :--- |
| `mine-tasks` | `--repo <DIR>` (req), `--output <DIR>`, `--max-tasks <N>` (`10`), `--max-commits <N>` (`500`), `--history-mode auto\|commits\|merges`, `--strategy balanced\|recent`, `--prompt-hints dir\|none\|files`, `--include-path`/`--exclude-path`, `--lang`, `--auto-test-cmd`, `--verify`/`--verify-cmd`, `--dry-run`, `--overwrite` | Mine representative, noise-filtered tasks (`base_commit.txt`, `prompt.md`, diffs, v1.2 `meta.json`, optional `test_cmd.txt`) with optional `FAIL_TO_PASS` + oracle worktree validation and idempotent re-mining |
| `init-task` | `--tasks-dir <DIR>`, `--id <TASK_ID>` (req), `--base-commit <SHA>` (`HEAD`) | Scaffold an empty 4-file task directory for manual authoring |
| `run` | `--repo <DIR>` (req), `--tasks-dir <DIR>`, `--output-dir <DIR>`, `--matrix <JSON>`, `--test-cmd <CMD>`, `--lint-cmd <CMD>`, `--timeout <SEC>` (`300`) | Validate `--matrix` fail-fast, execute `(Tool x Model x Task)` matrix in detached worktrees, and write reports |
| `report` | `--input <RESULTS.jsonl>` (req), `--output-dir <DIR>` (req), `--tasks-dir <DIR>` (opt) | Regenerate `report.md` and `report.html` (with timeout badges); `--tasks-dir` loads per-task `meta.json` |
| `monitor` | `--brain-dir <DIR>` (defaults to `$ANTIGRAVITY_BRAIN_DIR`, or auto-scans Antigravity CLI and IDE brain dirs), `--limit <N>` (`5`), `--follow` / `--no-follow`, `--full` | Inspect or live-stream active conversation transcripts (`BENCHMARK_FULL_TRANSCRIPT=1` for full steps) |

---

## Repository Structure

| Path | Contents |
| :--- | :--- |
| `src/swe_ai_bench/` | Core package (`cli.py`, `runner.py`, `sandbox.py`, `adapters.py`, `miner.py`, `telemetry.py`, `report.py`, `models.py`) |
| `tests/` | Unit and Git worktree integration tests |
| `examples/matrix.antigravity.example.json` | Fast 2-entry `antigravity`-only (`agy`) model comparison matrix (`opus-5.5-high` vs. `gemini-4-neon-high`) |
| `examples/matrix.example.json` | Sample 4-entry cross-tool and cross-model benchmark matrix (`agy`, `claude`, `codex`) |
| `examples/tasks/TASK-001-fix-discount-rounding/` | Complete 6-file synthetic benchmark task template |
| `docs/specs/001-initial-mvp.md` | Initial MVP specification ([roadmap](docs/plans/00-ROADMAP.md)) |
| `docs/specs/2026-12-10-public-release-hardening-design.md` | Public release hardening specification |
