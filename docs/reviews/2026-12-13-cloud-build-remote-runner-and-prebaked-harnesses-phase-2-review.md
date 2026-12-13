---
slug: cloud-build-remote-runner-and-prebaked-harnesses
kind: report
status: final
---

# PR Review Audit Report

**Pull Request**: Branch `feat/leaderboard-suites-and-pages-site` (Phase 2 -> `main`)  
**Linked Plan**: [`2026-12-13-cloud-build-remote-runner-and-prebaked-harnesses-phase-2-plan.md`](../plans/2026-12-13-cloud-build-remote-runner-and-prebaked-harnesses-phase-2-plan.md) (`shipped: 23e5407`)  
**Reviewer**: Fresh-context Stage 4 `verifier` + Stage 5 Stateless Goldfish `adversarial-review`  
**Date**: 2026-12-13  
**Verdict**: PASS

---

## 1. Summary of Changes

- **Files Modified**: `84` files changed (`+6388 / -79` lines) across `benchmarks/` (`suites.json`, `suites/{python,go}/`, `leaderboard-matrix.json`, `litellm-models.yaml`), `.github/workflows/{leaderboard-bench,pages,prebake-images}.yml`, `docker/{Dockerfile.claude,entrypoint.sh,litellm-models.default.yaml}`, `src/swe_ai_bench/{__init__,cli,cloud_worker,refiner,runner,sandbox,site,telemetry}.py`, `release-please-config.json`, documentation, and 8 unit/contract test suites including `tests/test_leaderboard_and_site_v18.py`.
- **Key Capabilities Added**:
  - **Pinned Multi-Repo Python & Go Suites (`benchmarks/suites.json`, `benchmarks/suites/{python,go}/`)**: Pinned 4 verified, difficulty-balanced tasks from `cc4i/swe-ai-bench` (Python) and 4 verified tasks from `cc4i/kais` (Go), with all Python tasks refined to `prompt_quality: "ready"` via `swe-ai-bench refine-tasks` and enforced by contract tests.
  - **Dual-Harness LiteLLM + Vertex AI ADC Matrix (`benchmarks/leaderboard-matrix.json`, `benchmarks/litellm-models.yaml`, `docker/Dockerfile.claude`)**: Pairs `agy` (native keyless ADC) against `claude-code` (loopback LiteLLM `127.0.0.1:4000` + `google-auth` + explicit `CLAUDE_CODE_EFFORT_LEVEL`) across `gemini-4-neon-medium`, `gemini-4-neon-high`, and `opus-5.5-high`.
  - **CSP-Strict Pure-Stdlib Static Leaderboard Builder (`src/swe_ai_bench/site.py`, `src/swe_ai_bench/cli.py`)**: `swe-ai-bench site build` emits zero-CDN, `'unsafe-inline'`-free static HTML/CSS/JS with DOM-safe `textContent`/`createElement` rendering, `bootstrap.js` XSS escaping, light/dark Modern Web Guidance tokens, 6-series color-and-shape Frontier & Trends SVGs, `<dialog closedby="any">`, and Quickstart tabs.
  - **Automated Image-to-Leaderboard-to-Pages Workflows & Release-PR CI Fix (`.github/workflows/{prebake-images,leaderboard-bench,pages}.yml`, `src/swe_ai_bench/__init__.py`, `release-please-config.json`)**: Chained image prebake -> async `cloud leaderboard-run` -> `repository_dispatch` (`leaderboard-ready` with strict `sweep_id` regex guard) -> GitHub Pages deploy, plus dynamic `__version__` resolution keeping automated `release-please` PRs outside `code_prefixes`.
  - **Step 4.4 Post-Drill Hardening & LiteLLM Optimizations 1–3**: Scoped `CODEX_HOME` exclusively to `codex` shards, stripped harness vars during verification, prepended `<worktree>/src` and `<worktree>` into `WorktreeSandbox.agent_env()` `PYTHONPATH`, unlinked incidental untracked `uv.lock`, enabled `--refine` default ON in `mine-tasks`, deduplicated split-frame Claude `message.id` turns + bypassed `costBasis="unknown"` non-Anthropic totals via `MODEL_FULL_PRICING_PER_1M`, and ran single-worker loopback LiteLLM with spend-logging/telemetry/auto-updater disabled.
- **Verification Status**:
  - `make verify` PASS (`231/231` tests OK, docs chain, index, `AGENTS.md`, boundaries, feature map, TODO gate clean).
  - `make eval` PASS (`5/5` AI regression evals passing).
  - `check_docs_chain.py --require-plan-for-code --base main` and `agent_surfaces.py check` exit `0`.
  - Stage 4 Delta Verifier (`VERDICT: PASS`, `53` targeted tests OK, `0` leaked GCP/path/token matches across `228` files).
  - Live Cloud Build Leaderboard & Website Drill `drill_20261213_133512_opt13`: `12/12` shards (`100.0%` pass) across Python & Go, `0` `site-packages` hits, `0` test/`uv.lock` churn, `node --check` OK, `SITE LEAKS: NONE`.

---

## 2. Findings by Severity Tier

### 🚨 Tier 1: Blocker (0 found)
*None.*

### ⚠️ Tier 2: Important (0 found)
*None.*

### 💡 Tier 3: Nit / Suggestions (2 found)
- `src/swe_ai_bench/site.py:1339,1355` (`PROPOSE FIX` / optional follow-up): Scatter plot `<g class="chart-point">` elements have `tabindex="0"` and a `click` listener, whereas table rows also handle `Enter`/`Space` `keydown` events; adding `keydown` parity on scatter points enables keyboard dialog opening.
- `src/swe_ai_bench/site.py:1699,1707-1712` (`DECLINE` / non-blocking): `mkdir(parents=True, exist_ok=True)` on `output_dir / "assets"` and `output_dir / "data" / "snapshots"` assumes trusted parent directories after verifying `output_dir` itself is not a symlink (`./_site` in CI is clean).

---

## 3. Plan & Spec Fidelity Matrix

| Task from the plan | Status | Evidence (file:line) |
| :--- | :--- | :--- |
| Group 1: Pinned Python/Go suites (`suites.json`, `suites/{python,go}/`) | Verified | `benchmarks/suites.json`, `benchmarks/suites/{python,go}/`, `tests/test_leaderboard_and_site_v18.py:32-119` |
| Group 1: Dual-harness `leaderboard-matrix.json` & `litellm-models.yaml` + `google-auth` | Verified | `benchmarks/leaderboard-matrix.json:1-53`, `benchmarks/litellm-models.yaml:1-36`, `docker/Dockerfile.claude:15`, `tests/test_leaderboard_and_site_v18.py:121-225` |
| Group 2: Pure-stdlib CSP-strict static site builder (`site.py`, `cli.py`) | Verified | `src/swe_ai_bench/site.py`, `src/swe_ai_bench/cli.py:916-924,1541-1561`, `tests/test_leaderboard_and_site_v18.py:227-487` |
| Group 3: `prebake-images.yml`, `leaderboard-bench.yml`, `pages.yml` & release-PR CI fix | Verified | `.github/workflows/{prebake-images,leaderboard-bench,pages}.yml`, `src/swe_ai_bench/__init__.py`, `release-please-config.json`, `tests/test_release_and_prebake_v18.py` |
| Group 4: Docs, full verification, Step 4.4 hardening & live drill (`drill_20261213_133512_opt13`) | Verified | `docker/entrypoint.sh`, `src/swe_ai_bench/{sandbox,runner,telemetry,refiner,cli,cloud_worker}.py`, `docs/plans/2026-12-13-cloud-build-remote-runner-and-prebaked-harnesses-phase-2-plan.md:201-235` |

---

## 4. Anti-Shortcut Scan
- [x] Zero leftover `TODO` or `FIXME` comments in changed code.
- [x] Zero skipped or gutted tests (`231` tests ran and passed locally; `182` tests across targeted modules + `5` AI evals re-verified during Stage 5).
- [x] Zero fake / stubbed implementations in non-test directories.

---

## 5. Decision & Release Gate
- **AI Review Verdict**: PASS on 2026-12-13
- **Human Code Owner Sign-off**: [x] Approved by @cc4i
