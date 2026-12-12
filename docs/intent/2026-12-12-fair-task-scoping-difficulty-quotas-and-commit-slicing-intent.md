---
slug: fair-task-scoping-difficulty-quotas-and-commit-slicing
kind: intent
status: accepted
---

# Intent: Fair Task Scoping, Difficulty Quotas, and Quality-First Commit Slicing

**Author**: @cc4i (with Product Analyst)  
**Date**: 2026-12-12  
**Target Milestone**: v1.7.0  

---

## 1. Problem Statement
*Describe the pain point or opportunity in plain terms. What cannot be done today? Who is affected?*

**Classification**: **Contract-changing** (modifies default task-mining size bounds, difficulty grading, stratified selection quotas, default LLM-assisted commit slicing on shortfall, and opt-in per-task timeout semantics; requires a Stage 2a Spec before planning or code edits).

- **Current State**: Empirical analysis of the `kais` repository (`155` commits total, `40` non-noise commits) and the `kais-v15` mined benchmark suite (`5` tasks run against three models under a `600s` timeout) revealed four compounding flaws in how benchmark suites are scoped, graded, balanced, and timed:
  1. **Unbounded min/max mining scope**: Task mining currently sets a `1`-line minimum floor (admitting trivial `1–4` line typo/constant edits) while allowing up to `400` changed production source lines and `10` source files per commit, with zero cap on added test lines or diff hunks. In `kais-v15`, `TASK-004` spans `244` source lines, `24` hunks, `5` files, and `447` added test lines (`0/3` models passed), while `TASK-002` spans `131` source lines, `6` files, and `196` added test lines (`Gemini 4 Neon High` hit the `600s` cutoff at `600.2s` despite passing all `533` verification tests).
  2. **Hard-skewed and language-uncalibrated difficulty grading**: Current difficulty classification marks anything exceeding `100` raw source lines or `4` files as `Hard` and restricts `Easy` to at most `25` source lines, `1` file, and `2` hunks, without adjusting for language verbosity (for instance, Go boilerplate vs Python) or recognizing that high raw added test-line counts often reflect thorough table-driven test suites (such as `kais` `ca7bb01` at `82` source lines and `515` added test lines) rather than higher difficulty.
  3. **No difficulty quotas in balanced selection**: Balanced selection rotates by category (`bugfix`, `feature`, `refactor`) and applies only a one-time unseen-difficulty tie-breaker before filling remaining slots by commit-message richness and recency. As a result, `kais-v15` mined `0 Easy / 1 Medium / 4 Hard` (`80% Hard`). When a squash-heavy repository lacks small standalone commits (`kais` has only `6` commits under `400` lines: `0 Easy / 1 Medium / 5 Hard`), multi-concern commits bundle `3–4` independent changes inside shared files (`internal/tui/model.go`, `kaiscore/cmd/kais-cli/root.go`), so static filtering or deterministic file clustering cannot synthesize balanced `Easy` or `Medium` tasks.
  4. **Flat timeout mismatch**: Task metadata does not capture effort budgets, and runner execution applies a single fixed timeout (`600s`) regardless of task size or complexity, creating arbitrary timeout cliffs on legitimate harder tasks while distorting Cost Per Resolved Task (`CPRT`).

- **User Pain / Friction**:
  1. **Low-N Pass@1 compression**: An `80% Hard` suite collapses model differentiation into high-variance small-sample noise (`2/5` passed across all three evaluated configurations, wide Wilson confidence intervals).
  2. **Failed-run CPRT distortion**: Long failing runs consume `71%–78%` of total suite cost and create sharp timeout swings around `600s`.
  3. **Lack of signal calibration**: Suites need broad baseline signal across `Easy` and `Medium` tasks alongside `1–2` deliberate `Hard` challenge tasks when evaluating more than three tasks.

- **Impact & Urgency**: High. Benchmark suites mined from active engineering repositories currently over-represent massive multi-concern commits, preventing fair, repeatable comparisons across models and harnesses.

---

## 2. Proposed Outcome
*What does success look like when this is completed?*

- **Effort-calibrated size scoping and grading**:
  - Set a default minimum floor of `>= 5` changed production source lines (overridable via `--min-lines`) to exclude trivial `1–4` line edits.
  - Normalize production source line counts by language verbosity (`1.0x` Python/Ruby/JavaScript; `~1.3x` Go/TypeScript/Rust/Java/C++) and grade task difficulty with a composite effort grade across `(effective source lines, source files, distinct directories, diff hunks)` without penalizing thorough test suites via tight added-test-line caps.
  - Calibrate default size tiers so mined tasks fit bounded agent execution budgets:
    - `Easy`: `5–45` effective source lines, `1–2` source files, up to `5` hunks (no tight test-line cap).
    - `Medium`: up to `120` effective source lines, up to `4` source files, up to `14` hunks (no tight test-line cap).
    - `Hard`: up to `250` effective source lines, up to `6` source files, up to `24` hunks, with only a loose anti-bloat ceiling (`<= 1,000` added test lines).
  - Reject commits exceeding the `Hard` envelope by default unless explicitly widened by operator flags.

- **Configurable difficulty quotas for suites with `N > 3` tasks**:
  - Enforce explicit target difficulty distributions instead of a one-time unseen-difficulty bonus whenever mining more than `3` tasks.
  - Default distribution is `30% Easy / 50% Medium / 20% Hard` (configurable by the user), capping `Hard` challenge tasks at `<= 20%` (for example: `5` tasks targets `1 Easy / 3 Medium / 1 Hard`; `10` tasks targets `3 Easy / 5 Medium / 2 Hard`).

- **Strict shortfall enforcement and transparent reporting**:
  - Never silently backfill unmet `Easy` or `Medium` quota slots with extra `Hard` tasks.
  - Surface exact per-tier shortfalls clearly in mining diagnostics whenever quota targets remain unmet after selection and slicing.

- **Quality-first, LLM-default Hybrid Hunk-Indexed Commit Slicing**:
  - Run LLM-assisted commit slicing by default when a difficulty shortfall occurs (and via dedicated commit-slicing invocation), prioritizing slice quality over LLM cost, while providing an explicit opt-out flag (`--no-slice`) for fast, offline, deterministic mining.
  - Use an isolated CLI agent for semantic grouping of indexed commit hunks and test cases inside multi-concern commits (including commits where multiple features share the same source and test files), while performing deterministic patch reconstruction in Python strictly from the parent commit's real lines so diff headers never break and zero logic or tests are invented.
  - Gate every candidate slice on mandatory deterministic sandbox verification (the base commit with only the slice test patch must fail, and with both the slice test patch and slice ground-truth patch must pass) and anti-leakage prompt readiness checks.
  - Record transparent provenance metadata (`task_origin`, `parent_commit`, and `slicer_model`) in task metadata for cross-model bias auditing.

- **Effort-aligned per-task timeout budgets**:
  - Record an effort score and `recommended_timeout_seconds` per task (`Easy`: `300s`, `Medium`: `600s`, `Hard`: `900s`) in task metadata.
  - Support opt-in adaptive per-task timeouts (`--timeout auto`) during benchmark runs while preserving explicit fixed `--timeout <seconds>` overrides.

---

## 3. Affected Users & Systems
*Who interacts with this change and which systems are touched?*

- **Target Personas / Users**: Benchmark operators, model and harness evaluation engineers, and repository maintainers building representative SWE evaluation suites.
- **Affected Systems / Services**: Task mining pipeline, commit slicing and prompt refinement workflow, task catalog metadata format, benchmark execution runner timeout scheduling, and report metadata diagnostics.
- **Third-Party Dependencies**: Local authenticated CLI coding agents used by the isolated slicing workflow (consistent with the existing prompt refinement agent layer).

---

## 4. Constraints & Boundaries
*What must NOT change? What constraints must be respected?*

- **Security & Privacy**: Isolated slicing agents must run inside ephemeral sandboxes without reading workstation-global customizations or modifying host configuration directories. Mined and sliced task artifacts must never expose future repository history beyond `base_commit` or embed workstation-specific paths.
- **Quality & Anti-Contamination**: Every sliced ground-truth patch must consist strictly of real lines present in the parent commit diff (zero LLM-invented production code or fabricated test assertions). Every retained slice must pass independent fail-on-base and pass-on-oracle verification inside a clean worktree. Cross-model provenance (`slicer_model`) must remain visible in task metadata.
- **Performance & Determinism**: Passing `--no-slice` guarantees fast, deterministic, zero-LLM task mining suitable for offline scripts and CI pipelines. When enabled by default, slicing executes only when quota tiers have shortfalls or when explicitly invoked.
- **Backward Compatibility**: Legacy task directories lacking `recommended_timeout_seconds`, effort metadata, or slicing provenance fields must load cleanly and continue using standard runner timeout behavior.
- **Out of Scope**:
  1. Standalone non-commit synthetic task generation from scratch (all benchmark tasks remain grounded in real repository commits).
  2. Multi-repository suite pooling across multiple repositories in a single command (deferred to a future iteration).
  3. Telemetry, pricing, and reporting follow-ups identified in the `v1.6.0` CPRT audit (Tier-1 unmeasured cache-write badge, Resolved-Only Cost column, Go baseline compile-failure test accounting fix, and Haiku cache-read catalog update).
  4. Retroactive mutation or re-grading of existing `bench-results/` archives.

---

## 5. Open Questions & Assumptions
*What unknowns need resolution before or during technical design?*

1. Exact integer rounding and remainder allocation rule for `30% Easy / 50% Medium / 20% Hard` across small `N > 3` task counts (`N = 4, 5, 6, 7`), plus CLI syntax for custom difficulty-mix overrides (ratios vs exact counts).
2. Behavior when default LLM-assisted slicing triggers on shortfall in an environment where no CLI slicer binary or credentials are available (warn and return strict shortfall vs fail fast unless `--no-slice` is passed).
3. Default slicer CLI/model choice and bias-mitigation guidance when benchmarking models from the same vendor family used for slicing.
4. Candidate commit eligibility window for slicing (minimum and maximum parent commit diff size) and bounded retry rules when two concerns share a single diff hunk.

---

## 6. Approval & Handover
- **Product Owner Review**: [x] Approved by @cc4i on 2026-12-12
- **Ready for Stage 2a (Spec)**: `docs/specs/2026-12-12-fair-task-scoping-difficulty-quotas-and-commit-slicing-design.md`
