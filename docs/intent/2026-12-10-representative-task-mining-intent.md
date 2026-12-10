---
slug: representative-task-mining
kind: intent
status: accepted
---

# Intent: Representative Task Mining

**Author**: @cc4i (with Product Analyst)  
**Date**: 2026-12-10  
**Target Milestone**: v1.2.0  

---

## 1. Problem Statement
*Describe the pain point or opportunity in plain terms. What cannot be done today? Who is affected?*

- **Current State**: Automated task mining (`swe-ai-bench mine-tasks`) scans the most recent 100 non-merge commits on `HEAD` and emits the first `N` commits that modify at least one test-like path and at least one non-test path. Every non-test file is treated as production source code, every mined task receives a single hardcoded difficulty label (`Standard`), prompts duplicate the commit subject and expose the exact list of ground-truth edited files, and no commit filtering, diversity balancing, patch-integrity checks, or execution verification occur.
- **User Pain / Friction**:
  1. **Unrepresentative and noisy task suites**: Mining grabs whatever commits happened to land last, mixing docs-only changes, seed/content updates, lockfile churn, formatting sweeps, trivial 1-line tweaks, and multi-thousand-line release commits while clustering multiple tasks in the same recent module.
  2. **Broken or trivially passing benchmark tasks**: Commits that delete tests, edit test documentation, rename files (dropping old-file deletions), contain binary/mode-only diffs, or rely on outdated dependencies produce tasks that either pass with zero agent edits or fail even with the ground-truth patch. Furthermore, patch-application failure during benchmark execution is silently ignored.
  3. **Skewed telemetry and unfair prompts**: Including docs, plans, lockfiles, and dependency manifests in ground-truth diffs distorts diff-churn and file-relevance metrics and triggers false dependency-hallucination penalties. Dumping exact ground-truth file paths into `prompt.md` invalidates file-navigation precision, while sparse post-hoc commit subjects omit newly introduced public symbol names asserted by hidden tests.
  4. **Missed PR history and polyglot monorepo friction**: Skipping all merge commits yields zero or sparse tasks on repositories where implementation and tests land in separate commits on feature branches. Polyglot monorepos mix stacks in a single task without path scoping or per-task test commands, and re-running `mine-tasks` duplicates task IDs or overwrites curated prompts with no preview mode.
- **Impact & Urgency**: High. Benchmark accuracy and fairness depend directly on task quality. Unfiltered mined suites waste API spend on unsolvable timeouts or trivial passes and produce misleading model and harness rankings.

---

## 2. Proposed Outcome
*What does success look like when this is completed?*

- **High-Signal Code-Only Mining & Patch Integrity (Phase 1)**:
  - Distinguish executable test code, production source code, and non-code artifacts (documentation, planning docs, lockfiles, CI configs, binary assets, and dependency manifests) across mainstream language stacks so every mined task targets real production code changes paired with executable test additions.
  - Eliminate diff-extraction defects (preserving deleted paths on file renames, handling non-ASCII/quoted paths, rejecting empty/mode-only/binary test diffs, and accurately extracting affected files from patches) and guarantee that a failed verification test patch never silently yields a false pass during benchmark execution.
  - Filter out noise commits (reverts, WIP/fixup commits, pure docs/chore/style/CI commits, oversized mega-commits, and trivial sub-threshold changes) using sensible benchmark defaults that remain user-configurable.
- **Fair, Anti-Leakage & Solvable Prompts (Phase 1)**:
  - Generate clean, non-duplicative task prompts stripped of Git trailers with explicit scope guidance to prevent unnecessary churn.
  - Prevent ground-truth file leakage from inflating navigation metrics via configurable hint granularity while surfacing newly introduced public interface names/signatures required by the hidden test patch (without exposing test assertions or implementation logic) so fair solutions do not fail from naming ambiguity.
- **Representative Diversity, PR History Coverage & Polyglot Support (Phase 2)**:
  - Expand candidate discovery beyond the last 100 non-merge commits with configurable history range and support for merge-commit Pull Request workflows (where code and tests live in separate branch commits).
  - Classify mined tasks by engineering archetype (bug fix, feature, refactor) and complexity difficulty (`Easy`, `Medium`, `Hard`, aligned with report styling) and select a diversified, balanced suite across categories, difficulties, and repository modules rather than sequential recent commits on the same files.
  - Support repository path/language scoping and automatic per-task verification command generation (`test_cmd.txt`) for single-stack and polyglot monorepos.
- **Reproducible Verification & Operator Workflow (Phase 2)**:
  - Provide execution-based task validation in isolated worktrees confirming both `FAIL_TO_PASS` (base commit + test patch fails) and oracle validity (base commit + ground-truth patch + test patch passes).
  - Provide a preview/dry-run mode reporting candidate counts, rejection reasons, suite distribution, and curation warnings, along with idempotent re-mining that avoids duplicating commits or clobbering manually curated tasks.
- **Python 3.14+ Runtime Floor Alignment**:
  - Update the package Python version floor from `3.10+` to `3.14+` at the end of implementation across package metadata (`pyproject.toml`), linter/type-checker target pins, and `README.md` so declared runtime requirements match the active CI and development Python 3.14 environment.

---

## 3. Affected Users & Systems
*Who interacts with this change and which systems are touched?*

- **Target Personas / Users**: Benchmark operators, AI/SWE platform engineers, and repository maintainers bootstrapping evaluation suites from real Git repositories before running cross-model or cross-tool comparisons.
- **Affected Systems / Services**:
  - Task mining, task loading, and CLI surface (`mine-tasks`, `run` auto-mining fallback)
  - Verification sandbox and benchmark runner patch-application error handling
  - Report task catalog metadata and difficulty badge rendering
  - Package metadata (`pyproject.toml`) and automated unit/Git integration test suite and user documentation
- **Third-Party Dependencies**: None added (must remain pure Python 3.14+ standard library plus local `git` CLI).

---

## 4. Constraints & Boundaries
*What must NOT change? What constraints must be respected?*

- **Security & Privacy**: Zero hardcoded workstation paths, private repository names, or credentials in code, tests, docs, or generated task metadata. All subprocess invocations remain free of shell injection (`shell=False`).
- **Anti-Gaming & Isolation**: Hidden evaluation test patches must never be exposed in `prompt.md`, must never leak test assertions or implementation code in interface hints, and any worktree-based mining validation must leave the target repository's active branch and working tree completely untouched.
- **Performance**: Static mining without execution verification must remain fast (completing within a few seconds across 500 scanned commits on a typical repository) so interactive workflows and `make verify` remain responsive.
- **Backward Compatibility**: Existing manually authored task folders (`examples/tasks/`), existing `TaskLoader` file formats, existing `results.jsonl` records, and existing `swe-ai-bench mine-tasks --repo <DIR> --output <DIR> --max-tasks <N>` invocations must continue to work without requiring new mandatory flags. Raising the package runtime requirement to Python 3.14+ intentionally drops Python 3.10–3.13 support.
- **Out of Scope**:
  - Calling external LLMs or paid APIs to rewrite commit messages into synthetic problem statements.
  - Querying remote GitHub/GitLab APIs for PR or issue threads (mining remains 100% local and offline against the Git repository).
  - Splitting inline unit tests embedded inside production source files (such as Rust `#[cfg(test)]` modules inside `src/*.rs`).
  - Executing verification tests in parallel across multiple concurrent worktrees during mining.
  - Changing Dual-Angle scoring weights or adding external PyPI runtime dependencies.

---

## 5. Open Questions & Assumptions
*Resolved by @cc4i on 2026-12-10 prior to Stage 2a Spec:*

1. **Default prompt hint level (Resolved)**: Default to directory/subsystem-level hints in `prompt.md` so Layer 2 file-navigation precision stays meaningful while bounding scope, with CLI options to select `none` (zero hints) or `files` (exact paths).
2. **Default execution verification mode (Resolved)**: Opt-in via `--verify` / `--verify-cmd`. Static mining with patch-apply checks remains the fast default; passing `--verify` / `--verify-cmd` runs ephemeral worktree `FAIL_TO_PASS` + oracle-pass validation and emits verified `test_cmd.txt`.
3. **`meta.json` schema & difficulty evolution (Resolved)**: Grade `difficulty` as `Easy` / `Medium` / `Hard` (matching `report.html` badge styles) and emit additive provenance/taxonomy fields (`category`, `commit_sha`, `verified`, `warnings`) in `meta.json` while keeping all 6 existing report fields backward-compatible.
4. **Assumption**: Target repositories evaluated with optional execution verification have their test runtime already available locally (e.g., repository `.venv`, global interpreter, or toolchain on `PATH`), matching `swe-ai-bench run`.
5. **Assumption**: On small or low-history repositories where fewer commits satisfy quality thresholds than `--max-tasks`, returning fewer high-signal tasks is preferable to padding the suite with docs-only or invalid commits.

---

## 6. Approval & Handover
- **Product Owner Review**: [x] Approved by @cc4i on 2026-12-10
- **Ready for Stage 2a (Spec)**: `docs/specs/2026-12-10-representative-task-mining-design.md`
