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
# Download verified wheel / .zip release assets from GitHub Releases (v1.8.0+)
gh release download v1.8.0 --repo cc4i/swe-ai-bench --pattern "swe_ai_bench-*.whl"
uv pip install ./swe_ai_bench-1.8.0-py3-none-any.whl
swe-ai-bench --version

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

# 2. Mine reproducible tasks (including v1.5.0 readiness metadata in meta.json)
swe-ai-bench mine-tasks \
  --repo /path/to/existing-repo \
  --output bench-tasks \
  --max-tasks 10

# 2b. (Optional) Refine needs_review prompts into leak-free 6-section issue specs (defaults: --tool antigravity --model gemini-4-neon-high; preserves prompt.raw.md)
swe-ai-bench refine-tasks \
  --tasks-dir bench-tasks \
  --only-needs-review

# 3. Run the benchmark matrix (add --strict-tasks to fail fast on needs_review prompts)
swe-ai-bench run \
  --repo /path/to/existing-repo \
  --tasks-dir bench-tasks \
  --matrix examples/matrix.antigravity.example.json \
  --output-dir bench-results \
  --concurrency 2 \
  --repeats 1 \
  --timeout 600 \
  --sandbox-isolation hooks \
  --isolate-global-config \
  --test-cmd "pytest -q"

# 4. Regenerate Markdown and interactive HTML reports with task metadata
swe-ai-bench report \
  --input bench-results/results.jsonl \
  --output-dir bench-results \
  --tasks-dir bench-tasks
```

> **Quickstart tips**:
> - **Check installed CLI harnesses**: Every tool in `--matrix` must be installed and authenticated on `PATH` (verify with `which agy claude codex`); missing binaries exit with code `127`. Start with `examples/matrix.antigravity.example.json` (`agy` only: `opus-5.5-high`, `gemini-4-neon-high`, and `gemini-4-neon-medium` with `Tool & Turn Efficiency` `argv` rules; pass `--isolate-global-config` for a clean isolated baseline) if `claude` or `codex` is not installed on your machine, and switch to `examples/matrix.example.json` once all three CLIs are available.
> - **Target an existing repo with commit history**: `mine-tasks` scans up to 500 commits (`--max-commits`) with balanced stratified diversity (`--strategy balanced`), automatic PR merge fallback (`--history-mode auto`), enclosing merge/PR body harvest for empty-body branch commits, 3-way code/test/noise separation, subsystem-level prompt hints (`--prompt-hints dir`), expanded public interface/CLI-flag extraction, optional worktree oracle validation (`--verify` / `--verify-cmd`), and optional readiness filtering (`--require-ready`). Point `--repo` at an existing active repository (rather than a fresh 1–2 commit starter repo), use `--dry-run` to preview candidates, and optionally run `refine-tasks --only-needs-review` before `run --strict-tasks`.
> - **CLI invocation & monorepo scoping**: If `swe-ai-bench` is not on your `PATH`, substitute `PYTHONPATH=src python3 -m swe_ai_bench`. Run `agy models` to inspect valid `antigravity` (`agy`) slugs and effort tiers. On polyglot monorepos, pass `--include-path <PREFIX/**>`, `--lang <LANG>`, and `--auto-test-cmd` (or `--verify-cmd`) to generate scoped `test_cmd.txt` overrides automatically.

---

## 4-Layer Telemetry Metrics

Every benchmark run writes a structured JSONL record (`results.jsonl`), persists per-run forensic artifacts (`agent.patch`, `verify.log`, `stdout.log`, `stderr.log`, and pre-teardown `transcript.jsonl` under the run's `artifact_dir`), and atomically generates `report.md`, `report.html`, and `LIVE_STATUS.md`.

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
| `tool_calls_{read,edit,bash,other}` | Canonical tool-call mix extracted from transcripts/streams across `agy`, `claude`, and `codex` | Diagnostic | Info (Tier 2.3) |

### Layer 3: Context Dynamics & Economics

| Metric | How Measured | Goal | Weight (`A1 / A2`) |
| :--- | :--- | :---: | :---: |
| `wall_clock_seconds` / `timed_out` | Wall-clock subprocess duration and `--timeout` flag (default `600s`; POSIX process-group `SIGTERM -> SIGKILL` cleanup; visible `TIMEOUT` badges in reports) | `↓ / false` | **20% / —** |
| `prompt_tokens` / `uncached_input_tokens` / `cache_read_tokens` / `cache_creation_tokens` / `cache_creation_1h_tokens` / `cache_hit_rate` | Disjoint vs. subset prompt-cache normalization across JSON stdout and transcripts (`prompt_tokens = uncached + cache_read + cache_creation`, `5m` vs. `1h` cache-write split, `cache_hit_rate = cache_read / prompt_tokens`), exclusive stdout/transcript merge (zero double-counting) | `↓ / ↑ cache%` | **10% / —** (measured only) |
| `thinking_tokens` / `turn1_prompt_tokens` / `peak_prompt_tokens` | Arithmetic- and adapter-aware normalization of inclusive vs. disjoint reasoning tokens (tracked inside `completion_tokens`), plus Turn-1 and Peak per-turn prompt context | Diagnostic | Info (Tier 2.2 / 2.3) |
| `cache_write_unmeasured` / `estimated_cache_write_tokens` | Flags measured non-provider Anthropic runs with `cache_read > 0` and `cache_creation == 0`; passively records lower-bound positive `Δcache_read` bound (opt-in sensitivity via `report --estimate-unmeasured-cache-writes`) | `false` | Provenance warning |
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
- **Measured-Telemetry Eligibility Split**: Configurations with `"estimated"` or `"missing"` telemetry on resolved runs render `N/A (est.)` for Token Efficiency and cannot anchor `min_tok`; configurations with any estimated/missing run append `(est.)` to `CPRT` and all-attempt `Effective Tokens / Pass` and cannot win `Lowest CPRT` or enter the Accuracy-vs-CPRT Pareto frontier.
- **4-Tier Progressive Disclosure Reports (Zero Schema Changes)**: Both `report.md` and self-contained offline `report.html` regenerate directly from any existing or legacy `results.jsonl` without re-running benchmarks, organized into four progressive tiers:
  1. **Tier 1 — Executive Verdict**: Run scope metadata strip, Dual-Angle Winner summary, compact 8-column Executive Leaderboard (sortable by Angle 1 / Angle 2 in HTML; adds a 9th `pass@k / pass^k` column in Markdown on multi-trial runs), sticky section jump navigation in HTML, inline SVG Accuracy-vs-CPRT Pareto chart (`compute_pareto_frontier()`), and 6-dimension normalized sub-score breakdown.
  2. **Tier 2 — Four-Pillar Breakdown**: Computed from `BenchmarkRunRecord` fields across **2.1 Outcome & Code Quality** (`Pass@1` with `(+K verified on timeout)` diagnostic sub-detail when timed-out runs pass all tests with `0` regressions, aggregate `F2P Pass Rate %`, `Patch Regression Rate %` with broken `P2P` count, source `Diff Churn` + avg `+added / -deleted`, `Lint Clean Rate %` — noting `new_linter_warnings` defaults to `0` when `--lint-cmd` is omitted — and `dependency_hallucination_count`), **2.2 Cost & Token Efficiency** (`CPRT`, avg cost/run, all-attempt `Effective Tokens / Pass`, avg input/output tokens with `(think ...)` split, `token_in_out_ratio`, `Cache Hit %`, avg `uncached_input_tokens`, and `telemetry_source`/`cost_source` provenance with `⚠ CW unmeasured` + lower-bound bound when Anthropic cache writes were folded into `input_tokens`), **2.3 Agentic Trajectory & Navigation** (`total_turns`, `files_inspected`/`files_edited`, `file_relevance_precision`, `patch_application_failures`, `error_self_correction_ratio`, aggregated `hook_denials`, `Context (T1 / Peak)`, `Tool Mix (R/E/B)` rendering `-` on legacy archives, and 9-state Failure Mode Breakdown with stacked proportional bars in HTML), and **2.4 Latency & Wall-Clock Speed** (R-7 linear-interpolation `P50` / `P95` wall-clock latency, resolved mean vs. all-runs mean, timeout count & rate %, plus a `P50`/Mean/`P95` spread strip in HTML).
  3. **Tier 3 — Cross-Axis & Stratified Slices**: Axis 1 (`Model-vs-Model (Same Tool)`), Axis 2 (`Cross-Tool (Same Model)` grouped by `canonical_model`), and Stratified `Pass@1` tables (`By Difficulty`, `By Category`, `By Language`, inferring language from `meta.json` `files` when omitted).
  4. **Tier 4 — Granular Details & Collapsible Appendices**: Full Per-Task Run Matrix (with client-side Configuration and Outcome filters in HTML), followed by collapsible `<details>` appendices in HTML (and bottom Markdown tables) for the Per-Task Latency & Token Footprint chart (HTML), Benchmark Task Catalog, and Metric Formulas & Field Mapping.
- **Content-Hashed Resume Cache**: Re-running `swe-ai-bench run` against an existing `--output-dir` skips completed `(task_id, config_id, trial_index)` slots whose 16-char `content_hash` (covering the harness schema version, `sandbox_isolation`, the effective agent prompt, `test_patch.diff`, `test_cmd`, `lint_cmd`, `effective_timeout`, pricing rates, and hashed `env`) still matches, while automatically retrying `cli_missing` and `verification_error` entries and superseding invalidated slots without duplicates.
- **Environment-Failure Exclusion**: Runs classified `verification_error` stay in Tier 4.1 Per-Task Run Matrix but are excluded from Tiers 1–3 scorecards, leaderboards, Four-Pillar metrics, stratified tables, and the Pareto chart; both reports print `Excluded from scoring: N run(s) with verification_error`.
- **Diagnostic Visibility**: The Per-Task matrix shows `timeout (tests pass)` when a timed-out run's post-kill verification passes, `timeout (N hook denials)` / `hook_blocked (N denials)` when pre-tool hooks denied edits, plus an `F2P` column (`fail_to_pass_passed/fail_to_pass_total`), so strict timeout failures or hook denials are immediately visible alongside `EfficiencyMetrics.hook_denials`.

---

## Agent Execution Constraints & Sandbox Hygiene

- **Prompt constraints**: Every agent prompt ends with a `## Benchmark Execution Constraints` block stating the hard wall-clock limit (`--timeout <SEC|auto>`, default `600` s; `auto` resolves per-task `recommended_timeout_seconds` / difficulty tier `300s`/`600s`/`900s`, strict timeout-as-fail), autonomous benchmark mode (implement changes directly without waiting for human approval or creating/updating workflow docs, branches, commits, or PRs, while still following repository code-architecture and safety rules), targeted tests only (no full suite, repository-wide type checks, or repository-wide linters), shared tool & turn efficiency rules (parallel read-only batching, 300–600 line slices without re-reading context, 2–4 discovery turns skipping peripheral packages, and zero unrequested new/edited tests because hidden verification tests are applied after exit), foreground commands only, and stopping once targeted tests pass. Verification commands also run through `run_command_in_worktree()` with harness-only env vars (`CODEX_HOME`, `CLAUDE_CONFIG_DIR`, `ANTIGRAVITY_BRAIN_DIR`, `ANTHROPIC_AUTH_TOKEN`, `AGY_ADC_AUTH`, `SWE_AI_BENCH_CREDENTIAL_*`) stripped cleanly, and `WorktreeSandbox.capture_diff_stats()` removes any incidental untracked `uv.lock` created when absent at `base_commit`.
- **Sandbox control isolation (`--sandbox-isolation hooks|full|none`, default `hooks`)**: Target repositories often ship interactive SDLC hooks (`.agents/hooks.json`, `_agents/hooks.json`, `.claude/settings.json` `"hooks"`, `.githooks/`) that block edits without human-approved plans. In default `hooks` mode, `WorktreeSandbox` stashes and neutralizes repo hook configs (and sets `core.hooksPath /dev/null`) before the initial `Base snapshot` commit so `git status` stays clean and `diff_churn_score` has zero noise, while preserving `AGENTS.md` architectural rules. In `full` mode, repo instruction/rule surfaces (`AGENTS.md`, `CLAUDE.md`, `.agents/`, `.claude/`, editor rules) are also stashed during agent execution. In both modes, any path touched by `test_patch.diff`/`ground_truth.diff` is auto-exempt, and all stashed controls (including symlinks) are restored byte-for-byte after diff capture and before verification so repo self-tests see the authentic `base_commit` tree. Startup also emits a read-only warning if active user-global hooks exist outside the repository.
- **Global environment isolation (`--isolate-global-config`, default `False`)**: Orthogonal to `--sandbox-isolation`. When enabled, `WorktreeSandbox` provisions a `0700` ephemeral global config tree (`isolated_home`, `isolated_brain_dir`, `isolated_codex_home`, and `empty_mcp.json`), copies only `0600` non-symlink allowlisted auth files for `agy` and `codex` (leaving real `~/.gemini`, `~/.claude`, and `~/.codex` untouched), suppresses user-global hook warnings, and passes `--disable-slash-commands` (`agy`/`claude`) plus `--setting-sources` + `--strict-mcp-config --mcp-config <empty_mcp.json>` (`claude`, keeping real `HOME` intact for auth) while persisting `runs/<safe_run_id>/transcript.jsonl` before sandbox exit. Both `isolate_global_config` and `cache_write_1h_rate` are included in `content_hash`.
- **Process reaping**: Each sandbox carries a random run token in the agent environment. After the agent exits or times out, and again before the sandbox is deleted, the harness kills every process whose working directory is inside the sandbox or whose environment carries the token (a whole process group is signalled only when its leader also matches), so background test runs started by agents cannot outlive the run or interfere with the baseline and verification.
- **Unique sandbox roots**: Sandboxes are created as `<tmp>/swe_ai_bench_wt_*/swebench_<8 hex>`. Target repositories that derive per-checkout resources from the checkout directory name (for example a per-worktree test database or lock file) therefore get an isolated resource per sandbox. Such repositories may accumulate one test database per sandbox; drop them periodically.
- **Sandbox-local workspace packages & `PYTHONPATH`**: Both `WorktreeSandbox.agent_env()` and `run_command_in_worktree()` prepend `<worktree>/src`, `<worktree>`, and any editable workspace `.pth` paths to `PYTHONPATH`, so agent commands and verification tests import sandbox code at `base_commit` rather than installed site-packages or the parent checkout's `HEAD`.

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

## Built-in Model Pricing (`MODEL_FULL_PRICING_PER_1M`) & Custom Overrides

`resolve_model_pricing()` resolves `(input, output, cache_read, cache_write)` USD/1M rates in order: per-entry `pricing` override -> `--pricing <JSON>` catalog -> exact `model` / `canonical_model` / longest-prefix match in `MODEL_FULL_PRICING_PER_1M` (`33` explicit 4-rate tuples, with derived `MODEL_PRICING_PER_1M` preserved for backward compatibility) -> `default`. `resolve_model_cache_write_1h_rate()` resolves 1-hour cache-write rates (`2.0x` input in `MODEL_CACHE_WRITE_1H_PRICING_PER_1M` for Anthropic models, or explicit `"cache_write_1h"` in `--pricing`). Partial user `--pricing` overrides omitting cache keys expand using fallback multipliers (Anthropic `0.10x` read / `1.25x` write; `gpt-4.1*` `0.25x` read / `1.00x` write; Gemini, other `gpt-*`, and fallback `0.10x` read / `1.00x` write).

| Model Key | Input ($ / 1M) | Output ($ / 1M) | Cache Read ($ / 1M) | Cache Write 5m / 1h ($ / 1M) | Alias / Prefix Notes |
| :--- | :---: | :---: | :---: | :---: | :--- |
| `claude-opus-5-5` | `$4.00` | `$20.00` | `$0.20` | `$5.00 / $8.00` | Also matches `claude-opus-5.5`, `claude-opus`, `opus-5-5`, and `opus-5.5` (e.g. `opus-5.5-high`) |
| `claude-sonnet-5-5` | `$2.00` | `$10.00` | `$0.10` | `$2.50 / $4.00` | Also matches `claude-sonnet-5.5`, `claude-sonnet`, `sonnet-5-5`, and `sonnet-5.5` |
| `claude-haiku-5-5` | `$0.10` | `$0.50` | `$0.005` | `$0.125 / $0.20` | Also matches `claude-haiku-5.5`, `claude-haiku`, `haiku-5-5`, and `haiku-5.5` |
| `claude-opus-4-6` | `$5.00` | `$25.00` | `$0.50` | `$6.25 / $10.00` | Exact version key |
| `claude-sonnet-4-6` | `$3.00` | `$15.00` | `$0.30` | `$3.75 / $6.00` | Exact version key |
| `gemini-4-carbon` | `$4.00` | `$20.00` | `$0.20` | `$4.00 / $4.00` | Exact version key |
| `gemini-4-neon` | `$3.00` | `$15.00` | `$0.15` | `$3.00 / $3.00` | Exact version key |
| `gemini-4-hydrogen` | `$1.50` | `$7.50` | `$0.075` | `$1.50 / $1.50` | Exact version key |
| `gemini-3.8-flash` | `$0.75` | `$3.75` | `$0.075` | `$0.75 / $0.75` | Family prefix `gemini-flash` also uses `$0.75 / $3.75` |
| `gemini-3.5-flash-lite` | `$0.30` | `$2.50` | `$0.03` | `$0.30 / $0.30` | Exact version key |
| `gemini-3.1-pro` | `$2.00` | `$12.00` | `$0.20` | `$2.00 / $2.00` | Family prefix `gemini-pro` also uses `$2.00 / $12.00` |
| `gpt-5.4` | `$2.50` | `$15.00` | `$0.25` | `$2.50 / $2.50` | Exact version key |
| `gpt-5.3-codex` | `$1.75` | `$14.00` | `$0.175` | `$1.75 / $1.75` | Matched before `gpt-5` |
| `gpt-5.2-pro` | `$21.00` | `$168.00` | `$21.00` | `$21.00 / $21.00` | Matched before `gpt-5.2` |
| `gpt-5.2-codex` | `$1.75` | `$14.00` | `$0.175` | `$1.75 / $1.75` | Matched before `gpt-5.2` |
| `gpt-5.2` | `$1.75` | `$14.00` | `$0.175` | `$1.75 / $1.75` | Matched before `gpt-5` |
| `gpt-5` | `$1.25` | `$10.00` | `$0.125` | `$1.25 / $1.25` | Family prefix |
| `gpt-4.1` | `$2.00` | `$8.00` | `$0.50` | `$2.00 / $2.00` | Exact version key |
| `default` | `$2.50` | `$10.00` | `$0.25` | `$2.50 / $2.50` | Fallback for any unrecognized model slug |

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
| `meta.json` | Optional | [meta.json](examples/tasks/TASK-001-fix-discount-rounding/meta.json) | Display, taxonomy, scoping, and readiness metadata (`short_id`, `title`, `difficulty`, `effort_score`, `effective_src_lines`, `recommended_timeout_seconds`, `task_origin`, `parent_commit`, `slicer_model`, `summary`, `criteria`, `files`, `category`, `commit_sha`, `verified`, `warnings`, `prompt_quality`, `prompt_gaps`, `prompt_source`, `prompt_synthesizer`) |
| `prompt.raw.md` | Auto-backup | Generated by `refine-tasks` | Original deterministically mined `prompt.md` preserved atomically on first refinement (never overwritten on re-refinement) for human diff review |
| `prompt.rejected.md` | Diagnostic | Generated on failed `refine-tasks` | Rejected draft and structured anti-leakage/structure/coverage violation reasons when all bounded synthesis attempts fail (leaving `prompt.md` untouched) |

### Creating, Slicing & Refining Tasks: `mine-tasks`, `slice-tasks`, `refine-tasks`, and `init-task`

| Method | Best For | What It Creates |
| :--- | :--- | :--- |
| `swe-ai-bench mine-tasks` | Bootstrapping difficulty-balanced, bounded-budget tasks from Git history | Scans up to 500 commits (`commits` + automatic `merges` shortfall fallback in `history_mode="auto"`), enforces fair scope bounds (`5..250` language-weighted effective source lines, `<= 6` files, `<= 24` hunks, `1..1,000` added test lines), fills stratified non-backfill `30,50,20` Easy,Medium,Hard quotas (`--difficulty-mix`, Hamilton rounding when `--max-tasks > 3` and `--strategy balanced`), resolves tier shortfalls via lazy isolated LLM commit slicing (`--no-slice` to keep offline), harvests enclosing PR merge bodies & polyglot contracts, automatically refines mined non-sliced tasks across all languages via `refine-tasks` (`--refine` default ON, `--no-refine` opt-out, `--refine-*` overrides, fail-closed exit `1`), and writes `base_commit.txt`, `prompt.md`, `test_patch.diff`, `ground_truth.diff`, 20-key `meta.json` (`difficulty`, `effort_score`, `effective_src_lines`, `recommended_timeout_seconds`, `task_origin`, `parent_commit`, `slicer_model`), and optional `test_cmd.txt` |
| `swe-ai-bench slice-tasks` | Decomposing an oversized multi-hunk commit into 1–3 atomic scoped subtasks | Indexes hunks & lines of `--commit <SHA>`, invokes the configured CLI adapter inside `IsolatedGlobalAgentEnv` with strict `CommitSlicePlan` JSON output (`{"slices": [...]}`), reconstructs candidate patches in an ephemeral `WorktreeSandbox` (`git add -N` + `git diff`, `TASK-NNN-<sha7>-sK`), enforces per-slice size/hunk/anti-leakage caps (`SliceConfig` defaults `<= 120` eff source lines, `<= 4` files, `<= 14` hunks, `<= 1,000` test lines), multiset subset validation, and hidden-test `FAIL_TO_PASS` oracle verification (optional `--dry-run` skips CLI & writes) |
| `swe-ai-bench refine-tasks` | Upgrading mined prompts (automatically in `mine-tasks` or standalone) into clear 6-section GitHub-issue specs | Reuses existing configured CLI adapters (`antigravity`, `claude-code`, `codex`, or custom `--command-template`/`--argv`) inside an isolated empty `TemporaryDirectory` (zero `.git`, zero repo files, zero ground-truth function bodies in input), enforces an automated Anti-Leakage + 6-Section Structure + Contract Coverage gate with bounded retries (`--max-retries` `0..3`), preserves `prompt.raw.md`, stamps `meta.json` (`ready` / `synthesized`), and writes `prompt.rejected.md` on failure without mutating `prompt.md` or downgrading already-`ready` tasks |
| `swe-ai-bench init-task` | Authoring curated or synthetic tasks by hand | Scaffolds `base_commit.txt`, `prompt.md`, empty `test_patch.diff`, and empty `ground_truth.diff` |

> **3-Layer Prompt Quality Pipeline**:
> 1. **Layer 1 (Deterministic Extraction)**: `mine-tasks` harvests enclosing PR descriptions (excluding direct-to-main commits), parameter-checked polyglot public contracts, leading single-sentence doc-comments, and `## Expected CLI Flags` with zero function bodies (`--no-slice --no-refine` runs 100% offline with zero LLM calls).
> 2. **Layer 2 (Mandatory Default Isolated Refinement)**: Unless `--no-refine` is passed, `mine-tasks` automatically runs `refine-tasks` (`fail_on_error=True`) across all newly mined non-sliced tasks in any supported language inside a fresh empty temporary directory (`stream_progress=False, concurrent_mode=False`), fails closed on timeouts or non-zero exits, blocks test filenames/functions, private helpers, `>= 6`-token implementation-body shingles, and workstation/git paths before writing `prompt.md`, and returns deterministic exit codes (`0` success/dry-run, `1` failure, `2` config error).
> 3. **Layer 3 (Readiness Tiering & Pre-Run Guard)**: `swe-ai-bench run` emits a single `[Warning]` on `stderr` when any task is marked `needs_review` (and proceeds for backward compatibility), while `--strict-tasks` fails fast with exit code `2` before creating any sandbox or spending API tokens. Legacy task suites lacking `prompt_quality` default to `unknown` and run cleanly under both modes.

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
| `pricing` | `object \| null` | No | Per-entry USD/1M token rates: `{"input": float, "output": float, "cache_read"?: float, "cache_write"?: float, "cache_write_1h"?: float}` |
| `image` | `string \| null` | No | Optional Artifact Registry image URI override (`1..256` chars); defaults to `<cloud-registry>/harness-<harness>:latest` (or `:<cloud-image-tag>`) resolved to immutable `@sha256:...` |
| `machine_type` | `string \| null` | No | Optional Cloud Build machine class override (`E2_MEDIUM`, `E2_HIGHCPU_8`, `E2_HIGHCPU_32`, `N1_HIGHCPU_8`, `N1_HIGHCPU_32`) |
| `cloud_secret` | `string \| null` | No | Optional Secret Manager secret name overriding `swe-ai-bench-auth-<harness>` |

### Built-in Adapters & Custom CLIs

| `tool` / Mode | Invoked Command (`shell=False`) | Environment Variables Set |
| :--- | :--- | :--- |
| `antigravity` / `agy` | `agy -p <prompt> --model <model> --output-format json --dangerously-skip-permissions` | Inherits env + `entry.env` (auto-scans Antigravity CLI and IDE brain directories unless `ANTIGRAVITY_BRAIN_DIR` is set; concurrent-safe transcript ownership) |
| `claude-code` / `claude` | `claude -p <prompt> --model <model> --output-format stream-json --verbose --dangerously-skip-permissions` (plus `--disable-slash-commands`, `--setting-sources`, `--strict-mcp-config --mcp-config <empty_mcp.json>` when `--isolate-global-config`) | `ANTHROPIC_MODEL=<model>`, `CLAUDE_MODEL=<model>` + `entry.env` (`message.id` dedup, `result.modelUsage`, `$CLAUDE_CONFIG_DIR/projects` timeout fallback) |
| `codex` / `codex-cli` | `codex exec --json --model <model> --sandbox workspace-write -- <prompt>` | Inherits env + `entry.env` (isolated `CODEX_HOME` with `auth.json` + empty `config.toml` when `--isolate-global-config`; cumulative `turn.completed` guard & `$CODEX_HOME/sessions/**/rollout-*.jsonl` timeout fallback) |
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

## Remote Execution on Google Cloud Build (`v1.8.0`)

`swe-ai-bench run --backend cloud-build` fans out shards across uniform Cloud Build workers (`E2_HIGHCPU_8` default) using prebaked polyglot container images (`docker/Dockerfile.{base,claude,codex,agy}`), ephemeral truncated `git bundle` history (`base_commit` ancestry only), and Secret Manager `CredentialEnvelope` injection wiped from `/dev/shm` on `EXIT`.

```bash
# 1. Attach per-harness credentials into Secret Manager (zero secrets in repo/images/GCS)
swe-ai-bench cloud auth set claude --mode vertex-adc --vertex-region global --cloud-project "$GCP_PROJECT"
swe-ai-bench cloud auth set agy --mode vertex-adc --vertex-region global --cloud-project "$GCP_PROJECT"
swe-ai-bench cloud auth check --harness claude --cloud-project "$GCP_PROJECT"
swe-ai-bench cloud auth check --harness agy --cloud-project "$GCP_PROJECT"

# 2. (Optional) Prebake base/harness images or a target-repo OS overlay across all harnesses
swe-ai-bench cloud prebake --cloud-project "$GCP_PROJECT" --harness all
swe-ai-bench cloud prebake --cloud-project "$GCP_PROJECT" --harness all \
  --target-dockerfile ./bench.Dockerfile --image-tag java21

# 3. Dispatch remote shards asynchronously (or with --cloud-hybrid-local antigravity) and merge
swe-ai-bench run --backend cloud-build \
  --cloud-project "$GCP_PROJECT" --cloud-bucket "$GCS_BUCKET" \
  --repo /path/to/existing-repo --tasks-dir bench-tasks --matrix examples/matrix.example.json \
  --cloud-wait --output-dir bench-results

# 4. (Optional) Dispatch automated Python + Go leaderboard sweep & render static GitHub Pages site
swe-ai-bench cloud leaderboard-run \
  --suite-manifest benchmarks/suites.json --matrix benchmarks/leaderboard-matrix.json \
  --litellm-config benchmarks/litellm-models.yaml \
  --cloud-project "$GCP_PROJECT" --cloud-bucket "$GCS_BUCKET" \
  --cloud-finalize-dispatch "<OWNER>/<REPO>"
swe-ai-bench site build --snapshots-dir ./snapshots --output-dir ./_site
```

Automated GitHub Actions workflows (`.github/workflows/prebake-images.yml`, `leaderboard-bench.yml`, and `pages.yml`) check upstream harness versions nightly, rebuild & smoke-test containers on Cloud Build, run dual-harness `agy` vs. `claude` (loopback LiteLLM Vertex AI ADC via `benchmarks/litellm-models.yaml`) benchmarks across pinned Python (`cc4i/swe-ai-bench`) and Go (`cc4i/kais`) suites (`benchmarks/suites.json`), and publish scrubbed `LeaderboardSnapshot` JSON to GitHub Pages.

---

## CLI Subcommands Reference

| Subcommand | Key Flags & Defaults | Purpose |
| :--- | :--- | :--- |
| `--version` | Top-level flag | Print active `swe-ai-bench v<__version__>` and exit `0` |
| `mine-tasks` | `--repo <DIR>` (req), `--output <DIR>`, `--max-tasks <N>` (`10`), `--max-commits <N>` (`500`), `--min-lines` (`5`), `--max-lines` (`250`), `--max-files` (`6`), `--max-hunks` (`24`), `--min-test-lines` (`1`), `--max-test-lines` (`1000`), `--difficulty-mix` (`30,50,20`), `--history-mode auto\|commits\|merges`, `--strategy balanced\|recent`, `--slice-on-shortfall`/`--no-slice` (`True`), `--slice-tool`/`--slice-model` (`antigravity`/`gemini-4-neon-high`), `--slice-command-template`, `--slice-timeout` (`180`), `--slice-max-attempts` (`2`), `--slice-max-parents` (`3`), `--refine`/`--no-refine` (`True`), `--refine-tool`/`--refine-model` (`antigravity`/`gemini-4-neon-high`), `--refine-command-template`, `--refine-timeout` (`180`), `--refine-max-retries` (`1`), `--prompt-hints dir\|none\|files`, `--include-path`/`--exclude-path`, `--lang`, `--auto-test-cmd`, `--verify`/`--verify-cmd`, `--require-ready`, `--dry-run`, `--overwrite` | Mine bounded, difficulty-balanced, deduplicated tasks (`base_commit.txt`, `prompt.md`, diffs, 20-key `meta.json`, optional `test_cmd.txt`), enforcing `30,50,20` quotas when `--max-tasks > 3`, slicing shortfalls unless `--no-slice`, and refining newly mined non-sliced tasks across all languages unless `--no-refine` |
| `slice-tasks` | `--repo <DIR>` (req), `--commit <SHA>` (req), `--output <DIR>` (`.evals/tasks`), `--target-difficulty auto\|Easy\|Medium` (`auto`), `--max-slices` (`3`), `--tool <TOOL>` (`antigravity`), `--model <MODEL>` (`gemini-4-neon-high`), `--command-template`, `--timeout` (`180`), `--max-attempts` (`2`), `--verify-cmd`, `--verify-timeout` (`120`), `--dry-run`, `--overwrite` | Decompose an oversized multi-hunk commit into 1–3 atomic `Easy`/`Medium` subtasks inside an isolated environment with `WorktreeSandbox` (`git add -N` + `git diff`) reconstruction, per-slice `SliceConfig` size/anti-leakage/multiset-subset validation, and hidden-test `FAIL_TO_PASS` oracle verification (`0` success, `1` slice/runtime error, `2` validation error) |
| `refine-tasks` | `--tasks-dir <DIR>` (`.evals/tasks`), `--tool <TOOL>` (`antigravity`), `--model <MODEL>` (`gemini-4-neon-high`), `--command-template`/`--argv`, `--only-needs-review`, `--task-id <ID>` (rep), `--timeout <SEC>` (`180`), `--max-retries <N>` (`1`, `0..3`), `--dry-run`, `--fail-on-error` | Synthesize task prompts (invoked by default in `mine-tasks` or standalone) into 6-section GitHub-issue specs using existing CLI adapters inside an empty `TemporaryDirectory` with automated Anti-Leakage + Structure + Contract Coverage verification, `prompt.raw.md` preservation, `prompt.rejected.md` diagnostics, and deterministic exit codes (`0`/`1`/`2`) |
| `init-task` | `--tasks-dir <DIR>`, `--id <TASK_ID>` (req), `--base-commit <SHA>` (`HEAD`) | Scaffold an empty 4-file task directory for manual authoring |
| `run` | `--repo <DIR>` (req), `--tasks-dir <DIR>`, `--output-dir <DIR>`, `--matrix <JSON>`, `--pricing <JSON>`, `--test-cmd <CMD>`, `--lint-cmd <CMD>`, `--timeout <SEC\|auto>` (`600`), `--repeats <K>` (`1`), `--concurrency <N>` (`1`), `--sandbox-isolation hooks\|full\|none` (`hooks`), `--isolate-global-config`, `--strict-tasks`, `--backend local\|cloud-build` (`local`), `--cloud-project`, `--cloud-bucket`, `--cloud-machine-type` (`E2_HIGHCPU_8`), `--cloud-max-parallel` (`10`), `--cloud-image-tag`, `--cloud-hybrid-local`, `--cloud-artifacts full\|minimal`, `--cloud-dry-run`, `--cloud-wait`/`--cloud-no-wait` | Validate inputs fail-fast, execute `(Tool x Model x Task x Trial)` matrix locally or remotely on Cloud Build (`cloud_worker` + `cloud_finalizer`) with truncated bundles, hook/global config isolation, PGID timeout cleanup, cached baselines, forensic artifacts, content-hashed resume, and fair Pareto reports |
| `cloud` | `auth set\|check\|revoke`, `prebake [--target-dockerfile] [--image-tag]`, `status [--shard]`, `merge [--include-artifacts]`, `leaderboard-run` | Manage Secret Manager `CredentialEnvelope` secrets, build/smoke-verify Artifact Registry images, inspect live shards, merge remote/local results, and dispatch multi-suite leaderboard sweeps |
| `site build` | `--snapshots-dir <DIR>` (req), `--output-dir <DIR>` (req), `--title <STR>` (opt) | Validate scrubbed `LeaderboardSnapshot` JSON files and build static GitHub Pages site (`index.html`, `assets/`, `data/`) |
| `report` | `--input <RESULTS.jsonl>` (req), `--output-dir <DIR>` (req), `--tasks-dir <DIR>` (opt), `--rescore`, `--pricing <JSON>`, `--estimate-unmeasured-cache-writes`, `--cache-write-ttl 5m\|1h` (`5m`) | Regenerate 4-Tier Progressive Disclosure `report.md` and self-contained offline `report.html` from `results.jsonl`, or non-destructively `--rescore` saved archive logs (`stdout.log`, `stderr.log`, `transcript.jsonl`) and re-price tokens (with optional `--pricing` or sensitivity `--estimate-unmeasured-cache-writes`) into a distinct `--output-dir` |
| `monitor` | `--brain-dir <DIR>` (defaults to `$ANTIGRAVITY_BRAIN_DIR`, or auto-scans Antigravity CLI and IDE brain dirs), `--limit <N>` (`5`), `--follow` / `--no-follow`, `--full` | Inspect or live-stream active conversation transcripts (`BENCHMARK_FULL_TRANSCRIPT=1` for full steps) |

---

## Repository Structure

| Path | Contents |
| :--- | :--- |
| `src/swe_ai_bench/` | Core package (`cli.py`, `runner.py`, `sandbox.py`, `adapters.py`, `miner.py`, `slicer.py`, `refiner.py`, `telemetry.py`, `report.py`, `models.py`, `cloud.py`, `cloud_schemas.py`, `cloud_gcs.py`, `cloud_worker.py`, `cloud_finalizer.py`, `site.py`) |
| `benchmarks/` | Pinned Python & Go leaderboard suites (`suites.json`, `suites/{python,go}/`), native-adapter matrix (`leaderboard-matrix.json`), and Vertex AI ADC LiteLLM routing (`litellm-models.yaml`) |
| `docker/` & `scripts/` | Polyglot harness containers (`Dockerfile.{base,claude,codex,agy}`, `entrypoint.sh`, `litellm-models.default.yaml`) and automation (`check_harness_versions.py`, `release_notes.py`) |
| `tests/` | Unit and isolated-sandbox integration tests |
| `examples/matrix.antigravity.example.json` | 3-entry `antigravity`-only (`agy`) comparison matrix (`opus-5.5-high`, `gemini-4-neon-high`, `gemini-4-neon-medium`) with `Tool & Turn Efficiency` `argv` rules |
| `examples/matrix.example.json` | Sample 4-entry cross-tool and cross-model benchmark matrix (`agy`, `claude`, `codex`) |
| `examples/tasks/TASK-001-fix-discount-rounding/` | Complete 6-file synthetic benchmark task template |
| `docs/specs/001-initial-mvp.md` | Initial MVP specification ([roadmap](docs/plans/00-ROADMAP.md)) |
| `docs/specs/2026-12-10-public-release-hardening-design.md` | Public release hardening specification |
| `docs/specs/2026-12-10-benchmark-matrix-hardening-design.md` | Benchmark matrix hardening specification |
| `docs/specs/2026-12-11-report-progressive-disclosure-and-expanded-metrics-design.md` | 4-Tier progressive disclosure report & expanded metrics specification |
| `docs/specs/2026-12-11-prompt-quality-synthesis-and-readiness-design.md` | Hybrid 3-layer prompt quality synthesis & readiness specification |
| `docs/specs/2026-12-12-telemetry-accounting-explicit-model-pricing-and-harness-fairness-design.md` | `v1.6.0` telemetry accounting, explicit 4-rate pricing, global isolation & `--rescore` specification |
| `docs/specs/2026-12-12-fair-task-scoping-difficulty-quotas-and-commit-slicing-design.md` | `v1.7.0` fair task scoping bounds, `30/50/20` difficulty quotas, `--timeout auto`, & LLM commit slicing specification |
| `docs/specs/2026-12-13-cloud-build-remote-runner-and-prebaked-harnesses-design.md` | `v1.8.0` Cloud Build remote runner, polyglot/LiteLLM prebaked harnesses, Secret Manager auth, & automated release pipeline specification |
