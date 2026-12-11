---
slug: benchmark-matrix-hardening
kind: intent
status: accepted
---

# Intent: Benchmark Matrix Hardening

**Author**: @cc4i (with Product Analyst)  
**Date**: 2026-12-10  
**Target Milestone**: v1.3.0  

---

## 1. Problem Statement
*Describe the pain point or opportunity in plain terms. What cannot be done today? Who is affected?*

- **Current State**: The benchmark matrix runner (`swe-ai-bench run`) executes coding-agent CLIs against tasks in attached Git worktrees, parses single-run plain-text or JSON telemetry without prompt-cache accounting, keys resume caches and reports solely by raw `(tool, model)`, computes cohort-relative scores across passing and failing runs together, infers test regressions from a single-test heuristic, and discards each run's generated diff and logs after writing summary metrics.
- **User Pain / Friction**:
  1. **Silent benchmark contamination**: Attached Git worktrees share the target repository's full object database and refs, allowing any agent running Git history inspection commands inside the sandbox to read future ground-truth commits and hidden verification tests directly.
  2. **Broken custom CLI invocation**: Matrix entries using custom command templates substitute multi-word or quoted prompts before splitting command arguments, splitting prompts across multiple CLI arguments or crashing on apostrophes and Markdown quotes.
  3. **Unfair cross-tool telemetry and broken Axis 2 comparisons**: Antigravity runs report full token counts while Claude Code runs emit plain text and silently fall back to tiny fixed heuristic estimates (`250/80` tokens), falsely winning token efficiency and cost badges. Meanwhile, differing tool-specific model identifiers prevent equivalent models from being paired in Axis 2 (`Cross-Tool Same Model`) comparison tables.
  4. **Distorted scoring and inaccurate regression counts**: Broken or crashed runs with minimal latency, tokens, or line edits skew cohort-relative Speed, Token, and Churn sub-scores for passing runs. Under-editing (`0.3x` churn) outscores surgical `1.0x` edits, and regression counts assume every task adds exactly one test, producing false regression penalties on multi-test tasks and missing real regressions when existing tests break.
  5. **Blocked A/B experiments, leaked child processes, and opaque failures**: Keying caches and reports strictly by `(tool, model)` blocks same-model A/B harness comparisons (differing flags, environment variables, or reasoning effort) and ignores changes to task prompts, test patches, test commands, or timeouts. Timed-out agent runs can leave orphaned child processes behind, missing-binary errors can be mis-cached, and discarding agent patches and verification logs prevents root-cause failure diagnosis.
  6. **Unmeasured stochastic variance, hidden cache economics, single-stack blindness, and serial bottleneck**: Single-trial (`n=1`) benchmarks cannot separate flaky passes from reliable fixes (`pass@k` vs. `pass^k`). Prompt-cache read and write tokens (63% to 98% of prompt volume in multi-turn sessions) are dropped or mispriced across tools, non-Python test runners fall back to binary `1/0` test counts, reports lack category/difficulty stratification and cost-vs-accuracy Pareto views, and strictly sequential execution turns multi-config or multi-trial sweeps into long wall-clock bottlenecks.
- **Impact & Urgency**: High. Benchmark validity, cross-tool fairness, and real-world cost accuracy depend on eliminating contamination, telemetry asymmetry, scoring distortions, and single-trial blind spots before running multi-tool evaluations on mined task suites.

---

## 2. Proposed Outcome
*What does success look like when this is completed?*

- **P0 — Contamination-Free Sandboxes & Reliable Process Isolation**:
  - Execute every agent run in an isolated sandbox truncated strictly at `base_commit` so no future commits, branches, tags, or reflogs are reachable inside the sandbox, while leaving the host repository untouched.
  - Terminate the entire agent process group cleanly on timeout so no background child processes survive after a timed-out run.
- **P0 — Safe CLI Dispatch, Native Telemetry Parity & Canonical Model Alignment**:
  - Preserve multi-word, multi-line, and quoted prompts intact as single arguments in custom command templates, and allow matrix entries to declare explicit argument arrays.
  - Enable structured JSON telemetry and explicit model selection for Claude Code (and aligned native structured telemetry across supported CLIs), tag every run with explicit telemetry provenance (`native`, `transcript`, `estimated`, `missing`), and exclude estimated or missing telemetry from token-efficiency and cost winner badges.
  - Support explicit matrix entry identity (`id`, human-readable `label`, `canonical_model`, and optional per-entry timeout) so Axis 2 pairs equivalent models across different tool naming conventions and A/B harness experiments on the same `(tool, model)` run independently without cache collisions.
- **P0 — Fair Cohort Scoring, Exact Regressions & Forensic Run Artifacts**:
  - Compute cohort-relative Speed, Token, Precision, and Churn sub-scores strictly over resolved runs (showing `N/A` when a configuration resolves zero tasks), and score diff churn symmetrically around optimal `1.0x` rather than rewarding under-edits.
  - Measure exact `FAIL_TO_PASS` and `PASS_TO_PASS` regressions per test case instead of assuming one test per task.
  - Invalidate cached runs automatically when task inputs (`prompt.md`, `test_patch.diff`, `test_cmd`), matrix configuration, or timeout change; never cache missing-binary errors; persist per-run forensic artifacts (`agent.patch`, `verify.log`, `stdout.log`, `stderr.log`); and classify every run with a structured failure reason (`passed`, `test_failed`, `timeout`, `no_edits`, `patch_apply_failed`, `cli_missing`, `tool_error`).
- **P1 — Multi-Trial Statistical Rigor**:
  - Support repeated benchmark trials (`--repeats k`) tracked by trial index and report mean `Pass@1` with 95% confidence interval, `pass@k` (solved on at least one trial), and `pass^k` (solved on all `k` trials).
- **P1 — Prompt-Cache Token Normalization & Configurable Pricing**:
  - Capture and normalize `cache_read_tokens`, `cache_creation_tokens`, uncached input tokens, and `cache_hit_rate` across disjoint-accounting CLIs (Antigravity, Claude Code) and subset-accounting CLIs (Codex and Gemini-style usage payloads).
  - Price uncached input, cache-read, cache-write, and output tokens accurately (preferring provider-reported cost when present) and support external pricing table overrides via CLI or per-entry matrix configuration.
- **P1 — Parallel Matrix Execution (`--concurrency N`)**:
  - Support bounded parallel execution (`--concurrency N`, default `1`) across independent `(task, config, trial)` matrix runs using separate isolated sandboxes so multi-model and multi-trial sweeps complete in a fraction of serial wall-clock time.
  - Guarantee race-free `results.jsonl` persistence, isolated per-run forensic artifacts, accurate per-run transcript attribution even when multiple runs execute or time out concurrently, and readable non-interleaved progress output.
- **P1 — Polyglot Test Verification & Stratified Pareto Reporting**:
  - Parse granular pass/fail counts and per-test identifiers across Python (`pytest`, `unittest`), JavaScript/TypeScript (`vitest`, `jest`), Go (`go test`), Rust (`cargo test`), and JUnit XML outputs.
  - Stratify Markdown and HTML benchmark reports by task category (`bugfix`, `feature`, `refactor`), difficulty (`Easy`, `Medium`, `Hard`), and language/stack, and include an Accuracy-vs-Cost (CPRT) Pareto frontier view.

---

## 3. Affected Users & Systems
*Who interacts with this change and which systems are touched?*

- **Target Personas / Users**: Benchmark operators, AI/SWE platform engineers, and engineering leaders comparing coding-agent harnesses, models, and harness configurations across real Git repositories.
- **Affected Systems / Services**:
  - Isolated task execution sandbox and verification harness
  - Coding-agent CLI adapters and matrix configuration schema (`examples/matrix*.json`, CLI defaults)
  - Multi-layer telemetry, prompt-cache accounting, cost calculation, and polyglot test output parsing
  - Benchmark execution runner, resume cache, and per-run artifact archiving
  - Benchmark report generator (`results.jsonl`, `report.md`, `report.html`) and user documentation
- **Third-Party Dependencies**: None added (must remain pure Python 3.14+ standard library plus local Git and configured coding-agent CLIs).

---

## 4. Constraints & Boundaries
*What must NOT change? What constraints must be respected?*

- **Security & Privacy**: Zero hardcoded workstation paths, private repository names, personal transcript contents, or credentials in code, tests, docs, or generated reports. All subprocess execution remains free of shell injection. Persisted run logs must stay strictly scoped to the user-chosen output directory.
- **Anti-Contamination**: Isolated agent sandboxes must not expose post-`base_commit` repository commits, remote/local branch refs, tags, or reflogs, and must never modify the source repository's active branch, index, or working tree.
- **Performance & Concurrency Safety**: Sandbox creation and optional baseline verification must avoid redundant work across matrix configurations (reusing per-task baseline test results across configs) and keep single-trial serial (`--concurrency 1`) defaults fast. Under `--concurrency N` (`N > 1`), concurrent workers must never corrupt `results.jsonl`, collide on temporary sandboxes or per-run artifact directories, cross-contaminate transcript attribution, or mutate the shared source repository.
- **Backward Compatibility**: Existing `matrix.json` files without new optional fields (`id`, `label`, `canonical_model`, `argv`, `timeout`), existing task folders, and previously generated `results.jsonl` records must continue to load and render reports cleanly using safe defaults for newly added metric fields.
- **Out of Scope**:
  - P2 operational runner controls: `--preflight` probe, `--only`/`--tasks`/`--retry-failed` subset filters, `--max-cost-usd` live budget stop, and `--sandbox docker` container execution backend (deferred to a follow-up iteration).
  - LLM-as-a-judge trajectory auditing (deterministic Git-history truncation eliminates future-commit leakage without extra model spend).
  - Adding external PyPI runtime dependencies or modifying the task-mining pipeline (`mine-tasks`).

---

## 5. Open Questions & Assumptions
*Resolved by @cc4i on 2026-12-10 prior to Stage 2a Spec:*

1. **Prompt token reporting convention (Resolved)**: Report `prompt_tokens` as total prompt volume (`uncached_input_tokens + cache_read_tokens + cache_creation_tokens`) alongside explicit `uncached_input_tokens`, `cache_read_tokens`, `cache_creation_tokens`, and `cache_hit_rate` so every CLI displays apples-to-apples context size while cost uses exact per-bucket rates.
2. **Native built-in CLI adapter scope (Resolved)**: Ship first-class structured-JSON adapters for `antigravity`, `claude-code`, and `codex`, leaving other CLIs on safe `command_template` / `argv`.
3. **Baseline test pass & default repeat count (Resolved)**: Automatically execute each task's verification test command once on unmodified `base_commit` (cached per task across all matrix configs) to compute exact `FAIL_TO_PASS` and `PASS_TO_PASS` baselines, while keeping `--repeats` defaulted to `1` (opt-in `--repeats k`).
4. **Assumption**: Live `agy --output-format json` stdout payload coverage for `cache_read_tokens` has not been verified via a paid API call; transcript-based harvesting covers both completed and timed-out `agy` runs and must avoid double-counting if stdout JSON also reports cache reads.
5. **Assumption**: Existing Dual-Angle weighting structures (Angle 1: 45/20/15/10/10, Angle 2: 70/15/15) remain preserved unless adjusted explicitly during specification for resolved-only normalization and symmetric churn scoring.

---

## 6. Approval & Handover
- **Product Owner Review**: [x] Approved by @cc4i on 2026-12-10
- **Ready for Stage 2a (Spec)**: `docs/specs/2026-12-10-benchmark-matrix-hardening-design.md`
