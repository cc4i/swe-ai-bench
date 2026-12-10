# Spec: Universal Automated SWE AI Benchmark Harness (`swe-ai-bench`)

**Linked Intent**: [`docs/intent/001-swe-ai-benchmark-harness.md`](../intent/001-swe-ai-benchmark-harness.md)  
**Author**: Antigravity (Spec Architect)  
**Date**: 2026-09-21  
**Status**: Approved  

---

## 1. Overview & Scope
*Summarize the functional and technical requirements derived from the approved intent artifact.*

- **Summary**: `swe-ai-bench` is a zero-dependency-overhead Python CLI & library that hooks onto any external Git repository to run automated, reproducible benchmarks across two axes: **Same-Tool Model-vs-Model** (e.g., `claude-opus-5-5` vs. `gemini-4-neon` in `antigravity`) and **Cross-Tool Model-vs-Model / Harness-vs-Harness** (e.g., `claude-code` CLI vs. `antigravity` CLI). It uses the **Snapshot-Patch-Verify** pattern with ephemeral `git worktree` sandboxes and emits 4-layer telemetry into `results.jsonl`, `report.md`, and `report.html`.
- **Target Users**: SWE/AI engineers evaluating models and agent harnesses on real repositories locally or in CI.
- **In Scope**:
  1. Ephemeral `git worktree` sandbox lifecycle (`WorktreeSandbox`) that guarantees zero mutation of the target repository's active branch.
  2. Task catalog loader (`TaskSpec`) and automated Git commit history task miner (`mine-tasks`).
  3. Headless tool adapters (`AntigravityAdapter` for `agy`, `ClaudeCodeAdapter` for `claude`, and `CommandTemplateAdapter` / deterministic mock support).
  4. 4-Layer Telemetry & Scoring Engine (Functional Correctness, Trajectory Efficiency, Econometrics/Cost, Code Hygiene/Diff Churn).
  5. Multi-format Report & Leaderboard Generator (`results.jsonl`, `report.md`, and interactive self-contained `report.html`).
- **Out of Scope**:
  - GUI mouse-click automation for non-CLI IDEs.
  - Multi-node Kubernetes task scheduling.

---

## 2. User Stories & Acceptance Criteria (Gherkin Scenarios)

### Story 1: Hook onto Any External Repository with Ephemeral Worktree Isolation
**As a** benchmark engineer  
**I want to** execute `(tool, model)` runs against a target repository at a specific `base_commit` without touching its working tree  
**So that** benchmarks are 100% reproducible and safe to run on active repositories.

#### Scenario 1.1: Clean Snapshot-Patch-Verify lifecycle in ephemeral worktree
```gherkin
Given a target Git repository at "/path/to/repo" with dirty or clean working state on branch "main"
And a benchmark task "TASK-001" pinned to base_commit "<SHA>" with "prompt.md" and "test_patch.diff"
When the benchmark runner executes "TASK-001" for tool "antigravity" and model "gemini-4-neon"
Then an isolated git worktree is created at a temporary directory checked out at "<SHA>"
And the agent executes inside the isolated worktree BEFORE "test_patch.diff" is applied
And git diff churn metrics are captured BEFORE "test_patch.diff" is applied
And "test_patch.diff" is applied and the verification test command is executed
And the temporary git worktree is forcibly removed upon completion
And "/path/to/repo" retains its exact original branch and working tree state
```

#### Scenario 1.2: Agent execution timeout and cleanup guarantee
```gherkin
Given a benchmark task configured with "timeout_seconds: 5"
When the invoked CLI agent hangs beyond 5 seconds
Then the adapter terminates the subprocess and records "timed_out: true" and "pass_at_1: false"
And the ephemeral git worktree is still cleanly removed in the finally block
```

---

### Story 2: Two-Axis Matrix Execution (Model-vs-Model & Cross-Tool)
**As a** platform engineer  
**I want to** run a matrix comparing multiple models in the same tool (`agy`) and models across tools (`agy` vs `claude`)  
**So that** I can isolate foundation model intelligence from agent harness overhead.

#### Scenario 2.1: Headless CLI invocation for Antigravity (`agy`) and Claude Code (`claude`)
```gherkin
Given a matrix configuration containing:
  | tool        | model           |
  | claude-code | claude-opus-5-5 |
  | antigravity | claude-opus-5-5 |
  | antigravity | gemini-4-neon   |
When the runner dispatches each matrix entry
Then "claude-code" invokes `claude -p "<PROMPT>" --dangerously-skip-permissions` with `ANTHROPIC_MODEL="claude-opus-5-5"`
And "antigravity" invokes `agy -p "<PROMPT>" --model "<MODEL>" --dangerously-skip-permissions`
And each run produces a standardized 4-layer BenchmarkRunRecord in "results.jsonl"
```

---

### Story 3: Automated Task Mining from Git History (`mine-tasks`)
**As a** repository maintainer  
**I want to** automatically extract reproducible benchmark tasks from commits in my repository that modified both production code and tests  
**So that** I can bootstrap a realistic benchmark suite in seconds without writing diffs by hand.

#### Scenario 3.1: Mining commits that include source and test modifications
```gherkin
Given a target Git repository with historical commits where commit "C2" (parent "C1") modifies "src/calculator.py" and "tests/test_calculator.py"
When the user runs `swe-ai-bench mine-tasks --repo /path/to/repo --output /path/to/tasks --max-tasks 5`
Then a task directory "TASK-001-<short_sha>" is generated containing:
  - "base_commit.txt" set to parent SHA "C1"
  - "prompt.md" synthesized from commit "C2" message and changed module context
  - "test_patch.diff" containing ONLY the diff for "tests/test_calculator.py"
  - "ground_truth.diff" containing ONLY the diff for "src/calculator.py"
```

---

### Story 4: 4-Layer Telemetry Collection & Comparative Report Generation
**As an** engineering lead  
**I want** every benchmark run to compute Functional Correctness, Trajectory Efficiency, Econometric Cost, and Code Hygiene metrics, and compile `results.jsonl`, `report.md`, and `report.html`  
**So that** I can make data-driven decisions on which tool and model to adopt.

#### Scenario 4.1: Multi-layer scoring and report generation
```gherkin
Given completed benchmark records in "results.jsonl" spanning multiple tools and models
When the report generator runs via `swe-ai-bench report` (or automatically at the end of `swe-ai-bench run`)
Then it computes aggregated leaderboard metrics per (tool, model) pair including:
  - Pass@1 rate, Regression Delta, Cost-Per-Resolved-Task (CPRT), Mean Latency, Mean Diff Churn Score, File Relevance Precision
And it writes "report.md" with Model-vs-Model (Same Tool) and Cross-Tool comparison tables and automated diagnostic insights
And it writes a self-contained "report.html" interactive dashboard
```

---

## 3. Architecture & Interface Contracts

### 3.1 Data Models & Schemas (`BenchmarkRunRecord`)
```json
{
  "$schema": "http://json-schema.org/draft-07/schema#",
  "title": "BenchmarkRunRecord",
  "type": "object",
  "properties": {
    "benchmark_run_id": { "type": "string" },
    "timestamp": { "type": "string", "format": "date-time" },
    "meta": {
      "type": "object",
      "properties": {
        "repo_path": { "type": "string" },
        "base_commit": { "type": "string" },
        "task": { "type": "string" },
        "tool": { "type": "string" },
        "model": { "type": "string" }
      },
      "required": ["repo_path", "base_commit", "task", "tool", "model"]
    },
    "correctness": {
      "type": "object",
      "properties": {
        "pass_at_1": { "type": "boolean" },
        "tests_passed": { "type": "integer" },
        "tests_failed": { "type": "integer" },
        "regression_delta": { "type": "integer" },
        "verification_exit_code": { "type": "integer" }
      },
      "required": ["pass_at_1", "tests_passed", "tests_failed", "regression_delta", "verification_exit_code"]
    },
    "efficiency": {
      "type": "object",
      "properties": {
        "total_turns": { "type": "integer" },
        "patch_application_failures": { "type": "integer" },
        "files_inspected": { "type": "integer" },
        "files_edited": { "type": "integer" },
        "file_relevance_precision": { "type": "number" },
        "error_self_correction_ratio": { "type": "number" }
      }
    },
    "economics": {
      "type": "object",
      "properties": {
        "prompt_tokens": { "type": "integer" },
        "completion_tokens": { "type": "integer" },
        "token_in_out_ratio": { "type": "number" },
        "wall_clock_seconds": { "type": "number" },
        "timed_out": { "type": "boolean" },
        "estimated_cost_usd": { "type": "number" }
      }
    },
    "hygiene": {
      "type": "object",
      "properties": {
        "lines_added": { "type": "integer" },
        "lines_deleted": { "type": "integer" },
        "ground_truth_lines_changed": { "type": "integer" },
        "diff_churn_score": { "type": "number" },
        "dependency_hallucination_count": { "type": "integer" },
        "new_linter_warnings": { "type": "integer" }
      }
    }
  },
  "required": ["benchmark_run_id", "meta", "correctness", "efficiency", "economics", "hygiene"]
}
```

### 3.2 CLI Subcommands Contract (`python3 -m swe_ai_bench`)
1. `swe-ai-bench init-task --tasks-dir <DIR> --id <TASK_ID> [--base-commit <SHA>]`: Scaffolds a new task folder.
2. `swe-ai-bench mine-tasks --repo <REPO_PATH> --output <TASKS_DIR> [--max-tasks <N>]`: Mines historical commits with source + test changes into reproducible benchmark tasks.
3. `swe-ai-bench run --repo <REPO_PATH> --tasks-dir <TASKS_DIR> --output-dir <OUT_DIR> [--matrix <CONFIG.json>] [--test-cmd <CMD>] [--lint-cmd <CMD>] [--timeout <SEC>]`: Runs the `(Tool × Model × Task)` benchmark matrix in isolated worktrees and emits `results.jsonl`, `report.md`, and `report.html`.
4. `swe-ai-bench report --input <RESULTS.jsonl> --output-dir <OUT_DIR>`: Regenerates `report.md` and `report.html` from an existing `results.jsonl`.

---

## 4. Policy, Security & Quality Constraints

- [x] **Subprocess Safety**: Never use `shell=True` when passing untrusted prompt texts to `claude` or `agy`; always pass argument lists (`["claude", "-p", prompt, "--dangerously-skip-permissions"]`).
- [x] **Worktree Isolation**: Never run `git checkout -f` or `git clean -fdx` on the user's primary repository directory—only on ephemeral worktrees created outside the repo tree.
- [x] **Anti-Gaming**: Apply `test_patch.diff` strictly *after* the agent finishes and *after* diff churn is measured.
- [x] **Zero External Package Bloat**: Implement using Python 3 standard library (`subprocess`, `json`, `pathlib`, `argparse`, `dataclasses`, `tempfile`, `shutil`, `re`, `statistics`) so it works out-of-the-box in any environment without dependency conflicts.

---

## 5. Adversarial Review & Sign-Off

- **Spec Gate Verdict**: [x] PASSED by `spec-validator`
- **Sign-off**: [x] Approved by @cc4i on 2026-09-21
- **Ready for Stage 3 (Build)**: `docs/plans/001-initial-mvp.md`
