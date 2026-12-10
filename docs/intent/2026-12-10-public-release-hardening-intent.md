---
slug: public-release-hardening
kind: intent
status: accepted
---

# Intent: Public Release Hardening & Table-Driven Documentation

**Author**: @cc4i  
**Date**: 2026-12-10  
**Target Milestone**: v1.0.0 Public Open-Source Release  

---

## 1. Problem Statement
*Describe the pain point or opportunity in plain terms. What cannot be done today? Who is affected?*

- **Current State**: `swe-ai-bench` is currently in a private repository containing non-public benchmark fixtures, raw execution logs, project-specific task catalog entries and directory assumptions, non-public CLI adapter/model references, local workstation `file://` links, and non-public git author history. Additionally, the repository lacks a `LICENSE` file and `pyproject.toml`, and `README.md` relies heavily on prose rather than clear reference tables and multi-repo guides.
- **User Pain / Friction**:
  1. **Public Release Blocker**: Switching the repository to public today would expose private benchmark fixtures, execution logs, corporate commit emails, and non-public tool/model identifiers.
  2. **Multi-Repository Friction**: Project-specific `PYTHONPATH` and lockfile assumptions, a git log invocation typo in the task miner, and a hardcoded ROI badge string in the report generator confuse or break runs against external repositories.
  3. **Onboarding Friction**: External users lack a table-driven metrics reference (including `diff_churn_score` and Dual-Angle scoring weights), clear task-definition schemas, and instructions for testing across different repositories and language stacks.
- **Impact & Urgency**: Preparing a clean, self-contained, well-documented public baseline is required before toggling repository visibility to public.

---

## 2. Proposed Outcome
*What does success look like when this is completed?*

- **Clean Public Git Baseline**: Establish a clean 2-commit orphan `main` baseline authored with the GitHub noreply identity (`CC <46365490+cc4i@users.noreply.github.com>`), purging private benchmark history and retiring stale remote branches (with remote force-push and branch deletion gated on explicit human confirmation).
- **Confidentiality & Adapter Sanitization**: Remove the non-public CLI adapter, project-specific task catalog, and non-public model identifiers; retain `AntigravityAdapter` (`antigravity`/`agy`), `ClaudeCodeAdapter` (`claude-code`/`claude`), and `CommandTemplateAdapter` with verified Dec 2026 official API model keys (`claude-opus-5-5`, `claude-opus-5.5`, `claude-sonnet-5-5`, `claude-sonnet-5.5`, `claude-haiku-5-5`, `claude-haiku-5.5`, `claude-opus-4-6`, `claude-sonnet-4-6`, `claude-opus`, `claude-sonnet`, `claude-haiku`, `gemini-4-carbon`, `gemini-4-neon`, `gemini-4-hydrogen`, `gemini-3.8-flash`, `gemini-3.5-flash-lite`, `gemini-3.1-pro`, `gemini-pro`, `gemini-flash`, `gpt-5.4`, `gpt-5.2-pro`, `gpt-5.2`, `gpt-5`, `gpt-4.1`, `default`) and an environment-configurable brain directory (`ANTIGRAVITY_BRAIN_DIR`).
- **Private Eval Exclusion & Synthetic Examples**: Add both `.eval/` and `.evals/` to `.gitignore`, untrack `.evals/` from git (`git rm -r --cached .evals/`) while keeping local disk files untouched and never committed, and provide a minimal sanitized `examples/` directory (`examples/matrix.example.json` and a synthetic sample task under `examples/tasks/TASK-001-fix-discount-rounding/`).
- **Open-Source Packaging & Bug Fixes**: Add an MIT `LICENSE`, add a zero-dependency `pyproject.toml` (`requires-python = ">=3.10"`, `swe-ai-bench` console script), fix the `miner.py` git log spacing bug (`" log"` to `"log"`), replace the hardcoded CPRT/Pass ROI badge in `report.py` with dynamic lowest-CPRT computation, and remove project-specific `PYTHONPATH` and lockfile assumptions in `runner.py` and `sandbox.py`.
- **Sanitized Docs & Table-Driven README**: Sanitize historical `docs/` (`@cc4i` handle, relative links, removal of personal share URLs, public model names) and rewrite `README.md` with clear metric tables, Dual-Angle scoring tables, `diff_churn_score` explanation, task-definition schemas, and multi-repository/multi-stack testing instructions.

---

## 3. Affected Users & Systems
*Who interacts with this change and which systems are touched?*

- **Target Personas / Users**: Open-source software engineers, AI platform teams, and benchmark maintainers evaluating coding agents on arbitrary Git repositories.
- **Affected Systems / Services**:
  - `src/swe_ai_bench/` (`adapters.py`, `cli.py`, `miner.py`, `report.py`, `runner.py`, `sandbox.py`, `telemetry.py`)
  - `tests/` (`test_models_and_telemetry.py`, `test_runner_and_report.py`, `test_sandbox_and_miner.py`)
  - `README.md`, `LICENSE`, `pyproject.toml`, `.gitignore`, `examples/`, `docs/`
  - Local git history and remote branch state (final Stage 5 cleanup)
- **Third-Party Dependencies**: None added (`swe-ai-bench` remains pure Python 3.10+ standard library).

---

## 4. Constraints & Boundaries
*What must NOT change? What constraints must be respected?*

- **Security & Privacy**: Zero API keys, corporate emails, local workstation home paths, private repository artifacts, or non-public tool/model codenames in tracked files or public git history. Both `.eval/` and `.evals/` must stay ignored and untracked (`git rm -r --cached` only, never deleting local disk directories).
- **Performance & Simplicity**: Zero external runtime dependencies; `make verify` and `make eval` remain fast and offline-capable.
- **SDLC Integrity**: Follow the repository `intent -> spec -> plan` workflow on a feature branch; preserve `Snapshot-Patch-Verify` anti-gaming guarantees (`test_patch.diff` applied only after agent exit and diff capture).
- **Out of Scope**: Force-pushing rewritten git history or deleting remote branches without explicit human confirmation; modifying managed `.sdlc/` starter scripts except where required for public cleanliness; adding third-party PyPI dependencies.

---

## 5. Open Questions & Assumptions
*What unknowns need resolution before or during technical design?*

1. A single-commit orphan squash creates a circular SHA dependency for `shipped: <sha>` and `Verified against <sha>` reachability checks; Stage 2a design must specify a clean 2-commit baseline strategy (`C1` release commit + `C2` stamp commit) that passes all SDLC gates cleanly.
2. Adding `pyproject.toml` activates optional Ruff and mypy checks in `.sdlc/scripts/verify.sh` and Python version consistency checks in `check_agents_md.py`; these must stay aligned (`>=3.10`, `py310`, `3.10`).

---

## 6. Approval & Handover
- **Product Owner Review**: [x] Accepted by @cc4i on 2026-12-10
- **Ready for Stage 2a (Spec)**: `docs/specs/2026-12-10-public-release-hardening-design.md`
