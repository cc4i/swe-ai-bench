---
slug: adopt-sdlc-v1-1
kind: intent
status: accepted
---

# Intent: Upgrade Repository to AI-Native SDLC v1.1.0

**Author**: @cc4i  
**Date**: 2026-12-09  
**Target Milestone**: SDLC Maintenance (`chore/update-sdlc`)  

---

## 1. Problem Statement

- **Current State**: `swe-ai-bench` was initialized on the legacy root-layout AI-Native SDLC template (`GEMINI.md`, `CODEX.md`, `.cursorrules`, `.claude/commands/`, root `scripts/`, `bands.yaml`, `REVIEW.md`) without `.sdlc/manifest.json`, dual-harness `agent_guard.py` hooks, `sdlc_doctor.py`, or GitHub Actions CI.
- **User Pain / Friction**: Legacy per-tool rule files drift across coding agents, verification lacks strict docs-chain/surface/boundary/TODO gates, and `make update-sdlc` is unavailable for safe future upgrades.
- **Impact & Urgency**: Upgrading to AI-Native SDLC v1.1.0 aligns `swe-ai-bench` with the unified `.agents/` + `.sdlc/` layout, adds automated verification and CI, and keeps existing benchmark fixtures and zero-dependency stdlib tests green.

---

## 2. Proposed Outcome

- Repository migrated via `bootstrap.sh --update --name="Benchmark AI for SWE"` to tidy `.sdlc/` layout and unified `.agents/` surfaces (Antigravity + Claude Code).
- Local evaluation fixtures and the brain path help string in `src/swe_ai_bench/cli.py` excluded cleanly from `check_docs_chain.py` citation scans and `agent_surfaces.py` legacy-token scans.
- `Makefile` and `.sdlc/scripts/verify.sh` updated with v1.1.0 targets (`doctor`, `verify-fast`, `update-sdlc`, `clean`) while preserving `PYTHONPATH=src` so all 12 unit/e2e tests pass with zero external dependencies.
- Git hooks activated (`core.hooksPath=.githooks`), GitHub Actions `.github/workflows/sdlc-ci.yml` added, and `make doctor`, `make verify`, `make verify-fast`, `make eval`, and `make audit` all exit 0.

---

## 3. Affected Users & Systems

- **Target Personas / Users**: Maintainers and AI coding agents (Antigravity, Claude Code) working in `swe-ai-bench`.
- **Affected Systems / Services**: SDLC tooling (`.sdlc/`, `.agents/`, `.claude/`, `.githooks/`, `.github/workflows/sdlc-ci.yml`, `Makefile`, `AGENTS.md`, `CLAUDE.md`, `evals/`, `docs/`).
- **Third-Party Dependencies**: None added (`swe-ai-bench` remains pure Python 3 stdlib).

---

## 4. Constraints & Boundaries

- **Security & Privacy**: No workstation home paths in new/modified `docs/` or agent config files.
- **Performance**: `make verify` and `make eval` remain fast and offline-capable.
- **Backward Compatibility**: Historical numbered artifacts (`000`–`002`) remain grandfathered (`legacy_max_number: 2`); local evaluation tasks/results and `src/swe_ai_bench/` runtime behavior remain unchanged.
- **Out of Scope**: Modifying `src/swe_ai_bench/` product logic, adding `pyproject.toml` or third-party dependencies, or editing the upstream starter repository.

---

## 5. Open Questions & Assumptions

1. Local patches to `.sdlc/scripts/check_docs_chain.py`, `.sdlc/scripts/agent_surfaces.py`, and `.sdlc/scripts/verify.sh` will be flagged as `WARN+SKIP (modified)` on future `make update-sdlc` runs until upstream supports configurable ignore prefixes and `PYTHONPATH` hooks.

---

## 6. Approval & Handover
- **Product Owner Review**: [x] Accepted by @cc4i on 2026-12-09
- **Linked Plan (no new feature spec required)**: `docs/plans/2026-12-09-adopt-sdlc-v1-1-plan.md`
