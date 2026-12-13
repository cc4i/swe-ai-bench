---
slug: cloud-build-remote-runner-and-prebaked-harnesses
kind: plan
status: shipped
shipped: 23e5407
parent: docs/specs/2026-12-13-cloud-build-remote-runner-and-prebaked-harnesses-design.md
approved_by: "@cc4i"
approved_on: "2026-12-13"
---

# Plan: Phase 2 — Pinned Python/Go Suites, LiteLLM Dual-Harness Leaderboard, Static Site & GitHub Pages (`v1.8.0`)

**Linked Spec**: [`2026-12-13-cloud-build-remote-runner-and-prebaked-harnesses-design.md`](../specs/2026-12-13-cloud-build-remote-runner-and-prebaked-harnesses-design.md)  
**Predecessor Plan (Shipped Phase 1)**: [`2026-12-13-cloud-build-remote-runner-and-prebaked-harnesses-phase-1-plan.md`](2026-12-13-cloud-build-remote-runner-and-prebaked-harnesses-phase-1-plan.md) (`shipped: a8aac81`, PR #7 `f608b20`)  
**Author**: `@cc4i` (with Plan Author)  
**Date**: `2026-12-13`

---

## 1. Scope & Strategy

- **Objective**: Complete Phase 2 of `v1.8.0` (Spec Story 5, §3.3.C, §3.4.A.3, §3.4.A.5):
  1. Pin two public OSS fair-scoped suites under `benchmarks/suites.json`: `cc4i/swe-ai-bench` (`benchmarks/suites/python/`, 4 verified balanced tasks) and `cc4i/kais` (`benchmarks/suites/go/`, 4 verified balanced tasks from `bench-tasks/kais-v17/`).
  2. Configure `benchmarks/litellm-models.yaml` (keyless Vertex AI ADC `vertex_ai/` routing via `os.environ/VERTEXAI_PROJECT` and `os.environ/VERTEXAI_LOCATION`, supported by `google-auth` inside `/opt/litellm-venv` in `docker/Dockerfile.claude`) and 6-config `benchmarks/leaderboard-matrix.json` comparing `agy` (native keyless/auth-bundle) against `claude` (`claude-code` via loopback LiteLLM `127.0.0.1:4000`) across `gemini-4-neon-medium`, `gemini-4-neon-high`, and `opus-5.5-high`.
  3. Implement pure-stdlib static site generator `src/swe_ai_bench/site.py` and `swe-ai-bench site build --snapshots-dir <DIR> --output-dir <DIR> [--title <STR>]` in `src/swe_ai_bench/cli.py`, rendering a minimal light/dark Modern Web Guidance site (`color-scheme: light dark`, `prefers-color-scheme` + `light-dark()`, `<dialog closedby="any">` + Safari backdrop click fallback, strict external-asset CSP without `'unsafe-inline'`, zero CDN requests, zero `innerHTML` snapshot interpolation, `data/index.json` + `data/snapshots/*.json` + XSS-escaped `data/bootstrap.js` for direct `file://` local preview).
  4. Wire `.github/workflows/leaderboard-bench.yml` (triggered from `prebake-images.yml` `trigger-leaderboard` job when `claude_changed || agy_changed || release_promoted`, push to `main` touching `benchmarks/leaderboard-matrix.json` or `benchmarks/litellm-models.yaml`, or `workflow_dispatch`; async `swe-ai-bench cloud leaderboard-run`), update `.github/workflows/prebake-images.yml`, and add `.github/workflows/pages.yml` (`repository_dispatch: types: [leaderboard-ready]` with strict `^[a-z0-9_-]{8,64}$` `sweep_id` guard + `workflow_dispatch`, `secrets.GCP_*`-only WIF GCS fetch, `swe-ai-bench site build`, `actions/upload-pages-artifact@v3`, `actions/deploy-pages@v4`).
  5. Execute a mandatory Live End-to-End Cloud Build Sweep & Local Website Preview Drill across `cc4i/swe-ai-bench` (Python) and `cc4i/kais` (Go) producing real `LeaderboardSnapshot` JSON in GCS and rendering the live site locally via `swe-ai-bench site build` before Stage 5 PR merge.
  6. Fix release-PR CI compatibility so automated `release-please` PRs (`chore(main): release 1.8.0`) pass `SDLC CI` and `verify-release` cleanly (dynamic `__version__` resolution in `src/swe_ai_bench/__init__.py`, removing `src/swe_ai_bench/__init__.py` from `release-please-config.json` `extra-files` so release PRs touch zero `code_prefixes` paths, updating `tests/test_release_and_prebake_v18.py` to remove hardcoded `"1.7.0"` assertions, and pushing baseline tag `v1.7.0` at `f30e1b1` on ship so `"changelog-type": "github"` resolves `previous_tag_name`).
- **Strategy**: Strict behavioral TDD (`Red -> Green -> Refactor/Verify`, ending every code group with `make verify`) across 3 implementation groups, 1 documentation/verification/live-drill group, and Group 5 (`Ship`, Stage 5 `pr-review` only). Retain `dependencies = []` in `pyproject.toml`, `requires-python = ">=3.14"`, and zero private GCP identifiers anywhere in the repository.
- **Estimated Execution Groups**: 3 TDD build groups + Group 4 (Docs, Full Verification & Live End-to-End Leaderboard Website Drill) + Group 5 (`Ship`).

### Affected Callers & Blast Radius

Verified directly across `src/swe_ai_bench/`, `.github/workflows/`, and `docker/`:

- `docker/Dockerfile.claude`: `/opt/litellm-venv/bin/pip install --no-cache-dir "litellm[proxy]"` at line `15` adds `google-auth` inside the isolated container venv so LiteLLM `vertex_ai/` routes authenticate cleanly via GCE Metadata ADC without altering `pyproject.toml` `dependencies = []`.
- `src/swe_ai_bench/cloud_worker.py`: `_hydrate_pre_agent_caches()` / LiteLLM supervision (`lines 706–744`) already reads `ShardManifest.litellm_config_rel` and starts `/opt/litellm-venv/bin/litellm --host 127.0.0.1 --port 4000`; `benchmarks/litellm-models.yaml` plugs directly into that contract with zero worker code changes.
- `src/swe_ai_bench/cloud.py` & `src/swe_ai_bench/cloud_finalizer.py`: `cloud_leaderboard_run()` (`lines 2464–2766`) consumes `benchmarks/suites.json`, `benchmarks/leaderboard-matrix.json`, and `benchmarks/litellm-models.yaml` directly; `run_finalizer()` emits `LeaderboardSnapshot` JSON consumed by `src/swe_ai_bench/site.py`.
- `src/swe_ai_bench/cli.py`: `build_parser()` (`line 873`) adds subparser group `site` -> `build`; `main()` (`line 1447`) dispatches `args.subcommand == "site"`. No existing subcommands or exit codes change.
- `.github/workflows/prebake-images.yml`: top-level `permissions: {}` requires the new `trigger-leaderboard` job (`needs: prebake`) to declare explicit `permissions: { contents: read, id-token: write }` alongside `secrets: inherit`, matching `.github/workflows/release.yml` while leaving existing `prebake` job outputs unchanged.
- `src/swe_ai_bench/__init__.py`, `release-please-config.json`, & `tests/test_release_and_prebake_v18.py`: existing callers (`src/swe_ai_bench/cli.py:13`, `src/swe_ai_bench/cloud.py:27`) continue importing `from swe_ai_bench import __version__` unchanged; removing `src/swe_ai_bench/__init__.py` from `release-please-config.json` `extra-files` means release PRs edit only `pyproject.toml`, `.release-please-manifest.json`, and `CHANGELOG.md` (zero `code_prefixes` paths), keeping `sdlc-ci.yml` `--require-plan-for-code` strict without bypasses.

---

## 2. File Change Map (`Create | Modify | Delete`)

| Path | Change Type | Purpose / Description |
| :--- | :--- | :--- |
| `benchmarks/suites/go/TASK-001-358710a/{base_commit.txt,prompt.md,test_patch.diff,ground_truth.diff,meta.json,test_cmd.txt}` | Create | Pinned `cc4i/kais` Medium Go task (`base_commit` `1e54775a9d6efb3cb533562659a12efac69a12a6`, `verified: true`) |
| `benchmarks/suites/go/TASK-002-2b5d9b8/{base_commit.txt,prompt.md,prompt.raw.md,test_patch.diff,ground_truth.diff,meta.json,test_cmd.txt}` | Create | Pinned `cc4i/kais` Medium Go task (`base_commit` `3752ccbb37b5ee5ab30c08fe0ed6f33fed85216f`, `verified: true`) |
| `benchmarks/suites/go/TASK-003-6b1bbe0/{base_commit.txt,prompt.md,test_patch.diff,ground_truth.diff,meta.json,test_cmd.txt}` | Create | Pinned `cc4i/kais` Hard Go task (`base_commit` `15357a0af0eb17ef6f594bba9f7e23afb6402926`, `verified: true`) |
| `benchmarks/suites/go/TASK-004-c45df16-s1/{base_commit.txt,prompt.md,test_patch.diff,ground_truth.diff,meta.json,test_cmd.txt}` | Create | Pinned `cc4i/kais` Easy sliced Go task (`base_commit` `49d4b316e00f8f5e4aba8922d82f40a73beae1e7`, `verified: true`) |
| `benchmarks/suites/python/TASK-001-190cc69/{base_commit.txt,prompt.md,test_patch.diff,ground_truth.diff,meta.json,test_cmd.txt}` | Create | Pinned `cc4i/swe-ai-bench` Easy Python task (`commit` `190cc69`, `verified: true`, zero `LEGACY_TOKENS`) |
| `benchmarks/suites/python/TASK-002-dcb7fd3/{base_commit.txt,prompt.md,test_patch.diff,ground_truth.diff,meta.json,test_cmd.txt}` | Create | Pinned `cc4i/swe-ai-bench` Easy Python task (`commit` `dcb7fd3`, `verified: true`, zero `LEGACY_TOKENS`) |
| `benchmarks/suites/python/TASK-003-d27c32a/{base_commit.txt,prompt.md,test_patch.diff,ground_truth.diff,meta.json,test_cmd.txt}` | Create | Pinned `cc4i/swe-ai-bench` Medium Python task (`commit` `d27c32a`, `verified: true`, zero `LEGACY_TOKENS`) |
| `benchmarks/suites/python/TASK-004-a3890de/{base_commit.txt,prompt.md,test_patch.diff,ground_truth.diff,meta.json,test_cmd.txt}` | Create | Pinned `cc4i/swe-ai-bench` Hard Python task (`commit` `a3890de`, `verified: true`, zero `LEGACY_TOKENS`) |
| `benchmarks/suites.json` | Create | Multi-suite manifest pinning `python` (`https://github.com/cc4i/swe-ai-bench.git`, `tasks_dir: "suites/python"`, fallback `test_cmd: ["python3", "-m", "unittest", "discover", "-s", "tests", "-v"]`) and `go` (`https://github.com/cc4i/kais.git`, `tasks_dir: "suites/go"`, fallback `test_cmd: ["go", "test", "-v", "-count=1", "./internal/...", "./kaiscore/..."]`) |
| `benchmarks/litellm-models.yaml` | Create | Vertex AI ADC LiteLLM `model_list` YAML mapping `gemini-4-neon-medium`, `gemini-4-neon-high`, and `opus-5.5-high` strictly via `os.environ/VERTEXAI_PROJECT` and `os.environ/VERTEXAI_LOCATION` (`vertex_ai/gemini-4-neon` + `reasoning_effort`, and `vertex_ai/claude-opus-5-5`) |
| `benchmarks/leaderboard-matrix.json` | Create | 6-entry native-adapter matrix (`agy` vs `claude-code` via loopback LiteLLM across `gemini-4-neon-medium`, `gemini-4-neon-high`, `opus-5.5-high`) omitting `argv`/`command_template` so `create_adapter()` selects native `AntigravityAdapter` and `ClaudeCodeAdapter` |
| `docker/Dockerfile.claude` | Modify | Install `google-auth` alongside `"litellm[proxy]"` in `/opt/litellm-venv` so Vertex AI ADC works out-of-the-box without static keys |
| `src/swe_ai_bench/site.py` | Create | Pure-stdlib `LeaderboardSnapshot` validator & static GitHub Pages builder (`SiteBuildError`, `SiteBuildResult`, `build_site()`) emitting `index.html`, `assets/site.css`, `assets/site.js`, `data/index.json`, `data/snapshots/<sweep_id>.json`, and safe `data/bootstrap.js` |
| `src/swe_ai_bench/cli.py` | Modify | Add `swe-ai-bench site build --snapshots-dir <DIR> --output-dir <DIR> [--title <STR>]` subcommand with fail-closed validation (exit `2` on invalid inputs/snapshots, `1` on I/O errors, `0` on build success) |
| `.github/workflows/leaderboard-bench.yml` | Create | Async multi-suite Cloud Build kickoff workflow (`workflow_call`, push on `benchmarks/{leaderboard-matrix.json,litellm-models.yaml}`, `workflow_dispatch`; `secrets.GCP_*` only, zero spend cap) |
| `.github/workflows/prebake-images.yml` | Modify | Append `trigger-leaderboard` job calling `./.github/workflows/leaderboard-bench.yml` with `secrets: inherit` when `claude_changed == 'true' \|\| agy_changed == 'true' \|\| release_promoted == 'true'` |
| `.github/workflows/pages.yml` | Create | GitHub Pages pipeline on `repository_dispatch: types: [leaderboard-ready]` + `workflow_dispatch`: validates `sweep_id` regex `^[a-z0-9_-]{8,64}$`, authenticates via `secrets.GCP_*` WIF, downloads `gs://$GCP_BUCKET/leaderboard/snapshots/*.json`, runs `swe-ai-bench site build`, uploads & deploys artifact via `actions/upload-pages-artifact@v3` + `actions/deploy-pages@v4` |
| `tests/test_leaderboard_and_site_v18.py` | Create | Unit & contract tests for pinned Python/Go suites (no future commits, no `LEGACY_TOKENS`, zero home paths), `litellm-models.yaml` & `leaderboard-matrix.json` schemas, `site.py` + `site build` CLI (CSP, DOM textContent XSS safety, symlink rejection, defensive `scrub_harness_image`, `file://` bootstrap, single & multi-snapshot trends), and `leaderboard-bench.yml` / `prebake-images.yml` / `pages.yml` workflow security gates |
| `src/swe_ai_bench/__init__.py` | Modify | Resolve `__version__` dynamically from checkout `pyproject.toml` (`tomllib`) with `importlib.metadata.version("swe-ai-bench")` fallback for installed wheels so `release-please` never edits `src/` |
| `release-please-config.json` | Modify | Remove `extra-files` (`src/swe_ai_bench/__init__.py`) from root and `packages["."]` so automated release PRs touch zero `code_prefixes` paths |
| `tests/test_release_and_prebake_v18.py` | Modify | Replace hardcoded `"1.7.0"` checks in `test_version_and_release_please_config_sync` with semver + cross-file sync (`pyproject.toml` == `.release-please-manifest.json` == `swe_ai_bench.__version__`), assert `src/swe_ai_bench/__init__.py` is absent from `extra-files`, and add a wheel fallback test for `importlib.metadata.version` |
| `docs/FEATURE-MAP.md` | Modify | Document `swe-ai-bench site build`, pinned Python/Go leaderboard suites, and `leaderboard-bench.yml` / `pages.yml` |
| `README.md` | Modify | Document leaderboard suites, LiteLLM dual-harness matrix, `swe-ai-bench site build`, and GitHub Pages automation |
| `docs/plans/00-ROADMAP.md` | Modify | Reference Phase 2 plan alongside Phase 1 for `v1.8.0` |
| `docs/INDEX.md` | Modify | Regenerated strictly via `python3 .sdlc/scripts/generate_docs_index.py` |

### Zero-Decision Settled Specifications

1. **Pinned Benchmark Suites (`benchmarks/suites.json` & `benchmarks/suites/{python,go}/`)**:
   - **Python (`cc4i/swe-ai-bench`)**: Mine commits `190cc69`, `dcb7fd3`, `d27c32a`, `a3890de` using `GitTaskMiner` with `--verify --auto-test-cmd` (all 4 verified to contain zero `LEGACY_TOKENS` and zero home-path literals) so each task retains its targeted `test_cmd.txt` (`python3 -m unittest ...`) and `meta.json` `"verified": true` oracle status, with `benchmarks/suites.json` `test_cmd: ["python3", "-m", "unittest", "discover", "-s", "tests", "-v"]` as suite-level fallback (`runner.py:245` prefers `task.test_cmd` when present). If any of those 4 commits fails oracle verification, substitute strictly from clean `main` history without `LEGACY_TOKENS`.
   - **Go (`cc4i/kais`)**: Copy all 4 verified tasks from `bench-tasks/kais-v17/` (`TASK-004-c45df16-s1` Easy, `TASK-001-358710a` Medium, `TASK-002-2b5d9b8` Medium including `prompt.raw.md`, `TASK-003-6b1bbe0` Hard), retaining each task's targeted `test_cmd.txt`, with `benchmarks/suites.json` fallback `test_cmd: ["go", "test", "-v", "-count=1", "./internal/...", "./kaiscore/..."]`.
   - `benchmarks/suites.json` exact schema (compatible with `cloud._load_suite_manifest()`):
     ```json
     {
       "schema_version": "1",
       "suites": [
         {
           "suite_id": "python-swe-ai-bench",
           "language": "python",
           "repo_slug": "cc4i/swe-ai-bench",
           "repo_url": "https://github.com/cc4i/swe-ai-bench.git",
           "tasks_dir": "suites/python",
           "test_cmd": ["python3", "-m", "unittest", "discover", "-s", "tests", "-v"]
         },
         {
           "suite_id": "go-kais",
           "language": "go",
           "repo_slug": "cc4i/kais",
           "repo_url": "https://github.com/cc4i/kais.git",
           "tasks_dir": "suites/go",
           "test_cmd": ["go", "test", "-v", "-count=1", "./internal/...", "./kaiscore/..."]
         }
       ]
     }
     ```

2. **LiteLLM & Dual-Harness Matrix Contracts (`benchmarks/litellm-models.yaml`, `benchmarks/leaderboard-matrix.json`)**:
   - `benchmarks/litellm-models.yaml` sets `litellm_settings: { drop_params: true }` and defines `model_name` aliases matching `leaderboard-matrix.json` using strictly `os.environ/...` references (zero hardcoded keys):
     - `gemini-4-neon-medium` -> `vertex_ai/gemini-4-neon` (with `vertex_project: os.environ/VERTEXAI_PROJECT`, `vertex_location: os.environ/VERTEXAI_LOCATION`, `reasoning_effort: medium`)
     - `gemini-4-neon-high` -> `vertex_ai/gemini-4-neon` (with `vertex_project: os.environ/VERTEXAI_PROJECT`, `vertex_location: os.environ/VERTEXAI_LOCATION`, `reasoning_effort: high`)
     - `claude-opus-5-5-high` (plus `opus-5.5-high` alias) -> `vertex_ai/claude-opus-5-5` (with `vertex_project: os.environ/VERTEXAI_PROJECT`, `vertex_location: os.environ/VERTEXAI_LOCATION`, `reasoning_effort: high`)
   - Note for Cloud Build authentication: `cloud_worker.py` generates an ephemeral loopback `LITELLM_MASTER_KEY` (`sk-loopback-...`) when starting LiteLLM and exports `ANTHROPIC_AUTH_TOKEN` to `claude` (while popping any mismatched upstream `ANTHROPIC_API_KEY`); operator stores Secret Manager secret `swe-ai-bench-auth-claude` in `--mode litellm` containing `VERTEXAI_PROJECT=<project>` and `VERTEXAI_LOCATION=global` (keyless GCE Metadata ADC inside Cloud Build, backed by `google-auth` in `/opt/litellm-venv`), OR optional `GEMINI_API_KEY`/`ANTHROPIC_API_KEY` if preferred.
   - `benchmarks/leaderboard-matrix.json` contains 6 entries omitting `argv` and `command_template` on all entries so `create_adapter()` (`src/swe_ai_bench/adapters.py:907-927`) selects native `AntigravityAdapter` (`agy -p ... --output-format json --dangerously-skip-permissions --disable-slash-commands`, brain discovery enabled) and native `ClaudeCodeAdapter` (`claude -p ... --output-format stream-json --verbose --dangerously-skip-permissions --disable-slash-commands --setting-sources project --strict-mcp-config`, `ANTHROPIC_MODEL`/`CLAUDE_MODEL` env injection, and fallback session transcript recovery enabled), ensuring identical base task prompts across both harnesses:
     - `agy:gemini-4-neon-medium` (`tool: "antigravity"`, `model: "gemini-4-neon-medium"`, `canonical_model: "gemini-4-neon"`)
     - `agy:gemini-4-neon-high` (`tool: "antigravity"`, `model: "gemini-4-neon-high"`, `canonical_model: "gemini-4-neon"`)
     - `agy:opus-5.5-high` (`tool: "antigravity"`, `model: "claude-opus-5-5-high"`, `canonical_model: "claude-opus-5-5"`)
     - `claude:gemini-4-neon-medium` (`tool: "claude-code"`, `model: "gemini-4-neon-medium"`, `canonical_model: "gemini-4-neon"`)
     - `claude:gemini-4-neon-high` (`tool: "claude-code"`, `model: "gemini-4-neon-high"`, `canonical_model: "gemini-4-neon"`)
     - `claude:opus-5.5-high` (`tool: "claude-code"`, `model: "claude-opus-5-5-high"`, `canonical_model: "claude-opus-5-5"`)

3. **Static Site Generator Contract (`src/swe_ai_bench/site.py` & `swe-ai-bench site build`)**:
   - Scans immediate regular `.json` entries directly under `--snapshots-dir`, skipping hidden dotfiles (`name.startswith(".")`) and non-`.json` files, and failing closed (`SiteBuildError` -> CLI exit `2`) on any symlinked path (`os.path.islink()` / `.resolve().relative_to()`), malformed JSON, `LeaderboardSnapshot.from_dict()` violation, or zero valid snapshots.
   - Runs defensive `scrub_harness_image(entry.harness_image, harness=entry.harness)` on every copied entry before serializing to `data/snapshots/<sweep_id>.json` and `data/index.json` so public site assets can never leak private Artifact Registry or project prefixes even from manually supplied snapshots.
   - Emits static directory layout under `--output-dir`:
     - `index.html`: external `<link rel="stylesheet" href="assets/site.css">`, `<script defer src="data/bootstrap.js"></script>`, `<script defer src="assets/site.js"></script>`, strict CSP `<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'self'; script-src 'self'; img-src 'self' data:; connect-src 'self';">`, `<meta name="color-scheme" content="light dark">`.
     - `assets/site.css`: Modern Web Guidance tokens (`:root { color-scheme: light dark; }`, `@media (prefers-color-scheme: dark)`, `@supports (color: light-dark(white, black))`, light/dark/auto theme selector via `html[data-theme]`, `tabular-nums`, `prefers-reduced-motion`).
     - `assets/site.js`: `"use strict"`, pure DOM `createElement`/`textContent`/`setAttribute` (ZERO `innerHTML`), reading `window.__SWE_AI_BENCH_BOOTSTRAP__` when opened locally or fetching `data/index.json` over HTTP(S), supporting:
       1. Language filter (`All`, `Python`, `Go` — cleanly handling single-language snapshots or absent language entries without `NaN`/`undefined` errors)
       2. Harness filter (`All Harnesses`, `agy`, `claude · LiteLLM`, plus dynamic canonical fallback if `codex`/`custom` appears)
       3. Table vs Frontier Scatter SVG (`Pass@1` vs `Avg Cost`) toggle + sortable 6-column table (`Configuration`, `Pass@1`, `CPRT`, `Avg Cost`, `Turns`, `Median Time`)
       4. Accessible row/point `<dialog closedby="any">` detail modal with Safari backdrop-click fallback showing per-language splits (`Pass@1`, `CPRT`, failures), `harness_version`, `harness_transport`, and scrubbed `harness_image`
       5. CLI & Model Version Trend SVG (`Pass@1 (%)` / `CPRT ($)` toggle across ordered snapshot history timestamps, rendering cleanly with 1 snapshot or N snapshots)
       6. Quickstart tabs (`Install`, `Local Sweep`, `Cloud Build`) with clipboard copy button.
     - `data/index.json`: ordered snapshot manifest (`latest_sweep_id`, `snapshots` list ordered newest-first + trend timeline oldest-first).
     - `data/snapshots/<sweep_id>.json`: sanitized per-snapshot JSON files.
     - `data/bootstrap.js`: `window.__SWE_AI_BENCH_BOOTSTRAP__ = <json>;` using `json.dumps(...)` with `<`, `>`, `&`, `\u2028`, `\u2029` Unicode-escaped (`\u003c`, etc.) to prevent `</script>` breakouts.

4. **Workflow Contracts (`.github/workflows/{leaderboard-bench,prebake-images,pages}.yml`)**:
   - ALL GCP coordinates strictly from `secrets.GCP_*` (`GCP_WIF_PROVIDER`, `GCP_SERVICE_ACCOUNT`, `GCP_PROJECT_ID`, `GCP_BUCKET`, `GCP_ARTIFACT_REGISTRY`), ZERO `vars.GCP_*`, ZERO job-level `if:.*secrets\.` (use step-level `check-gcp` output `gcp_configured == 'true'` before WIF/gcloud steps).
   - `leaderboard-bench.yml`:
     - Triggers: `workflow_call` (inputs: `trigger_reason` default `'cli_upgrade'`), `push` on `branches: [main]` `paths: ['benchmarks/leaderboard-matrix.json', 'benchmarks/litellm-models.yaml']`, and `workflow_dispatch` (input: `trigger_reason` choice).
     - Checks all 5 required secrets (`GCP_WIF_PROVIDER`, `GCP_SERVICE_ACCOUNT`, `GCP_PROJECT_ID`, `GCP_BUCKET`, `GCP_ARTIFACT_REGISTRY`) in step `check-gcp` before running `google-github-actions/auth@v2` and `setup-gcloud@v2`.
     - Derives `trigger_reason`: `'model_config_change'` when `github.event_name == 'push'`, else `inputs.trigger_reason || 'manual'`.
     - Runs `PYTHONPATH=src python3 -m swe_ai_bench cloud leaderboard-run --suite-manifest benchmarks/suites.json --matrix benchmarks/leaderboard-matrix.json --litellm-config benchmarks/litellm-models.yaml --cloud-project "$GCP_PROJECT_ID" --cloud-bucket "$GCP_BUCKET" --cloud-registry "$GCP_ARTIFACT_REGISTRY" --trigger-reason "$REASON" --cloud-finalize-dispatch "$GITHUB_REPOSITORY"` (inherently asynchronous per `cli.py:854-872`; do not pass non-existent `--cloud-no-wait`).
   - `prebake-images.yml`:
     - Adds `trigger-leaderboard` job (`needs: prebake`, `permissions: { contents: read, id-token: write }`, `if: needs.prebake.outputs.claude_changed == 'true' || needs.prebake.outputs.agy_changed == 'true' || needs.prebake.outputs.release_promoted == 'true'`) calling `./.github/workflows/leaderboard-bench.yml` with `trigger_reason: ${{ needs.prebake.outputs.release_promoted == 'true' && 'release' || 'cli_upgrade' }}` and `secrets: inherit`.
   - `pages.yml`:
     - Permissions: `contents: read`, `pages: write`, `id-token: write`.
     - Triggers: `repository_dispatch: types: [leaderboard-ready]` + `workflow_dispatch` (optional `sweep_id` input).
     - Checks all 4 Pages GCP secrets (`GCP_WIF_PROVIDER`, `GCP_SERVICE_ACCOUNT`, `GCP_PROJECT_ID`, `GCP_BUCKET`) in step `check-gcp`, validates `DISPATCH_SWEEP_ID` against `^[a-z0-9_-]{8,64}$` before running `gcloud storage cp` (fetching `gs://$GCP_BUCKET/leaderboard/snapshots/<sweep_id>.json` when `repository_dispatch` fires plus snapshot history under `gs://$GCP_BUCKET/leaderboard/snapshots/*.json`), runs `PYTHONPATH=src python3 -m swe_ai_bench site build --snapshots-dir ./snapshots --output-dir ./_site`, uploads with `actions/upload-pages-artifact@v3`, and deploys with `actions/deploy-pages@v4`.

5. **Release-PR CI Compatibility Contract (`src/swe_ai_bench/__init__.py`, `release-please-config.json`, `tests/test_release_and_prebake_v18.py`)**:
   - `src/swe_ai_bench/__init__.py` defines `_resolve_version() -> str`: resolves `resolved = Path(__file__).resolve()`; if `len(resolved.parents) > 2` and `(pyproject := resolved.parents[2] / "pyproject.toml").is_file()`, parses via `tomllib.loads(...)`, sets `project = data.get("project")`, and returns `project["version"]` when `isinstance(project, dict)` and `project.get("name") == "swe-ai-bench"` and `isinstance(project.get("version"), str)`; otherwise returns `importlib.metadata.version("swe-ai-bench")`. Exports `__version__: str = _resolve_version()`.
   - `release-please-config.json` omits `extra-files` at root and under `packages["."]` while preserving `"release-type": "python"`, `"package-name": "swe-ai-bench"`, `"changelog-type": "github"`, `"include-v-in-tag": true`, `"draft": true`, `"bump-minor-pre-major": true`.
   - `tests/test_release_and_prebake_v18.py`: `test_version_and_release_please_config_sync` asserts `re.fullmatch(r"\d+\.\d+\.\d+", project["version"])`, `manifest == {".": project["version"]}`, `swe_ai_bench.__version__ == project["version"]`, `dependencies == []`, `requires-python == ">=3.14"`, and `"src/swe_ai_bench/__init__.py"` is absent from BOTH root `rp_cfg.get("extra-files", [])` and `rp_cfg.get("packages", {}).get(".", {}).get("extra-files", [])`; add `test_version_resolves_from_importlib_metadata_without_pyproject` verifying the wheel fallback returns the mocked `importlib.metadata.version("swe-ai-bench")` string when `pyproject.toml` is absent.
   - Preserves approved spec invariants (`pyproject.toml [project].version == swe_ai_bench.__version__` and `swe-ai-bench --version == swe-ai-bench v<__version__>`) without weakening `sdlc-ci.yml`.
   - Baseline tag prerequisite: verify and push annotated git tag `v1.7.0` at `f30e1b1` (PR #6 merge commit) to `origin` **before** running `gh pr merge --merge` on Phase 2 so `release-please` `"changelog-type": "github"` immediately sees `previous_tag_name: "v1.7.0"` on merge without racing `Release Pipeline`.

---

## 3. Micro-Stepped Execution Groups

### Execution Group 1: Pinned Python & Go Suites, LiteLLM ADC Config, Leaderboard Matrix & `Dockerfile.claude` (TDD)
- [x] **Step 1.1 (Red)**: Write failing tests in `tests/test_leaderboard_and_site_v18.py` verifying:
  - `benchmarks/suites.json` schema (2 suites: `python` `cc4i/swe-ai-bench`, `go` `cc4i/kais`), all task folders in `benchmarks/suites/{python,go}/` pass `TaskLoader.load_tasks()`, carry `"verified": true`, balanced difficulties, valid 40-char `base_commit`, zero `LEGACY_TOKENS`, zero workstation paths (`/Users/...` / `/home/...`), and `cloud_leaderboard_run(..., cloud_dry_run=True)` packages both real suites cleanly (with mocked AR/GitHub clone).
  - `benchmarks/litellm-models.yaml` validates all 3 model aliases (`gemini-4-neon-medium`, `gemini-4-neon-high`, `opus-5.5-high`) using strictly `os.environ/` credential/project refs (zero hardcoded keys/projects).
  - `benchmarks/leaderboard-matrix.json` validates via `cli._load_matrix_file()` with all 6 expected configs (`agy` + `claude` across all 3 models).
  - `docker/Dockerfile.claude` installs `google-auth` inside `/opt/litellm-venv`.
- [x] **Step 1.2 (Green)**:
  - Populate `benchmarks/suites/go/` from verified `bench-tasks/kais-v17/` (`TASK-001-358710a`, `TASK-002-2b5d9b8`, `TASK-003-6b1bbe0`, `TASK-004-c45df16-s1`).
  - Mine & verify `benchmarks/suites/python/` from clean `cc4i/swe-ai-bench` history (`190cc69`, `dcb7fd3`, `d27c32a`, `a3890de` via `swe-ai-bench mine-tasks --verify`, verifying each task passes oracle `FAIL_TO_PASS` with zero `LEGACY_TOKENS` or home-path leaks).
  - Create `benchmarks/suites.json`, `benchmarks/litellm-models.yaml`, `benchmarks/leaderboard-matrix.json`, and update `docker/Dockerfile.claude`.
- [x] **Step 1.3 (Refactor & Verify)**: Run `make verify` and confirm Group 1 tests pass with zero lint warnings and `agent_surfaces.py check` exit `0`.

### Execution Group 2: Static Site Generator (`src/swe_ai_bench/site.py`) & `swe-ai-bench site build` CLI (TDD)
- [x] **Step 2.1 (Red)**: Add failing tests in `tests/test_leaderboard_and_site_v18.py` covering:
  - `build_site()` validating snapshots (rejecting symlinks, invalid schemas, empty snapshot dir -> `SiteBuildError` / CLI exit `2`).
  - Defensive scrubbing: snapshot `entries[].harness_image` containing private registry URIs is normalized to `harness-<harness>@sha256:...` in emitted `data/index.json`, `data/snapshots/*.json`, and `data/bootstrap.js`.
  - XSS & CSP enforcement: snapshot with `<script>alert(1)</script>` in `model`/`config_id` is safely escaped in `data/bootstrap.js`, `assets/site.js` uses zero `innerHTML` / `outerHTML` / `insertAdjacentHTML`, and `index.html` declares strict `Content-Security-Policy` without `unsafe-inline`.
  - Single-language (`python` only or `go` only), single-snapshot trend rendering, multi-snapshot ordering, and `swe-ai-bench site build --snapshots-dir ... --output-dir ... --title ...` CLI exit codes (`0` / `2`).
- [x] **Step 2.2 (Green)**: Implement `src/swe_ai_bench/site.py` (following Modern Web Guidance patterns retrieved for Phase 2: `color-scheme: light dark`, `light-dark()`, `<dialog closedby="any">` + Safari fallback, accessible semantic table + SVG Frontier & Trend charts, clean zero-dependency layout) and wire `site build` into `src/swe_ai_bench/cli.py`.
- [x] **Step 2.3 (Refactor & Verify)**: Run `make verify` (including `ruff` & `mypy` ratchet) and confirm Group 2 tests pass cleanly.

### Execution Group 3: Leaderboard & GitHub Pages Workflows + Release-PR CI Compatibility (TDD)
- [x] **Step 3.1 (Red)**:
  - Add failing workflow contract tests in `tests/test_leaderboard_and_site_v18.py` checking `.github/workflows/leaderboard-bench.yml`, `.github/workflows/prebake-images.yml`, and `.github/workflows/pages.yml` for:
    - Valid YAML syntax (`ruby -ryaml` / stdlib check), zero `vars.GCP_*`, zero job-level `if:.*secrets\.`, step-level `gcp_configured` check before WIF auth, `secrets: inherit` on workflow calls.
    - `prebake-images.yml` `trigger-leaderboard` gating (`claude_changed == 'true' || agy_changed == 'true' || release_promoted == 'true'`).
    - `leaderboard-bench.yml` push path filters (`benchmarks/leaderboard-matrix.json`, `benchmarks/litellm-models.yaml`), `--cloud-finalize-dispatch`, zero spend cap.
    - `pages.yml` `repository_dispatch: [leaderboard-ready]` + `workflow_dispatch`, strict `^[a-z0-9_-]{8,64}$` `sweep_id` regex validation, `swe-ai-bench site build`, `actions/upload-pages-artifact@v3`, and `actions/deploy-pages@v4`.
  - Update `test_version_and_release_please_config_sync` and add `test_version_resolves_from_importlib_metadata_without_pyproject` in `tests/test_release_and_prebake_v18.py` (removing hardcoded `"1.7.0"` checks, asserting `"src/swe_ai_bench/__init__.py"` is absent from both root `extra-files` and `packages["."]["extra-files"]`, and verifying `importlib.metadata.version` fallback when `pyproject.toml` is absent), confirming tests fail before the `__init__.py` / `release-please-config.json` edits.
- [x] **Step 3.2 (Green)**:
  - Create `.github/workflows/leaderboard-bench.yml` and `.github/workflows/pages.yml`, and add `trigger-leaderboard` to `.github/workflows/prebake-images.yml`.
  - Implement `_resolve_version()` in `src/swe_ai_bench/__init__.py` and remove `extra-files` from `release-please-config.json`.
- [x] **Step 3.3 (Refactor & Verify)**: Run `make verify` and confirm Group 3 tests + workflow YAML checks pass cleanly.

### Execution Group 4: Documentation, Full Verification & Live End-to-End Leaderboard Website Drill
- [x] **Step 4.1**: Update `docs/FEATURE-MAP.md` (`swe-ai-bench site build`, pinned `benchmarks/` suites, `leaderboard-bench.yml`, `pages.yml`, Option A post-drill hardening), `README.md`, and `docs/plans/00-ROADMAP.md`.
- [x] **Step 4.2**: Regenerate `docs/INDEX.md` (`python3 .sdlc/scripts/generate_docs_index.py`) and run full verification (`make verify && make eval && python3 .sdlc/scripts/check_docs_chain.py --require-plan-for-code --base main && python3 .sdlc/scripts/agent_surfaces.py check`).
- [x] **Step 4.3 (Pre-PR Live End-to-End Cloud Build Sweep & Local Website Preview Drill — Mandatory)**:
  - Rebuild `harness-claude:latest` via `swe-ai-bench cloud prebake --harness claude` (and rebuild `--harness all` after Option A fixes to `docker/entrypoint.sh`, `src/swe_ai_bench/{sandbox,runner,cli,refiner}.py`, and refined `benchmarks/suites/python/`), ensuring Secret Manager secret `swe-ai-bench-auth-claude` is configured for keyless Vertex AI ADC LiteLLM (`VERTEXAI_PROJECT` + `VERTEXAI_LOCATION=global`) alongside `swe-ai-bench-auth-agy` (`vertex-adc`).
  - Run `swe-ai-bench cloud leaderboard-run --cloud-dry-run` against `benchmarks/suites.json`, `benchmarks/leaderboard-matrix.json`, and `benchmarks/litellm-models.yaml` verifying 12 shards (`2 suites x 6 configs`) + `E2_MEDIUM` Finalizer manifest.
  - Run a live Cloud Build leaderboard simulation sweep against `benchmarks/suites.json` + Vertex AI ADC `claude`/`agy` across `cc4i/swe-ai-bench` (Python) and `cc4i/kais` (Go) producing real `LeaderboardSnapshot` JSON under `gs://<bucket>/leaderboard/snapshots/<sweep_id>.json` + worker artifacts, fetch snapshot(s) locally into an untracked scratch dir, run `swe-ai-bench site build` to render the static site, inspect the live HTML output + snapshot metrics with `@cc4i`, and verify zero GCP IDs/secrets or home paths exist in `git status` / `git diff main..HEAD`.
- [x] **Step 4.4 (Option A Post-Drill Hardening & Chart/Telemetry Parity — Folded into Phase 2 before Stage 5)**:
  - Scope `CODEX_HOME` export in `docker/entrypoint.sh` strictly to `codex` harnesses (unset otherwise), strip harness-only env vars (`_HARNESS_VERIFY_ENV_STRIP`) inside `src/swe_ai_bench/sandbox.py` `run_command_in_worktree()`, and remove incidental untracked `uv.lock` in `capture_diff_stats()`.
  - Align `HARNESS_CONSTRAINTS_TEMPLATE` in `src/swe_ai_bench/runner.py` with `kais-v17-batched-ab` (parallel read-only batching, `300-600` line slices without re-reading context, 2–4 turn discovery cap skipping peripheral packages, and zero unrequested new/edited tests because hidden verification tests run after exit).
  - Fix Claude Code LiteLLM accounting in `src/swe_ai_bench/telemetry.py`: ignore `total_cost_usd` (`provider`) when `modelUsage` reports `costBasis == "unknown"` or non-Anthropic models (re-pricing via `MODEL_FULL_PRICING_PER_1M`), and use unique deduplicated `assistant` `message.id` count for `total_turns` when parallel tool calls arrive across split frames.
  - Redesign `src/swe_ai_bench/site.py` Frontier & Trends charts with 6 distinct light/dark `--series-0..5` colors, harness marker shapes, SVG legend swatches + hover highlighting, single-snapshot jitter + right-side callout labels with leader lines, collision-avoiding scatter labels, and `<title>` tooltips.
  - Extract `validate_refine_options()` in `src/swe_ai_bench/refiner.py` and make `refine-tasks` default ON (`--refine` / `--no-refine` opt-out, `--refine-*` flags, skipping `sliced_commit` tasks, fail-closed exit `1`) in `swe-ai-bench mine-tasks` across all languages (`src/swe_ai_bench/cli.py`).
  - Synthesize all 4 tasks in `benchmarks/suites/python/` via `swe-ai-bench refine-tasks` (`antigravity` / `gemini-4-neon-high`) to `prompt_quality: "ready"` and enforce `prompt_quality == "ready"` across all 8 Python & Go tasks in `tests/test_leaderboard_and_site_v18.py`.
  - Apply LiteLLM/runtime optimizations 1–3: pass explicit `CLAUDE_CODE_EFFORT_LEVEL` (`medium`/`high`) in `benchmarks/leaderboard-matrix.json`, enable `disable_spend_logs: true` / `modify_params: true` / `set_verbose: false` in `benchmarks/litellm-models.yaml` and `docker/litellm-models.default.yaml`, prepend `<worktree>/src` and `<worktree>` in `WorktreeSandbox.agent_env()`, and launch loopback LiteLLM with `--num_workers 1`, `LITELLM_LOG=ERROR`, `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1`, `DISABLE_TELEMETRY=1`, and `DISABLE_AUTOUPDATER=1` in `src/swe_ai_bench/cloud_worker.py`.

### Execution Group 5: Ship (Stage 5, `pr-review` only)
- [x] **Ship**: `pr-review` ticks this box and, in the same edit, sets `status: shipped` and `shipped: <sha>` (the implementation commit) on the feature branch before the merge. The engineer never ticks it.
  - **Pre-Merge Release Unblock**: Before running `gh pr merge --merge`, verify whether annotated tag `v1.7.0` exists on `origin`; if absent, tag and push `v1.7.0` at `f30e1b1` (`git tag -a v1.7.0 f30e1b1 -m "v1.7.0 baseline (fair task scoping, difficulty quotas, commit slicing)" && git push origin v1.7.0`) *prior* to merging PR so the `push` on `main` trigger of `Release Pipeline` sees `v1.7.0` immediately with zero race and opens `chore(main): release 1.8.0` cleanly.

---

## 4. Risk Matrix & Mitigations

| Risk | Severity | Mitigation Strategy |
| :--- | :--- | :--- |
| Mined Python commits contain `.gemini/` or workstation path literals failing `agent_surfaces.py` or `sdlc-ci.yml` | High | Select strictly pre-vetted `cc4i/swe-ai-bench` commits (`190cc69`, `dcb7fd3`, `d27c32a`, `a3890de`) and assert zero `LEGACY_TOKENS` and zero home-path literals across all files under `benchmarks/` in `tests/test_leaderboard_and_site_v18.py`. |
| XSS or CSP bypass via untrusted snapshot fields in generated static site | High | Validate all inputs strictly via `LeaderboardSnapshot.from_dict()`, scrub `harness_image` defensively with `scrub_harness_image()`, render dynamically strictly via DOM `textContent` / `createElement` (zero `innerHTML`), escape `bootstrap.js` `<`/`>`/`&`/`\u2028`/`\u2029`, and enforce CSP `default-src 'none'; style-src 'self'; script-src 'self'` with zero `'unsafe-inline'`. |
| Loopback LiteLLM inside `harness-claude` lacks `google-auth` or fails Vertex AI ADC inside Cloud Build | High | Install `google-auth` inside `/opt/litellm-venv` in `docker/Dockerfile.claude`, configure `VERTEXAI_PROJECT` / `VERTEXAI_LOCATION` env vars via `cloud auth set claude --mode litellm`, and verify live on Cloud Build in Step 4.3 before PR merge. |
| Empty or single-snapshot GCS `leaderboard/snapshots/` breaks trend SVG division-by-zero (`labels.length - 1 == 0`) or single-language filter breaks `computeMetric` | Medium | Guard `site.js` explicitly for `snapshots.length == 1` (centering single-snapshot point cleanly) and missing Python/Go sub-entries, tested with dedicated unit tests. |
| Public repo or workflow exposes real GCP project IDs, buckets, SA emails, or tokens | High | Store all GCP coordinates strictly in `secrets.GCP_*` (zero `vars.GCP_*`), scrub all `harness_image` fields, and verify `git grep` + secrecy regex scans return zero matches before push. |
| Automated `release-please` PR fails `SDLC CI` (`--require-plan-for-code` or hardcoded `1.7.0` test) or `Invalid previous_tag parameter` | High | Resolve `__version__` dynamically from `pyproject.toml` / `importlib.metadata` in `src/swe_ai_bench/__init__.py` and remove `extra-files` from `release-please-config.json` (zero `code_prefixes` edits on release PRs), replace hardcoded `"1.7.0"` checks with semver sync checks in `tests/test_release_and_prebake_v18.py`, and ensure baseline annotated tag `v1.7.0` exists on `origin` at `f30e1b1` on ship. |

---

## 5. Proof of Correctness & Harness

- [x] **Command**: `make verify && make eval` exits code `0` (ruff, mypy, docs chain, feature map, surfaces, full unit suite, TODO gate).
- [x] **Chain & Surface Checks**: `python3 .sdlc/scripts/check_docs_chain.py --require-plan-for-code --base main` and `python3 .sdlc/scripts/agent_surfaces.py check` exit `0`.
- [x] **Unit & Contract Tests**: All new tests in `tests/test_leaderboard_and_site_v18.py` and updated version-agnostic sync / wheel fallback checks in `tests/test_release_and_prebake_v18.py` plus existing tests pass via `make test`.
- [x] **Workflow & Secrecy Hygiene**: YAML validation passes on all modified/created `.github/workflows/*.yml`; `git diff main..HEAD` contains zero real GCP project IDs/numbers, buckets, registries, SA emails, or workstation home paths.
- [x] **Live End-to-End Leaderboard & Website Drill (Step 4.3)**: Live Python (`cc4i/swe-ai-bench`) + Go (`cc4i/kais`) Cloud Build sweep (`drill_20261213_133512_opt13`, 12/12 shards passed 100.0% after Optimizations 1–3 with zero `site-packages` hits, zero test/`uv.lock` churn, and verified `pricing_table` + deduplicated turn telemetry) produces real `LeaderboardSnapshot` JSON and renders cleanly via `swe-ai-bench site build` into an inspectable local website before PR merge.
