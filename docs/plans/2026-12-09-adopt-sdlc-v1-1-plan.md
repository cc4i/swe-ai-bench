---
slug: adopt-sdlc-v1-1
kind: plan
status: shipped
shipped: 8ff61c6
approved_by: "@cc4i"
approved_on: 2026-12-09
parent: none
---

# Plan: Upgrade Repository to AI-Native SDLC v1.1.0

**Linked Intent**: [`2026-12-09-adopt-sdlc-v1-1-intent.md`](../intent/2026-12-09-adopt-sdlc-v1-1-intent.md)  
**Author**: Antigravity  
**Date**: 2026-12-09  

---

## 1. Scope & Strategy

- **Objective**: Upgrade `swe-ai-bench` from legacy root-layout SDLC to AI-Native SDLC v1.1.0 tidy `.sdlc/` layout on branch `chore/update-sdlc`, reconcile local evaluation exclusions and `PYTHONPATH=src` compatibility, and bring all local and CI SDLC gates green.
- **Strategy**: Run upstream `bootstrap.sh --update --name="Benchmark AI for SWE" --yes`, apply minimal local compatibility patches to `.sdlc/scripts/check_docs_chain.py` and `.sdlc/scripts/agent_surfaces.py`, merge upstream `Makefile` and `.sdlc/scripts/verify.sh` while exporting `PYTHONPATH=src:.`, and verify all gates before activating hooks.
- **Estimated Execution Groups**: 4 sequential groups (upgrade, local compatibility patches, docs/hooks verification, Stage 5 ship).

---

## 2. File Change Map

| Path | Change Type | Purpose / Description |
| :--- | :--- | :--- |
| `AGENTS.md`, `CLAUDE.md`, `.gitignore`, `.editorconfig` | Create \| Modify | Canonical single-rulebook directive, `@AGENTS.md` import, SDLC ignore rules, editor defaults |
| `.agents/`, `.claude/skills`, `.claude/agents`, `.claude/settings.json` | Create \| Modify | Unified skills catalog (11 skills), 4 canonical subagents, symlinks, and dual-harness `agent_guard.py` hooks |
| `.sdlc/` (`.sdlc/guard.json`, `surface.json`, `boundaries.json`, `bands.yaml`, `manifest.json`, `.sdlc/scripts/*`) | Create \| Modify | Tidy SDLC config and gate scripts, including local fixture compatibility and `PYTHONPATH=src` in `verify.sh` |
| `Makefile` | Modify | Merge v1.1.0 targets (`doctor`, `verify-fast`, `update-sdlc`, `clean`, `audit`, `lint`, `format`) with `PYTHONPATH=src:.` |
| `.githooks/pre-commit`, `.githooks/pre-push`, `.github/workflows/sdlc-ci.yml`, `.github/dependabot.yml` | Create \| Modify | Updated git hooks and GitHub Actions SDLC CI workflow |
| `docs/REVIEW.md`, `docs/FEATURE-MAP.md`, `docs/INDEX.md`, `docs/references/*`, `docs/templates/*`, `docs/intent/2026-12-09-adopt-sdlc-v1-1-intent.md`, `docs/plans/2026-12-09-adopt-sdlc-v1-1-plan.md` | Create \| Modify | Updated templates, references, generated index, feature map, and upgrade intent/plan artifacts |
| `evals/README.md`, `evals/eval-config.json`, `evals/run_evals.py` | Modify | Upgraded 5-case template + behavioral AI regression eval suite |
| `GEMINI.md`, `CODEX.md`, `DSH.md`, `.cursorrules`, `.cursor/`, `.github/copilot-instructions.md`, `.claude/commands/`, legacy agent config dirs, `scripts/`, `bands.yaml`, `REVIEW.md` | Delete | Retired legacy per-tool surfaces and migrated root scripts/configs |

---

## 3. Micro-Stepped Execution Groups

### Execution Group 1: Branch & Upstream SDLC Upgrade
- [x] **Step 1.1**: Create branch `chore/update-sdlc` off `main`.
- [x] **Step 1.2**: Run `bootstrap.sh --update --name="Benchmark AI for SWE" --yes` to migrate legacy layout to `.sdlc/` and consolidate `.agents/` surfaces.

### Execution Group 2: Local Gate Exclusions & Python `PYTHONPATH=src` Merge
- [x] **Step 2.1**: Patch `.sdlc/scripts/check_docs_chain.py` (`_CITATION_SKIP`) to skip local benchmark fixture paths.
- [x] **Step 2.2**: Patch `.sdlc/scripts/agent_surfaces.py` (`TOKEN_SCAN_ALLOWLIST`, `TOKEN_SCAN_ALLOWLIST_PREFIXES`) for local fixture and CLI compatibility.
- [x] **Step 2.3**: Merge upstream `Makefile` and `.sdlc/scripts/verify.sh` while exporting `PYTHONPATH=src:.` and pruning local eval directories from `py_compile`.
- [x] **Step 2.4**: Set `block_self_promotion: false` in `.sdlc/guard.json` and update `AGENTS.md` Rule 2 so explicit chat replies (`yes`/`approved`) authorize agent plan/spec promotion without manual file edits.

### Execution Group 3: Hooks, Feature Map, Index & Full Verification
- [x] **Step 3.1**: Activate `.githooks` via `make install-hooks`.
- [x] **Step 3.2**: Update `docs/FEATURE-MAP.md` (created and stamped against `a4e3e29` during upgrade) and regenerate `docs/INDEX.md` via `python3 .sdlc/scripts/generate_docs_index.py`.
- [x] **Step 3.3**: Run `make doctor`, `make verify`, `make verify-fast`, `make eval`, `make audit`, `make check-bands`, and Stop gate check; confirm zero failures.

### Execution Group 4: Ship (Stage 5, `pr-review` only)
- [x] **Ship**: `pr-review` ticks this box and, in the same edit, sets `status: shipped` and `shipped: <sha>` (the implementation commit) on the feature branch before the merge. The engineer never ticks it.

---

## 4. Risk Matrix & Mitigations

| Risk | Severity | Mitigation Strategy |
| :--- | :--- | :--- |
| Future `make update-sdlc` flags patched `.sdlc/scripts/` as modified | Low | Backups remain under `.sdlc/.backup/`; re-apply 3 small diffs or remove once upstream adds config exclusions |
| New `agent_guard.py` hooks block ad-hoc edits to `src/` without plans | Medium | Expected SDLC governance; follow intent/spec/plan chain or tune `.sdlc/guard.json` |
| GitHub Actions CI runs `check_docs_chain.py --require-plan-for-code` on PR | Medium | Approve this plan (`status: approved` + `approved_by`/`approved_on`) before committing and opening PR |

---

## 5. Proof of Correctness & Harness

- [x] **Command**: `make verify` exits code 0 (all SDLC gates + `12/12` unit/e2e tests pass).
- [x] **Diagnostics**: `make doctor ARGS="--json"` reports `ok: true` (`7 pass, 0 warn, 0 fail`).
- [x] **Evals & Fast Loop**: `make eval` (`5/5` pass) and `make verify-fast` exit code 0.
- [x] **Zero Anti-Shortcuts**: No `TODO`, `FIXME`, or weakened tests.
