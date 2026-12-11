---
slug: prompt-quality-synthesis-and-readiness
kind: intent
status: accepted
---

# Intent: Prompt Quality Synthesis and Readiness

**Author**: @cc4i (with Product Analyst)  
**Date**: 2026-12-11  
**Target Milestone**: v1.5.0  

---

## 1. Problem Statement
*Describe the pain point or opportunity in plain terms. What cannot be done today? Who is affected?*

- **Current State**: When `swe-ai-bench mine-tasks` generates task suites from local git commit history, each task's `prompt.md` is built primarily from a single commit's subject line, raw commit body, directory scope hints, and a narrow subset of newly added function or class signatures. When real-world engineering commits have terse or empty commit bodies, rely on exported constants, enums, or struct fields, enforce specific CLI flags and user-facing output phrases in verification tests, or span non-Python codebases where bare symbol mentions suppress full signatures, the mined prompt omits essential behavioral contracts. Although mining attaches soft warning flags for sparse commit messages or inferred interfaces, those tasks are still selected into suites and executed by `swe-ai-bench run` without a clear readiness gate.
- **User Pain / Friction**:
  1. **Benchmark signal distortion from hidden contracts**: Evaluated coding agents frequently implement the right core logic yet fail verification solely because exact CLI flag names, required status or error strings, exported constant or struct-field names, or subtle edge-case semantics tested by verification patches were never stated in `prompt.md`.
  2. **Wasted wall-clock time and token budget**: Underspecified prompts force agents into long exploratory search loops across the repository, driving up turn counts, token usage, and timeout rates while measuring guesswork instead of software engineering skill.
  3. **Inconsistent cross-language contract extraction**: Non-Python commits lose exported constants, enums, type definitions, struct fields, and full signatures whenever a commit subject casually mentions a symbol name without its parameters or return types.
  4. **High manual curation cost**: Benchmark authors must currently read raw commits and verification diffs by hand to spot missing contracts and rewrite `prompt.md` files manually while being careful not to leak test names or ground-truth implementation code.
- **Impact & Urgency**: High. In real-world multi-model benchmark evaluations on production repositories, underspecified mined prompts can turn otherwise solvable engineering tasks into near-zero pass rates across all tested models, undermining trust in leaderboard rankings, cost-per-resolve comparisons, and cross-tool evaluations.

---

## 2. Proposed Outcome
*What does success look like when this is completed?*

Adopt a **Hybrid 3-Layer Prompt Quality Pipeline** that keeps default mining fast and offline while enabling high-clarity, leak-free, reviewable prompts and explicit readiness gates:

- **Layer 1: Offline Deterministic Contract Extraction in `mine-tasks`**:
  - Harvest enclosing merge or pull-request commit messages automatically whenever a candidate commit's own body is empty or sparse, without requiring network access.
  - Expand deterministic public contract extraction beyond standalone functions and classes to cover exported constants, enums, type definitions, struct fields, CLI flags referenced in verification tests, and concise public doc-comments, while fixing bare-name suppression in non-Python languages so full exported signatures are still surfaced when only the symbol name appears in commit text.
  - Strictly exclude function bodies, private or unexported helpers, and internal implementation details so deterministic extraction remains zero-leakage and fast.
- **Layer 2: Opt-In Issue-Style Prompt Refinement (`swe-ai-bench refine-tasks`)**:
  - Provide a decoupled, opt-in CLI command (`swe-ai-bench refine-tasks`) that reuses already-configured coding-agent CLI tools (requiring zero new third-party package dependencies) to rewrite raw mined prompts into clear, self-contained 6-section GitHub-issue-style specifications:
    1. `Problem Context`
    2. `Requirements`
    3. `Public API & CLI Contracts`
    4. `Edge Cases`
    5. `Acceptance Criteria`
    6. `Target Scope`
  - Preserve each original deterministically mined prompt as `prompt.raw.md` alongside the refined `prompt.md` so benchmark authors can diff and audit every refinement cleanly before running or sharing a task suite.
  - Execute refinement inside an isolated empty working directory with zero filesystem access to the target repository, its `.git` history, or ground-truth implementation code, passing only curated task context, public contracts, and behavioral test assertions.
  - Enforce an automated post-synthesis anti-leakage and contract-coverage gate that rejects any refined prompt leaking test filenames, test function names, private or unexported helper names, or verbatim implementation snippets, or omitting required public contracts tested by verification tests.
- **Layer 3: Prompt Readiness Tiering & Pre-Run Guard**:
  - Persist a structured `prompt_quality` readiness classification (`ready` vs. `needs_review`) and human-readable `prompt_gaps` diagnostics in each task's `meta.json`.
  - Add an optional `--require-ready` filter on `mine-tasks` so authors can automatically exclude underspecified tasks during suite generation.
  - Emit a prominent pre-run warning in `swe-ai-bench run` whenever a task directory contains `needs_review` tasks (listing affected task IDs and gap summaries), plus an opt-in `--strict-tasks` fail-fast mode that halts before spending model tokens on unreviewed suites.

---

## 3. Affected Users & Systems
*Who interacts with this change and which systems are touched?*

- **Target Personas / Users**:
  - Benchmark curators mining repeatable SWE task suites from private or public git repositories.
  - Evaluation engineers running multi-model and cross-tool benchmark matrices who need fair, high-signal prompts and early warnings before burning API budget.
  - Engineering leaders reviewing benchmark leaderboards who rely on pass rates reflecting coding capability rather than prompt ambiguity.
- **Affected Systems / Services**:
  - Task mining workflow (`swe-ai-bench mine-tasks`) and mined task bundle artifacts (`prompt.md`, `prompt.raw.md`, `meta.json`).
  - New opt-in prompt refinement command (`swe-ai-bench refine-tasks`) reusing existing configured CLI execution tools.
  - Benchmark execution pre-flight validation (`swe-ai-bench run`).
  - Automated tests and user documentation (`README.md`, `docs/FEATURE-MAP.md`).
- **Third-Party Dependencies**: None. All three layers must rely exclusively on the Python 3.14+ standard library, local `git`, and the user's already-installed coding-agent CLI binaries (only when `refine-tasks` is explicitly invoked).

---

## 4. Constraints & Boundaries
*What must NOT change? What constraints must be respected?*

- **Security & Privacy**:
  - Zero benchmark leakage: neither deterministic extraction nor opt-in refinement may expose test filenames, test function names, private or unexported helper names, or verbatim ground-truth implementation code in `prompt.md`.
  - Isolation during refinement: `refine-tasks` must invoke the chosen coding-agent CLI inside an empty temporary directory with zero access to the target repository or `.git` history, and must never write workstation paths, private repository identifiers, or credentials into task bundles.
  - Zero hidden network or paid model calls: default `mine-tasks` and `run` must remain 100% offline with respect to prompt generation; LLM synthesis occurs solely when a user explicitly invokes `refine-tasks`.
- **Performance**:
  - Layer 1 deterministic extraction and Layer 3 readiness checks must add negligible overhead to `mine-tasks` and `run` (completing locally without subprocess fan-out beyond standard git inspection).
  - Layer 2 `refine-tasks` must support bounded timeouts per task and deterministic status reporting without blocking or mutating tasks that fail validation.
- **Backward Compatibility**:
  - Existing task suites created before this change (lacking `prompt_quality`, `prompt_gaps`, or `prompt.raw.md`) must remain fully loadable and runnable by `swe-ai-bench run` and `swe-ai-bench report` with safe defaults.
  - Existing `mine-tasks` CLI flags and task directory layout (`prompt.md`, `meta.json`, `test_patch.diff`, `ground_truth.diff`, `setup.sh`) must remain backward-compatible.
- **Out of Scope**:
  - Phase 2 telemetry collectors and `results.jsonl` schema changes (such as time-to-first-edit, per-tool-call error rates, loop detection, or split thinking tokens).
  - External GitHub, GitLab, or issue-tracker API scraping or network fetches during task mining.
  - Silent or implicit LLM calls inside default `mine-tasks` or `run` executions.
  - Verbatim dumping of internal repository `docs/plans/` checklists or full design documents into `prompt.md` (which risks leaking exact implementation recipes, line numbers, or private helper names).
  - Changes to benchmark sandbox isolation, verification patch execution semantics, or report scoring formulas.

---

## 5. Open Questions & Assumptions
*What unknowns need resolution before or during technical design?*

1. **Phased rollout vs. single-release delivery**: Should Layer 1 (offline deterministic contract extraction) and Layer 3 (readiness tiering and pre-run guard) land first as Phase A while Layer 2 (opt-in `refine-tasks` synthesizer and automated anti-leakage gate) lands as Phase B, or should all three layers ship together in one Stage 2a/2b cycle?
2. **Standalone `refine-tasks` vs. optional `mine-tasks` chaining**: Should issue-style synthesis be exposed strictly as a standalone `swe-ai-bench refine-tasks` command (reinforcing explicit diff review of `prompt.raw.md` vs. `prompt.md`), or also offer an opt-in flag on `mine-tasks` for single-command convenience?
3. **Anti-leakage and coverage gate failure handling**: When a synthesized prompt fails the post-synthesis anti-leakage check or misses required public contracts, how many bounded retry attempts should `refine-tasks` perform before leaving `prompt.md` untouched (matching `prompt.raw.md`) and recording `prompt_quality: needs_review` with explicit failure reasons?
4. **Default `run` behavior on `needs_review` tasks**: Confirm whether `swe-ai-bench run` should default to printing a loud pre-run warning and continuing (making `--strict-tasks` an opt-in fail-fast gate), or fail fast by default with an opt-in override flag for exploratory runs.
5. **Literal-vs-fixture gap heuristic**: Determining `prompt_gaps` from verification tests requires distinguishing genuine behavioral contracts (CLI flags, status messages, error keywords, exported symbols) from arbitrary test fixture values (sample identifiers, mock hostnames, temporary paths) so `needs_review` stays high-precision with low false-positive noise.

---

## 6. Approval & Handover
- **Product Owner Review**: [x] Approved by @cc4i on 2026-12-11
- **Ready for Stage 2a (Spec)**: `docs/specs/2026-12-11-prompt-quality-synthesis-and-readiness-design.md`
