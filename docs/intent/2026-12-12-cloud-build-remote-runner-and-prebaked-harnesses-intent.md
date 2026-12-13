---
slug: cloud-build-remote-runner-and-prebaked-harnesses
kind: intent
status: accepted
approved_by: @cc4i
approved_on: 2026-12-13
---

# Intent: Cloud Build Remote Runner, Prebaked Harnesses, and Automated Release Pipeline

**Author**: @cc4i (with Product Analyst)  
**Date**: 2026-12-12  
**Target Milestone**: v1.8.0  

---

## 1. Problem Statement
*Describe the pain point or opportunity in plain terms. What cannot be done today? Who is affected?*

**Classification**: Feature addition (additive remote execution backend + prebaked container image lifecycle + automated release pipeline; requires Stage 2a Spec before planning or code edits).

- **Current State**: `swe-ai-bench run` executes every matrix entry exclusively on the operator's local workstation using locally installed CLI harnesses (`agy`, `claude`, `codex`) and local target-repository runtimes (such as `.venv` symlinks). Operators must manually install, authenticate, and maintain every harness binary locally, run untrusted agent commands with `--dangerously-skip-permissions` on their host OS, and absorb local CPU/RAM contention and serial/bounded laptop throughput.
- **User Pain / Friction**:
  1. **Blocked cross-harness comparisons**: Users on restricted corporate workstations, incompatible operating systems, or clean machines often cannot install multiple coding harnesses (`agy`, `claude`, `codex`) or target-repo Linux toolchains locally, even when they only want to run a comparison matrix and inspect the local report.
  2. **Host blast radius and environment drift**: Running autonomous agents with `--dangerously-skip-permissions` directly on a developer workstation risks host side effects, and differing local CLI versions or workstation setups undermine reproducibility.
  3. **Slow setup and stale harness images**: Building harness containers from scratch on every benchmark run wastes several minutes per shard, while manually rebuilding images whenever `agy`, `claude-code`, or `codex` ships a new release creates maintenance toil and lets benchmark images go stale.
  4. **Missing automated release pipeline**: Package version metadata (`pyproject.toml` and `__version__`) remains static at `1.0.0`, there are zero tagged releases or generated `CHANGELOG.md` entries, `swe-ai-bench` has no `--version` CLI output, and tagged builds have no automated verification gate, artifact signing/attestation, automated release notes, or post-release install smoke test.
- **Impact & Urgency**: Medium-High (v1.8.0 priority). Removes the primary adoption barrier for cross-tool evaluations (`agy` vs. `claude` vs. `codex`), keeps the local operator experience lightweight, and establishes a repeatable, verifiable release train starting with `v1.8.0`.

---

## 2. Proposed Outcome
*What does success look like when this is completed?*

- **Remote execution solely through Google Cloud Build**: Run benchmark matrices remotely via multiple asynchronous Cloud Build jobs (without introducing additional orchestration services such as Cloud Run Jobs), isolating each matrix configuration or task-batch shard onto uniform dedicated Cloud Build machines for fair wall-clock latency comparisons.
- **Thin local controller & offline reporting**: Local workstations require only lightweight CLI tooling (`git`, `python3`, `gcloud`) to package repository inputs once to Cloud Storage (truncated at `base_commit` to prevent future-commit leakage), submit parallel remote shards without redundant local uploads, monitor live matrix progress and single-worker logs locally, download `results.jsonl` (and optional forensic artifacts), and generate `report.md` and `report.html` locally via existing reporting flows.
- **Multi-harness cloud coverage (`agy`, `claude`, `codex`)**: Support running `antigravity` (`agy`), `claude-code` (`claude`), and `codex` (plus extensible custom harnesses) in Cloud Build with runtime-injected headless credentials, and support hybrid merging of remote and local `results.jsonl` shards if a specific harness requires workstation-only authentication.
- **Prebaked harness image strategy with fast target-repo hydration**: Prebake reusable harness images once into Artifact Registry so benchmark runs incur zero image-build wait time; hydrate target-repository dependencies rapidly via lockfile-hashed Cloud Storage caches for standard stacks, alongside a build-once custom repo-layered image option for repositories requiring specialized OS packages so agents can still execute tests and self-correct inside the container.
- **Prebaked polyglot harness image build pipeline with dual release + nightly triggers**: Build per-harness prebaked images (`agy`, `claude-code`, `codex`) layered over a non-root (`bench`, `UID 1000`) polyglot `Dockerfile.base` (`python:3.14-slim-bookworm`, built-in Unix/build/agent search tooling, `uv`, Node 22 + `npm`/`pnpm`, Go 1.24+ with `GOTOOLCHAIN=auto`, and `mise` user-space version manager) plus stdlib GCS ADC transport into Artifact Registry with both immutable version-pinned tags/digests and validated floating tags, alongside multi-harness `--target-dockerfile` + `--cloud-image-tag` overlays. Remote benchmark runs **default to each harness's latest smoke-validated floating tag** (recording the resolved immutable image digest and harness CLI version in run metadata, while allowing optional explicit version/digest overrides in `matrix.json`). Inside the `claude` container, support an optional loopback-only local LiteLLM sidecar (`127.0.0.1:4000`) so `claude` benchmarks both Gemini 4 Neon and Claude Opus 5.5 alongside `agy` (`auth-bundle` in Secret Manager). Trigger rebuilds and smoke verification automatically on `swe-ai-bench` releases (`v1.8.0+`) and nightly upstream version checks (`agy`, `claude-code`, `codex`), promoting `:latest` only after smoke checks pass.
- **Automated Python & Go leaderboard benchmark & static GitHub Pages site (`swe-ai-bench site build`)**: Maintain pinned immutable public OSS Python and Go benchmark suites and a 6-config dual-harness matrix (`agy` and `claude` via LiteLLM × `gemini-4-neon-medium`, `gemini-4-neon-high`, `opus-5.5-high`). Automatically kick off async Cloud Build sweeps (without waiting in GitHub Actions and with zero default spend cap) when `claude`/`agy` CLI versions upgrade, model/matrix configs change, a `swe-ai-bench` release is cut, or manually dispatched; when all shards complete, a dedicated `E2_MEDIUM` Cloud Build Finalizer publishes an immutable snapshot to GCS and triggers GitHub `repository_dispatch` (`leaderboard-ready`) to rebuild and deploy a crisp, static GitHub Pages leaderboard, trend chart, and documentation site (`actions/deploy-pages@v4`).
- **Easy per-harness credential attachment (zero baked secrets)**: Provide a low-friction setup and pre-flight validation flow backed by Secret Manager under predictable per-harness defaults (with optional per-matrix-entry overrides) so operators never hand-author raw Cloud Build secret manifests. At runtime, bind strictly the single credential needed by each shard's harness, supporting env-var API keys or long-lived headless OAuth tokens (`CLAUDE_CODE_OAUTH_TOKEN` / `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`), ephemeral `0600` auth-file materialization in container startup (`CODEX_HOME/auth.json`, isolated `$HOME/.gemini/` auth files for `agy`), and zero-secret service-account ADC where supported, with zero secrets baked into images, uploaded to Cloud Storage, or printed in logs.
- **Crash-resilient incremental progress & clean failure semantics**: Workers publish updated shard `results.jsonl` and status snapshots to Cloud Storage after every completed task so local monitoring updates continuously and partial results survive timeouts; verification test failures (`pass_at_1: false`) record cleanly as valid benchmark data rather than failing the Cloud Build job as an infrastructure error.
- **Automated release pipeline & unified `v1.8.0` delivery (patterned after `kais`)**:
  - **Semantic release management & synchronized version surface**: Automatically open release PRs from `main` commits, cut semver tags (`v1.8.0` as the next release), maintain `CHANGELOG.md`, keep package and `__version__` metadata synchronized, and expose `swe-ai-bench --version` outputting the exact active version.
  - **Tag-level pre-publish verification gate**: Re-run full repository verification and AI evals (`make verify` and `make eval`) on every newly created release tag commit before any distribution artifact or release note is published.
  - **GitHub Releases + `.zip` artifacts, SBOM, provenance & release notes**: Publish releases strictly to GitHub Releases with a downloadable `.zip` release archive (and standard Python `sdist`/wheel), SHA-256 checksums, SPDX SBOM, and build provenance attestation attached to the GitHub Release; publish human-readable release notes generated automatically (AI-authored with a deterministic fallback), plus a manual regeneration trigger for existing historical tags.
  - **Post-release cross-OS install smoke test & unified `v1.8.0` delivery**: Install the newly released package in clean cross-OS environments and assert `swe-ai-bench --version` matches the tag verbatim, coordinate `swe-ai-bench` releases so validated prebaked runner images track both new `swe-ai-bench` releases and upstream harness upgrades, and deliver the release pipeline, nightly prebaked image pipeline, and Cloud Build remote runner together in a single `v1.8.0` specification and plan.

---

## 3. Affected Users & Systems
*Who interacts with this change and which systems are touched?*

- **Target Personas / Users**: Benchmark operators, engineering leads, and platform teams comparing coding harnesses (`agy`, `claude`, `codex`) without installing every harness locally.
- **Affected Systems / Services**:
  - Benchmark execution orchestration (`swe-ai-bench run` remote backend mode and local progress monitor)
  - Input packaging (anti-contamination git bundle + task bundle staging) and Cloud Storage shard merge pipeline
  - Prebaked harness container definitions, nightly upstream-version check, and release-triggered image build/smoke pipeline
  - Per-harness Secret Manager credential registration, container entrypoint materialization, and pre-flight credential checks
  - Run metadata schema (capturing remote backend, machine class, harness CLI version, and image tag/digest) and user documentation
  - Package version metadata (`pyproject.toml`, package `__version__`), CLI `--version` surface, `CHANGELOG.md`, automated release and release-notes CI workflows, post-release cross-OS install smoke tests, pinned Python/Go leaderboard suites, LiteLLM sidecar config, and static GitHub Pages generator/workflow (`swe-ai-bench site build`, `pages.yml`)
- **Third-Party Dependencies**: Google Cloud Platform services (Cloud Build, Cloud Storage, Artifact Registry, Secret Manager / IAM Workload Identity) accessed via local `gcloud` CLI, plus upstream harness distributions (`agy`, `claude-code`, `codex`). Local Python package remains pure Python 3.14+ standard library (`dependencies = []`).

---

## 4. Constraints & Boundaries
*What must NOT change? What constraints must be respected?*

- **Security & Privacy**: Zero hardcoded API keys, OAuth tokens, workstation paths, or private repository details in repository files, prebaked image layers, or `results.jsonl`. Credentials are injected exclusively at runtime via managed secret storage or service-account IAM; untrusted agent execution stays strictly isolated inside ephemeral Cloud Build containers; hidden verification patches (`test_patch.diff`) remain excluded from the agent execution environment until post-agent verification.
- **Performance & Fairness**: Benchmark runs reuse prebaked images (`0s` build time on standard runs), upload repository inputs once per sweep, execute comparable shards on identical machine classes (never multiplexing competing harnesses on one shared VM), and amortize container cold starts through config/batch sharding within Cloud Build concurrency quotas.
- **Reproducibility & Upgrade Safety**: Automated image upgrades must never promote an unverified broken upstream harness release to default floating tags; every benchmark run records exact harness version and immutable image tag/digest.
- **Release Safety & Least-Privilege Credentials**: Releases must fail closed when tag verification (`make verify`, `make eval`, or smoke tests) fails, never leak credentials or workstation paths in changelogs or release notes, use least-privilege scoped automation tokens, and maintain clean semver continuity starting at `v1.8.0`.
- **Backward Compatibility**: Existing local `swe-ai-bench run`, `mine-tasks`, `report`, `matrix.json`, and `results.jsonl` formats continue working unchanged.
- **Out of Scope**:
  - Introducing Cloud Run Jobs, Cloud Batch, or GKE orchestration backends (deferred unless sweep scales regularly exceed Cloud Build concurrency limits or require privileged Docker-in-Docker).
  - Interactive browser OAuth login inside headless containers or baking personal workstation SSO credentials into container images.
  - Hosting a stateful/dynamic web backend, multi-tenant SaaS benchmark service, or automated PR-gating CI service (only static GitHub Pages generated from immutable benchmark snapshots is in scope).
  - Modifying upstream harness binaries (`agy`, `claude`, `codex`).
  - Publishing to PyPI or maintaining a Homebrew tap/formula (`cc4i/homebrew-tap`); distribution is strictly GitHub Releases + `.zip`/Python archives.

---

## 5. Open Questions & Assumptions
*What unknowns need resolution before or during technical design?*

1. **Headless cloud auth and Linux distribution for `antigravity` (`agy`)**: What official Linux distribution package and non-interactive authentication mechanism (service account, API key, or workload identity) will `agy` use inside Cloud Build, and should v1 also support hybrid local-`agy` + Cloud-Build-`claude`/`codex` shard merging as a fallback?
2. **Prebaked image registry ownership and licensing**: Should the prebaked image pipeline target each user/team's private Artifact Registry project only, or also publish shared images (subject to redistribution terms for `agy`, `claude-code`, and `codex`)?
3. **Zero-build dependency cache stack coverage**: Which target-repository stacks (e.g., Python `uv`/`pip`, Node `npm`/`pnpm`, Go) should be supported out-of-the-box by lockfile-hashed GCS dependency caching before falling back to a repo-specific base image?
4. **Default Cloud Build sharding and quota policy**: Should the default sharding unit be 1 Cloud Build per matrix entry, or automatic task-batch splitting across up to N concurrent builds (e.g., default 10)?
5. **Forensic artifact retention and transfer**: Should remote workers upload full per-run forensic artifacts (`agent.patch`, `stdout.log`, `stderr.log`, `verify.log`, and raw transcripts/rollouts) to Cloud Storage by default for local inspection and retroactive re-scoring, with a configurable retention TTL?
6. **Release-notes automation & credentials**: Should automated release notes reuse the `kais` pattern (AI-authored summary with deterministic fallback and a manual tag-regeneration workflow) using repository secrets/variables configured on GitHub (`GEMINI_API_KEY` / release automation token)?

---

## 6. Approval & Handover
- **Product Owner Review**: [x] Approved by @cc4i on 2026-12-13
- **Ready for Stage 2a (Spec)**: `docs/specs/2026-12-13-cloud-build-remote-runner-and-prebaked-harnesses-design.md` (accepted — ready for Stage 2a Spec)
