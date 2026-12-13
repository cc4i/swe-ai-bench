---
slug: cloud-build-remote-runner-and-prebaked-harnesses
kind: report
status: final
---

# PR Review Audit Report

**Pull Request**: Branch `feat/cloud-build-remote-runner-and-prebaked-harnesses` (Phase 1 -> `main`)  
**Linked Plan**: [`2026-12-13-cloud-build-remote-runner-and-prebaked-harnesses-phase-1-plan.md`](../plans/2026-12-13-cloud-build-remote-runner-and-prebaked-harnesses-phase-1-plan.md) (`shipped: a8aac81`)  
**Reviewer**: Fresh-context Stage 4 `verifier` + Stateless Goldfish `adversarial-review` (Pass 1 + Pass 2)  
**Date**: 2026-12-13  
**Verdict**: PASS

---

## 1. Summary of Changes

- **Files Modified**: Phase 1 (`v1.8.0` foundation) across `.github/workflows/{release,release-notes,prebake-images}.yml`, `release-please-config.json`, `.release-please-manifest.json`, `docker/{Dockerfile.base,Dockerfile.claude,Dockerfile.codex,Dockerfile.agy,entrypoint.sh,litellm-models.default.yaml}`, `scripts/{release_notes.py,check_harness_versions.py}`, `src/swe_ai_bench/{__init__,cli,cloud,cloud_finalizer,cloud_gcs,cloud_schemas,cloud_worker,models,sandbox}.py`, `.sdlc/scripts/check_docs_chain.py`, `.agents/skills/spec-architect/SKILL.md`, documentation, and three new test suites (`tests/test_cloud_schemas_and_auth_v18.py`, `tests/test_release_and_prebake_v18.py`, `tests/test_cloud_runner_worker_finalizer_v18.py`). Phase 2 (`benchmarks/suites/{python,go}/`, `benchmarks/suites.json`, `site.py`, `leaderboard-bench.yml`, `pages.yml`) ships separately after Phase 1 merges.
- **Key Capabilities Added**:
  - Fail-closed automated GitHub Releases (`1.7.0` -> `v1.8.0+` via `release-please`, `.zip`, `.whl`/`sdist`, SHA-256 `checksums.txt`, Syft SPDX SBOM, SLSA provenance, Gemini/fallback release notes, cross-OS wheel smoke checks; zero PyPI/Homebrew).
  - Non-root (`USER bench` UID `1000`) polyglot `Dockerfile.base` + `mise` + built-in Unix/build/search tools + layered `Dockerfile.{claude,codex,agy}` (with `/opt/litellm-venv` + loopback LiteLLM support in `claude`), upstream CLI/OCI version checking, and `--target-dockerfile` / `--cloud-image-tag` overlay prebakes.
  - Per-harness Secret Manager credentials (`api-key`, `oauth-token`, `auth-bundle`, `vertex-adc` for `claude` and `agy`, `litellm` for `claude`), least-privilege per-shard `availableSecrets.secretManager`, tmpfs `/dev/shm/swe-ai-bench-creds` `0700`/`0600` materialization, and `EXIT` wipe.
  - Anti-contamination future-truncated `git bundle` controller (`swe-ai-bench run --backend cloud-build`), pure-stdlib GCE Metadata ADC GCS/Cloud Build client (`cloud_gcs.py`), pre-agent GCS dep/`mise` hydration, `cloud {prebake,status,merge,leaderboard-run}`, and `E2_MEDIUM` Finalizer.
  - Mechanical Mermaid `sequenceDiagram` linter for specs dated `>= 2026-12-13` in `.sdlc/scripts/check_docs_chain.py`.
- **Verification Status**:
  - `make verify` PASS (`217/217` unit/integration tests OK, ruff/mypy/docs/TODO gates clean).
  - `make eval` PASS (`5/5` AI regression evals passing).
  - `check_docs_chain.py --require-plan-for-code --base main` and `agent_surfaces.py check` exit `0`.
  - Pre-PR Live Drills (Step 5.4, all GCP IDs anonymized): Release `.zip`/`.whl`/SHA-256 + `release_notes.py --dry-run` + `check_harness_versions.py --dry-run` PASS; Cloud Build `cloud prebake --harness all` container smoke PASS; Secret Manager `cloud auth check --harness all` (`vertex-adc` for `claude` and `agy`) PASS; live keyless 2-harness Cloud Build sweep + `cloud status --shard` + `cloud merge --include-artifacts` + `report.md`/`report.html` PASS (`2/2` shards `COMPLETE`, `pass_at_1: true`).

---

## 2. Findings by Severity Tier

### Tier 1: Blocker (2 found in Pass 1 -> 0 remaining after commit `90e7bd5`)
1. **Resolved — `src/swe_ai_bench/cloud.py` (`cloud_auth_revoke`)**: Switched `gcloud secrets versions list` to `--format=value(name.basename())`, parsed `ver.rsplit("/", 1)[-1]`, and raised `CloudRuntimeError` on non-numeric identifiers instead of silently skipping full GCP resource paths (`projects/<num>/secrets/<sec>/versions/<N>`).
2. **Resolved — `.github/workflows/prebake-images.yml` & `scripts/check_harness_versions.py` (`SEC-07`, `SEC-09`)**: Enforced strict regex allowlists on `CUSTOM_IMAGE_TAG`, `RELEASE_TAG`, and upstream `CLI_VER` before constructing Cloud Build YAML heredocs.

### Tier 2: Important (7 found in Pass 1 -> 0 remaining after commit `90e7bd5`)
3. **Resolved — `.github/workflows/prebake-images.yml`**: Switched `echo "$CLI_VER"` to `printf '%s' "$CLI_VER"` to eliminate trailing `-` in image tags.
4. **Resolved — `.github/workflows/prebake-images.yml`**: Defaulted job `outputs:` with `|| 'false'` when GCP secrets are unconfigured and removed dead `check-gcp` writes.
5. **Resolved — `scripts/check_harness_versions.py` (`SEC-14`)**: Enforced strict `sha256:` 64-hex digest matching, single-segment AR URI rejection, and `timeout=HTTP_TIMEOUT_S` on both `gcloud` subprocess calls.
6. **Resolved — `src/swe_ai_bench/cloud.py` (`SEC-11`)**: Enforced `https://github.com/<owner>/<repo>` allowlist on suite `repo_url` in `_load_suite_manifest()` / `cloud_leaderboard_run()` and passed `--` with `_clean_git_env()` to `git clone`.
7. **Resolved — `src/swe_ai_bench/cloud.py` (`cloud_merge`)**: Tracked per-key shard IDs so `--include-artifacts` updates `rec.meta.artifact_dir` to `runs/<shard_id>/<safe_run_id>` for `report --rescore` compatibility.
8. **Resolved — `src/swe_ai_bench/cloud_finalizer.py`**: Included `language` in `dedup_records` key so colliding task IDs across Python & Go suites never overwrite each other.
9. **Resolved — `src/swe_ai_bench/cloud_worker.py` & `src/swe_ai_bench/sandbox.py`**: Preserved `node_modules` into `repo_dir` on `node-npm` cache miss and handled `(".venv", "node_modules")` across `WorktreeSandbox` symlink setup, diff capture, and exit cleanup.
10. **Resolved — `README.md`**: Fixed GitHub Releases install snippet to use PEP 427 underscore wheel filenames (`swe_ai_bench-*.whl`).

### Tier 3: Nit / Suggestions (5 handled in commit `90e7bd5`)
- Resolved `incremental_records` hoist on mid-shard `FAILED` uploads (`cloud_worker.py`), accurate `swe-ai-bench-gh-dispatch` missing-secret hint & simplified `isolate_global_config=True` (`cloud.py`), `command -v lsof` + post-exit `/dev/shm/swe-ai-bench-creds` wipe check in `cloud_prebake` (`cloud.py`), and minor Spec/Plan doc text alignment.
- Settled `DECLINE`: `cloud_prebake` intentionally omits online npm/antigravity `HARNESS_VERSION` network lookups to remain offline-resilient (`prebake-images.yml` passes upstream `HARNESS_VERSION`).

---

## 3. Plan & Spec Fidelity Matrix

| Task from the plan | Status | Evidence (`file:line`) |
| :--- | :--- | :--- |
| Group 1: Schemas, models & `_AGY_ALLOWLISTED_AUTH_FILES` | Verified | `src/swe_ai_bench/cloud_schemas.py`, `src/swe_ai_bench/models.py`, `src/swe_ai_bench/sandbox.py:65` |
| Group 2: `v1.8.0` release automation, polyglot containers & prebake workflow | Verified | `.github/workflows/{release,release-notes,prebake-images}.yml`, `docker/*`, `scripts/*` |
| Group 3: Stdlib GCS/API client, Cloud controller (`vertex-adc` `claude`/`agy`, Secret Manager, bundler) & CLI | Verified | `src/swe_ai_bench/cloud_gcs.py`, `src/swe_ai_bench/cloud.py`, `src/swe_ai_bench/cli.py` |
| Group 4: Cloud Worker, `E2_MEDIUM` Finalizer & Mermaid `sequenceDiagram` linter | Verified | `src/swe_ai_bench/cloud_worker.py`, `src/swe_ai_bench/cloud_finalizer.py`, `.sdlc/scripts/check_docs_chain.py` |
| Group 5: Documentation, Feature Map, `make verify && make eval` & Live Pre-PR Drills | Verified | `README.md`, `docs/FEATURE-MAP.md`, `docs/INDEX.md`, Step 5.4 live drills |
| Pass 2 Diff-Only Re-Check (`b10cfd7..90e7bd5`) | Verified | `VERDICT: PASS` (0 findings remaining) |

---

## 4. Anti-Shortcut Scan
- [x] Zero leftover `TODO` or `FIXME` comments in changed code.
- [x] Zero skipped or gutted tests (`217/217` tests OK).
- [x] Zero fake / stubbed implementations in non-test directories.
- [x] Zero private GCP project IDs/numbers, bucket names, SA emails, tokens, `vars.GCP_*`, or workstation paths in repo diff.

---

## 5. Decision & Release Gate
- **AI Review Verdict**: PASS (Pass 2 `adversarial-review` diff re-check) on 2026-12-13
- **Human Code Owner Sign-off**: [x] Approved by @cc4i
