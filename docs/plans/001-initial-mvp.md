# Plan: Universal Automated SWE AI Benchmark Harness (`001-initial-mvp`)

**Linked Spec**: [`docs/specs/001-initial-mvp.md`](../specs/001-initial-mvp.md)  
**Author**: Antigravity (Architect)  
**Date**: 2026-09-21  
**Status**: Completed  

---

## 1. Scope & Strategy

- **Objective**: Build `swe-ai-bench`, an automated, reproducible Python benchmark harness capable of hooking onto any Git repository to evaluate models within the same tool (`agy` Model A vs. Model B) and across tools (`agy` vs. `claude-code`), using ephemeral `git worktree` sandboxes, task mining from Git history, 4-layer telemetry collection, and triple-format reporting (`results.jsonl`, `report.md`, `report.html`).
- **Strategy**: Strict Test-Driven Development (TDD) with zero external runtime dependencies (pure Python 3 standard library) and real Git repository integration tests.
- **Estimated Execution Groups**: 4 sequential TDD execution groups.

---

## 2. File Change Map

| Path | Change Type | Purpose / Description |
| :--- | :--- | :--- |
| `src/swe_ai_bench/__init__.py` | New | Package exports and version metadata |
| `src/swe_ai_bench/__main__.py` | New | Module entrypoint (`python3 -m swe_ai_bench`) |
| `src/swe_ai_bench/models.py` | New | Dataclasses for `TaskSpec`, `MatrixEntry`, and 4-layer `BenchmarkRunRecord` (`CorrectnessMetrics`, `EfficiencyMetrics`, `EconomicsMetrics`, `HygieneMetrics`) |
| `src/swe_ai_bench/sandbox.py` | New | `WorktreeSandbox` context manager for isolated `git worktree` creation, diff stats extraction, patch application, and guaranteed cleanup |
| `src/swe_ai_bench/miner.py` | New | `TaskLoader`, `init_task_scaffold`, and `GitTaskMiner` (`mine-tasks` from target repo commit history) |
| `src/swe_ai_bench/adapters.py` | New | Headless tool adapters: `AntigravityAdapter` (`agy`), `ClaudeCodeAdapter` (`claude`), `CommandTemplateAdapter`, and `ScriptedAdapter` (for deterministic testing) |
| `src/swe_ai_bench/telemetry.py` | New | 4-layer telemetry parser (CLI JSON/transcript log parser, pricing table cost calculator, diff churn & dependency drift analyzer, pytest/unittest output parser) |
| `src/swe_ai_bench/runner.py` | New | `BenchmarkOrchestrator` running the `(Tool × Model × Task)` matrix end-to-end |
| `src/swe_ai_bench/report.py` | New | Aggregator & report generator emitting `results.jsonl`, `report.md` (same-tool & cross-tool leaderboards + diagnostic insights), and self-contained `report.html` |
| `src/swe_ai_bench/cli.py` | New | CLI interface (`run`, `mine-tasks`, `init-task`, `report`) |
| `tests/test_models_and_telemetry.py` | New | Unit tests for 4-layer telemetry math, pricing estimation, diff churn, and log parsing |
| `tests/test_sandbox_and_miner.py` | New | Integration tests on temporary Git repos verifying `WorktreeSandbox` isolation and `GitTaskMiner` task extraction |
| `tests/test_runner_and_report.py` | New | End-to-end matrix tests verifying `BenchmarkOrchestrator`, `AntigravityAdapter`, `ClaudeCodeAdapter`, `report.md`, and `report.html` |
| `Makefile` | Modify | Ensure `PYTHONPATH=src` is set for `make test` and `make verify`, plus convenience `make demo-benchmark` target |

---

## 3. Micro-Stepped Execution Groups

### Execution Group 1: Core Data Models & 4-Layer Telemetry Engine (TDD)
- [x] **Step 1.1 (Red)**: Write unit tests in `tests/test_models_and_telemetry.py` covering `BenchmarkRunRecord` serialization, `diff_churn_score` calculation, `file_relevance_precision`, `error_self_correction_ratio`, token cost estimation (`claude-opus-5-5`, `gemini-4-neon`, etc.), and hybrid CLI log/JSON transcript parsing.
- [x] **Step 1.2 (Green)**: Implement `src/swe_ai_bench/models.py` and `src/swe_ai_bench/telemetry.py`.
- [x] **Step 1.3 (Refactor)**: Verify unit tests pass with zero warnings.

### Execution Group 2: Ephemeral Git Worktree Sandbox & Git History Task Miner (TDD)
- [x] **Step 2.1 (Red)**: Write integration tests in `tests/test_sandbox_and_miner.py` using real temporary Git repositories to test `WorktreeSandbox` (ensuring active branch is untouched, diff churn is measured before `test_patch.diff` is applied, and worktree is removed on exit/exception) and `GitTaskMiner` (`mine-tasks` splitting commits into `base_commit.txt`, `prompt.md`, `test_patch.diff`, and `ground_truth.diff`).
- [x] **Step 2.2 (Green)**: Implement `src/swe_ai_bench/sandbox.py` and `src/swe_ai_bench/miner.py`.
- [x] **Step 2.3 (Refactor)**: Run `pytest` / `unittest` suite and verify 100% pass rate.

### Execution Group 3: Headless Tool Adapters (`agy`, `claude`), Matrix Runner & Report Generator (TDD)
- [x] **Step 3.1 (Red)**: Write end-to-end tests in `tests/test_runner_and_report.py` testing `AntigravityAdapter`, `ClaudeCodeAdapter`, `BenchmarkOrchestrator` matrix execution across tasks, and generation of `results.jsonl`, `report.md`, and `report.html`.
- [x] **Step 3.2 (Green)**: Implement `src/swe_ai_bench/adapters.py`, `src/swe_ai_bench/runner.py`, `src/swe_ai_bench/report.py`, `src/swe_ai_bench/cli.py`, and `src/swe_ai_bench/__main__.py`.
- [x] **Step 3.3 (Verify)**: Run full test suite (`make test`).

### Execution Group 4: Documentation, Evals & Single-Command Verification
- [x] **Step 4.1**: Update `Makefile`, `README.md`, and `docs/plans/00-ROADMAP.md` to reflect completed MVP and CLI usage examples.
- [x] **Step 4.2**: Run `make verify` (`./scripts/verify.sh`) and ensure all artifact checks, syntax checks, unit/integration tests, and anti-shortcut checks pass with exit code 0.

---

## 4. Risk Matrix & Mitigations

| Risk | Severity | Mitigation Strategy |
| :--- | :--- | :--- |
| Agent mutates or corrupts target repo working tree | High | `WorktreeSandbox` checks out a detached `git worktree` in a temporary directory and forcibly removes it in `finally:`. |
| Agent reads hidden evaluation assertions to cheat | High | `test_patch.diff` is stored outside the worktree and only applied via `git apply` *after* the agent process exits and *after* git diff churn is recorded. |
| Agent CLI hangs on interactive permission prompt | High | Adapters enforce `-p` and `--dangerously-skip-permissions` plus hard `subprocess.run(..., timeout=timeout_seconds)`. |
| Missing token counts when CLI stdout is minimal | Medium | Hybrid telemetry parser extracts JSON/regex token metrics from stdout/stderr/proxy logs and falls back to character-based token estimation with model pricing tables. |

---

## 5. Proof of Correctness & Harness

- [x] **Command**: `make verify` exits code 0.
- [x] **Unit & Integration Tests**: All tests passing in `tests/`.
- [x] **Zero Anti-Shortcuts**: No `TODO`, `FIXME`, or placeholder stubs in `src/`.
