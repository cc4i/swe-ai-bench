# Intent: Universal Automated SWE AI Benchmark Harness (Model-vs-Model & Cross-Tool)

**Author**: Antigravity (with @cc4i)  
**Date**: 2026-09-21  
**Status**: Approved  
**Target Milestone**: v1.0-mvp (`001: Initial Core MVP`)  
**Pre-Research Reference**: [000-gemini-pre-research-notes.md](000-gemini-pre-research-notes.md) ([redacted private share link])

---

## 1. Problem Statement
*Describe the pain point or opportunity in plain terms. What cannot be done today? Who is affected?*

- **Current State**: Engineering teams use multiple AI coding harnesses (e.g., Antigravity `agy`, Claude Code `claude`, Codex CLI) and multiple foundation models (e.g., Claude Opus, Sonnet, Gemini Flash/Pro). However, evaluating them today relies on ad-hoc manual tests or static public benchmarks that do not reflect a team's own repositories, conventions, or tool-harness configurations.
- **User Pain / Friction**:
  1. **Confounded Variables**: It is difficult to isolate **foundation model intelligence** (Model A vs. Model B in the same tool) from **agentic harness ergonomics** (Tool X vs. Tool Y running the same or different models).
  2. **Working-Tree Pollution**: Running benchmarks directly in a developer's repository mutates working branches or requires tedious manual resets.
  3. **Lack of Multi-Dimensional Metrics**: Simple binary pass/fail checks miss critical regressions, diff churn ("lazy file rewrites"), token/cost trade-offs (e.g., Flash speed/cost vs. Opus reasoning), and trajectory efficiency.
- **Impact & Urgency**: Teams need an automated, deterministic CLI harness that can hook onto **any external software repository**, execute a `(Tool × Model × Task)` matrix unattended in isolated sandboxes, and generate a reproducible, metrics-driven comparative report.

---

## 2. Proposed Outcome
*What does success look like when this is completed?*

- **External Repo Hooking (Snapshot-Patch-Verify)**: Point `swe-ai-bench` at any local Git repository (or Git URL) + task catalog without polluting the target repo's active working branch, using ephemeral `git worktree` sandboxes pinned to `base_commit`.
- **Automated Task Mining (`mine-tasks`) & Curated Task Catalog**:
  - Support curated task folders (`prompt.md`, `base_commit.txt`, `test_patch.diff`, optional `ground_truth.diff`).
  - Provide a `mine-tasks` CLI command that automatically scans a target repository's Git history for commits touching both source files and test files, extracting `base_commit.txt` (parent SHA), `prompt.md` (from commit message), `test_patch.diff` (test file diffs), and `ground_truth.diff` (non-test file diffs).
- **Two-Axis Automated Matrix Runner**:
  - **Same-Tool Model-vs-Model**: Run multiple models under fixed tool scaffolding (e.g., `agy --model claude-opus-5-5` vs. `agy --model gemini-4-neon`).
  - **Cross-Tool Model-vs-Model / Harness-vs-Harness**: Built-in headless adapters for **Antigravity CLI (`agy`)** and **Claude Code CLI (`claude`)** (plus custom command/mock adapter support) with non-interactive flags (`-p`, `--dangerously-skip-permissions`) and strict timeouts.
- **4-Layer Telemetry & Scoring Engine**:
  1. **Layer 1 — Functional Correctness**: `Pass@1`, regression delta ($\Delta_{\text{reg}} = \text{Tests}_{\text{broken}} - \text{Tests}_{\text{fixed}}$), and `FAIL_TO_PASS` test patch verification.
  2. **Layer 2 — Trajectory & Navigation Efficiency**: Wall-clock execution time, turns-to-resolution (`total_turns`), `files_inspected`, `files_edited`, `file_relevance_precision`, `patch_application_failures`, and `error_self_correction_ratio` extracted via hybrid CLI log/transcript parser.
  3. **Layer 3 — Context Dynamics & Econometrics**: Hybrid token/cost telemetry (`prompt_tokens`, `completion_tokens`, `token_in_out_ratio`, `estimated_cost_usd`, and `cost_per_resolved_task` `CPRT`) from native CLI JSON/transcript logs + built-in pricing table + optional local HTTP proxy log hook.
  4. **Layer 4 — Code Quality & Surgical Hygiene**: Git diff stats (`lines_added`, `lines_deleted`) recorded *before* applying `test_patch.diff`, `diff_churn_score` against ground-truth patch size, `dependency_hallucination_count`, and `new_linter_warnings`.
- **Reproducible Triple-Format Report Generation**: Automatically emit:
  - `results.jsonl` (raw structured telemetry per run)
  - `report.md` (CLI / GitHub Actions Markdown leaderboard comparing Model-vs-Model in same tool & Model-vs-Model cross-tool)
  - `report.html` (self-contained interactive HTML visual comparison dashboard across all 4 telemetry layers)

---

## 3. Affected Users & Systems
*Who interacts with this change and which systems are touched?*

- **Target Personas / Users**: AI/SWE platform engineers, developer productivity teams, and developers benchmarking coding agents against their own codebases.
- **Affected Systems / Services**:
  - `src/swe_ai_bench/`: Core Python benchmark package (`cli.py`, `models.py`, `sandbox.py`, `adapters.py`, `miner.py`, `telemetry.py`, `runner.py`, `report.py`).
  - Target repositories under evaluation (accessed strictly read-only on main working tree via temporary `git worktree` checkouts).
- **Third-Party Dependencies**:
  - Local `git` CLI (`git worktree`, `git diff`, `git apply`).
  - Agent CLIs under test (`agy`, `claude`) + Python 3.10+ standard library.

---

## 4. Constraints & Boundaries
*What must NOT change? What constraints must be respected?*

- **Security & Isolation**:
  - Target repository's active branch and uncommitted working state MUST NEVER be modified or cleaned (`git clean` only ever runs inside disposable worktrees, which are forcibly removed in `finally` blocks).
  - Hidden evaluation tests (`test_patch.diff`) MUST ONLY be applied *after* the agent finishes execution and *after* git diff churn metrics are recorded, preventing the agent from gaming or reading the verification assertions during its run.
- **Performance & Reliability**:
  - Every agent execution must enforce a configurable hard wall-clock timeout (`timeout_seconds`) with process-group cleanup so hung CLI tools never stall the matrix.
- **Reproducibility**:
  - Every run records exact `base_commit`, tool, model ID, environment config, and git patch artifact produced by the agent.

---

## 5. Resolved Decisions (from Stage 1 Discovery)
1. **Task Sourcing**: Support both curated task folders AND automated `mine-tasks` CLI command from a target repo's Git commit history.
2. **Tool Adapters**: Built-in `antigravity` (`agy`) and `claude-code` (`claude`) headless CLI adapters (plus configurable command template / deterministic dry-run adapter for testing).
3. **Telemetry & Cost**: Hybrid collector parsing native CLI JSON/transcript logs + built-in model cost table estimator + optional local proxy log file ingestion with graceful fallback.
4. **Report Formats**: Emit all three: `results.jsonl`, `report.md`, and self-contained `report.html`.

---

## 6. Approval & Handover
- **Product Owner Review**: [x] Approved by @cc4i on 2026-09-21
- **Ready for Stage 2 (Design)**: `docs/specs/001-initial-mvp.md`
