---
slug: cloud-build-remote-runner-and-prebaked-harnesses
kind: spec
status: approved
approved_by: @cc4i
approved_on: 2026-12-13
---

# Spec: Cloud Build Remote Runner, Prebaked Harnesses, and Automated Release Pipeline (v1.8.0)

**Linked Intent**: [`2026-12-12-cloud-build-remote-runner-and-prebaked-harnesses-intent.md`](../intent/2026-12-12-cloud-build-remote-runner-and-prebaked-harnesses-intent.md)  
**Author**: `@cc4i` (with Architect)  
**Date**: `2026-12-13`  
**Target Milestone**: `v1.8.0`

---

## 1. Overview & Scope

- **Summary**: Unifies five connected deliverables into `v1.8.0` across a two-phase implementation split: (1) a `kais`-patterned GitHub release automation pipeline publishing GitHub Releases + `.zip`/wheel/`sdist` archives + checksums + SPDX SBOM + SLSA provenance + AI/fallback release notes starting at `v1.8.0`; (2) a release- and nightly-triggered polyglot prebaked container pipeline (`Dockerfile.base` non-root `bench`, `mise`, `uv`/Node/Go/Unix/agent tools, plus `--target-dockerfile` overlays, `claude` + local LiteLLM sidecar, `codex`, and `agy`) with smoke-gated `:latest` promotion; (3) per-harness Secret Manager credential attachment (`swe-ai-bench cloud auth set|check|revoke`) with ephemeral container startup materialization and `EXIT` wipe; (4) an asynchronous Cloud Build remote execution backend (`swe-ai-bench run --backend cloud-build`) with truncated anti-contamination `git bundle`, pre-agent GCS dependency/toolchain caches, stdlib GCE Metadata ADC GCS transport, live polling, and `E2_MEDIUM` async finalizer; and (5) an automated Python & Go benchmark sweep (`agy` & `claude` via LiteLLM × `gemini-4-neon-medium`, `gemini-4-neon-high`, `opus-5.5-high`) feeding a crisp static GitHub Pages leaderboard/trends/quickstart site via `swe-ai-bench site build` and `actions/deploy-pages@v4`.
- **Target Users**: Benchmark operators, release maintainers, platform engineering teams, and public/team readers inspecting reproducible cross-harness Python & Go leaderboards.
- **In Scope**:
  - **Phase 1 (Release, Polyglot/LiteLLM Images, Credentials & Cloud Build Runner)**:
    - `release-please` (`1.7.0` -> `v1.8.0`), synchronized `pyproject.toml` and `src/swe_ai_bench/__init__.py` versions, `swe-ai-bench --version`, `.github/workflows/release.yml`, `.github/workflows/release-notes.yml`, and `scripts/release_notes.py`.
    - Non-root (`bench`, UID `1000`) polyglot `docker/Dockerfile.base` (Unix/build/agent tools + `uv`, Node 22, Go 1.24+, `mise`), `docker/Dockerfile.{claude,codex,agy}` (including `/opt/litellm-venv` loopback proxy inside `claude`), `docker/entrypoint.sh`, `scripts/check_harness_versions.py`, `.github/workflows/prebake-images.yml`, `--target-dockerfile` + `--cloud-image-tag`, and `swe-ai-bench cloud prebake`.
    - Secret Manager CLI (`swe-ai-bench cloud auth set|check|revoke`), `CredentialEnvelope` container injection, stdlib GCE Metadata ADC GCS transport, and per-shard least-privilege secret binding (with finalizer-only GitHub dispatch secret isolation).
    - Cloud Build remote runner (`src/swe_ai_bench/cloud.py`, `src/swe_ai_bench/cloud_worker.py`), truncated `git bundle`, pre-agent GCS dependency/toolchain cache, `--cloud-hybrid-local`, `swe-ai-bench cloud status|merge`, additive `MatrixEntry`/`RunMeta` fields, and `E2_MEDIUM` finalizer job.
  - **Phase 2 (Pinned Python/Go Benchmark Automation & GitHub Pages Site)**:
    - Pinned immutable public OSS suites (`benchmarks/suites/python/`, `benchmarks/suites/go/`), `benchmarks/litellm-models.yaml`, and 6-config `benchmarks/leaderboard-matrix.json`.
    - Async `.github/workflows/leaderboard-bench.yml` triggered when `claude`/`agy` CLI version updates, `benchmarks/` model or matrix definitions change, a `swe-ai-bench` release completes, or via `workflow_dispatch` (zero default spend cap), kicking off Cloud Build shards + Finalizer via `--cloud-no-wait` and dispatching `repository_dispatch` (`leaderboard-ready`) back to GitHub upon completion.
    - Static site builder (`src/swe_ai_bench/site.py`, `swe-ai-bench site build`) generating crisp light/dark XSS-safe Leaderboard, CLI-Version Trends, and Quickstart static HTML/JSON pages, plus `.github/workflows/pages.yml` (`actions/deploy-pages@v4`).
- **Out of Scope**:
  - Publishing packages to PyPI or maintaining a Homebrew tap/formula (`cc4i/homebrew-tap`); distribution is strictly GitHub Releases + `.zip`/Python archives.
  - Orchestration backends other than Google Cloud Build (no Cloud Run Jobs, Cloud Batch, or GKE).
  - Interactive browser OAuth inside containers or baking host credentials into image layers.
  - Stateful/dynamic web servers, databases, multi-tenant SaaS services, automated PR-gating CI services, or modifying upstream harness binaries (`agy`, `claude`, `codex`).

---

## 2. User Stories & Acceptance Criteria (Gherkin Scenarios)

### Story 1: Automated `v1.8.0` Release Pipeline (GitHub Releases + `.zip` Only)
**As a** repository maintainer  
**I want** pushes to `main` to automate version bumps (`1.7.0` -> `v1.8.0`), full tag verification, verified `.zip`/wheel releases, SBOM + SLSA attestation, AI/fallback release notes, cross-OS smoke checks, and downstream prebake image builds  
**So that** every `swe-ai-bench` release is reproducible, auditable, and immediately available without manual release steps.

#### Scenario 1.1: Automated `v1.8.0` release happy path
```gherkin
Given main contains releasable conventional commits and .release-please-manifest.json is seeded at "1.7.0"
When the release PR for v1.8.0 merges to main
Then release-please creates draft release "v1.8.0" with tag "v1.8.0", updates pyproject.toml, src/swe_ai_bench/__init__.py (# x-release-please-version), and CHANGELOG.md, and outputs release_created=true
And verify-release checks out tag "v1.8.0" on Python 3.14 and passes "make verify && make eval"
And publish builds sdist, wheel, "swe-ai-bench-v1.8.0.zip", SHA-256 "checksums.txt", SPDX SBOM, and SLSA build provenance attestation via uv build, uploads them to the draft GitHub Release "v1.8.0", publishes release notes, and runs "gh release edit v1.8.0 --draft=false"
And scripts/release_notes.py publishes grouped release notes with deterministic fallback and exact "**Full Changelog**: ..." footer
And smoke-test verifies the ".zip" checksum, installs the wheel cleanly on both ubuntu-latest and macos-latest, and asserts "swe-ai-bench --version" prints "swe-ai-bench v1.8.0"
And trigger-prebaked-images dispatches prebake-images.yml if GCP Artifact Registry repository variables are configured
```

#### Scenario 1.2: Fail-closed tag verification blocks artifact publishing
```gherkin
Given release-please creates a draft release and tag "v1.8.0"
When "make verify" or "make eval" exits non-zero in the verify-release job
Then the publish, smoke-test, and trigger-prebaked-images jobs do not run
And no release archives, checksums, SBOMs, or attestations are uploaded and the draft release is NOT published public
```

#### Scenario 1.3: Gemini outage fallback & manual release-notes tag guard
```gherkin
Given GEMINI_API_KEY is unset or the Gemini Interactions API returns HTTP 503 or malformed JSON
When "python3 scripts/release_notes.py --tag v1.8.0 --repo owner/swe-ai-bench --publish" runs
Then the script falls back deterministically to grouped conventional commits, validates zero secret/path leaks, and exits 0
When release-notes.yml is manually dispatched with invalid tag "main; rm -rf /"
Then the workflow fails fast before invoking release_notes.py
```

#### Scenario 1.4: No PyPI or Homebrew publishing
```gherkin
Given any commit or tag runs release.yml
When inspecting workflow steps across all release jobs
Then no PyPI upload (twine or uv publish) and no Homebrew tap commit occurs; all release deliverables reside exclusively on GitHub Releases
```

---

### Story 2: Prebaked Per-Harness Images (Release-Triggered & Nightly Check)
**As a** benchmark operator  
**I want** per-harness container images (`claude`, `codex`, `agy`) rebuilt automatically on every `swe-ai-bench` release and nightly when an upstream harness updates, with `:latest` promoted only after container smoke tests pass  
**So that** Cloud Build runs incur zero image-build latency and never silently break on a faulty upstream harness update.

#### Scenario 2.1: Nightly upstream check rebuilds only changed harnesses
```gherkin
Given prebake-images.yml runs on its nightly cron schedule ("0 3 * * *")
When scripts/check_harness_versions.py finds "claude-code" bumped to a newer upstream version while "codex" and "agy" match their latest promoted Artifact Registry OCI label "org.opencontainers.image.version"
Then only the "claude" harness image is built with immutable tag "v1.8.0-claude-<cli_ver>-<sha7>"
And container smoke verification passes inside the candidate image
And Artifact Registry promotes floating tag ":latest" for "claude" only, leaving "codex" and "agy" untouched
```

#### Scenario 2.2: Container smoke failure blocks floating-tag promotion
```gherkin
Given a newly built candidate harness image "v1.8.0-codex-<cli_ver>-<sha7>" fails its smoke check ("codex --version" or non-interactive CLI contract exits non-zero)
When the prebake smoke step completes
Then the workflow exits non-zero and does NOT advance the floating ":latest" tag for "codex"
And subsequent remote runs using default ":latest" continue resolving the previous healthy digest
```

#### Scenario 2.3: Isolated single-harness check error & private project prebake
```gherkin
Given upstream version resolution for "agy" times out while "claude" and "codex" resolve cleanly
When scripts/check_harness_versions.py runs
Then "agy" is recorded with status "check_failed" and skipped without aborting "claude" or "codex"
When an operator runs "swe-ai-bench cloud prebake --cloud-project my-proj --harness claude"
Then Cloud Build builds and smoke-verifies "claude" directly into "my-proj" Artifact Registry with zero GitHub Actions dependency
```

---

### Story 3: Easy Per-Harness Credential Attachment (Zero Baked Secrets)
**As a** benchmark operator  
**I want** a single command to attach and verify credentials per harness (`claude`, `codex`, `agy`) using predictable Secret Manager defaults  
**So that** remote shards authenticate headlessly with minimal setup and zero secrets baked into images or logs.

#### Scenario 3.1: Registering and pre-flight checking credentials via CLI
```gherkin
Given an operator authenticates with gcloud on a Cloud Build project "proj-1"
When they supply a token via env or stdin and run "swe-ai-bench cloud auth set claude --mode oauth-token --from-env CLAUDE_CODE_OAUTH_TOKEN --cloud-project proj-1"
Then the harness CLI stores a validated JSON CredentialEnvelope in Secret Manager secret "swe-ai-bench-auth-claude" without echoing token bytes to stdout or stderr
And running "swe-ai-bench cloud auth check --harness claude --cloud-project proj-1" exits 0 confirming secret existence and Secret Accessor IAM on the Cloud Build service account
```

#### Scenario 3.2: Per-shard least-privilege binding & container startup/cleanup
```gherkin
Given a Cloud Build matrix contains both "claude" and "codex" shards
When "swe-ai-bench run --backend cloud-build" generates each shard's Cloud Build payload
Then the "claude" shard binds ONLY "swe-ai-bench-auth-claude" via availableSecrets.secretManager (zero access to "codex" or "agy" secrets)
And inside the container, docker/entrypoint.sh reads "SWE_AI_BENCH_CREDENTIAL_ENVELOPE_JSON", sets "HOME=/dev/shm/swe-ai-bench-creds" and "CODEX_HOME=/dev/shm/swe-ai-bench-creds/.codex", materializes allowlisted files into 0700/0600 tmpfs paths, exports env_vars (unsetting conflicting keys such as ANTHROPIC_API_KEY in claude oauth-token mode), unsets "SWE_AI_BENCH_CREDENTIAL_ENVELOPE_JSON", runs the worker, and wipes "/dev/shm/swe-ai-bench-creds" via trap on EXIT
```

#### Scenario 3.3: Fail-fast pre-flight rejection on missing credentials or invalid input
```gherkin
Given Secret Manager secret "swe-ai-bench-auth-codex" does not exist in "proj-1" and matrix.json includes a "codex" entry without override or hybrid-local fallback
When the operator executes "swe-ai-bench run --backend cloud-build --cloud-project proj-1 --cloud-bucket bkt ..."
Then CLI pre-flight exits with code 2 before creating GCS inputs or submitting any Cloud Build job
And prints an actionable hint ("swe-ai-bench cloud auth set codex ...") with zero secret material leaked
When "swe-ai-bench cloud auth set agy --mode invalid-mode" or a symlink path is passed
Then it rejects with exit code 2 without touching Secret Manager
```

---

### Story 4: Cloud Build Remote Runner, Anti-Contamination Packaging & Hybrid Merge
**As a** benchmark engineer  
**I want** `swe-ai-bench run --backend cloud-build` to package future-truncated repo history once, fan out uniform Cloud Build shards, stream live status, and merge remote/local shards into standard offline reports  
**So that** cross-harness sweeps run fast and fairly on identical cloud VMs without workstation resource limits or future-commit leakage.

#### Scenario 4.1: Anti-contamination packaging, remote execution & merge
```gherkin
Given a target repository whose HEAD has 50 commits newer than every task's base_commit
When "swe-ai-bench run --backend cloud-build --cloud-project proj-1 --cloud-bucket bkt --repo <dir> --tasks-dir <tasks> --output-dir <out>" runs
Then the controller creates a single truncated "repo.bundle" containing strictly ancestry up to each task's base_commit (zero future commits), uploads inputs once to "gs://bkt/sweeps/<sweep_id>/inputs/", resolves each harness's latest smoke-validated Artifact Registry image digest "@sha256:...", and submits parallel Cloud Build jobs on uniform "--cloud-machine-type" (default "E2_HIGHCPU_8")
And each shard records execution_backend="cloud-build", cloud_build_id, cloud_machine_type, harness_image (pinned @sha256 digest), and harness_version in results.jsonl
And if tasks fail tests in a shard (pass_at_1=false), the worker uploads partial/final results.jsonl, marks the shard COMPLETE, and exits 0 (non-zero only on infrastructure failures)
And "swe-ai-bench cloud merge --sweep-id <id> --cloud-bucket bkt --output-dir <out>" downloads deduplicated shard results and generates standard "report.md" and "report.html"
```

#### Scenario 4.2: Hybrid local + remote execution for workstation-only auth harnesses
```gherkin
Given a matrix contains "antigravity", "claude-code", and "codex", and the operator passes "--cloud-hybrid-local antigravity"
When "swe-ai-bench run --backend cloud-build ..." runs
Then Cloud Build shards are submitted strictly for "claude-code" and "codex", while "antigravity" runs locally using existing IsolatedGlobalAgentEnv
And merging downloads remote shards and combines them with local results with zero duplicate "(task, config_id, trial_index)" keys
```

#### Scenario 4.3: Backward compatibility & lockfile cache / custom image escape hatch
```gherkin
Given existing local invocations of "swe-ai-bench run" (default "--backend local") and legacy results.jsonl lacking Cloud Build fields
When executed on v1.8.0
Then all local workflows behave identically to v1.7.0 with zero GCP credentials or network calls required
When "--cloud-base-image <image>" or "--cloud-image-tag <tag>" or per-entry "MatrixEntry.image" is provided
Then the resolved immutable image overrides the default smoke-validated ":latest" tag and is recorded verbatim in RunMeta.harness_image
```

---

### Story 5: Polyglot Base, LiteLLM Dual-Harness Benchmarking & Static GitHub Pages Website
**As a** benchmark maintainer and public user  
**I want** polyglot non-root harness images, local LiteLLM routing inside the `claude` container alongside `agy`, and automated Python/Go sweeps publishing to a clean static GitHub Pages site  
**So that** upstream `claude`/`agy` CLI upgrades or model-config edits automatically refresh public cross-harness Python & Go leaderboards without flooding the UI or blocking GitHub Actions runners.

#### Scenario 5.1: Polyglot base image, non-root `bench` user & target overlay images
```gherkin
Given a prebaked Dockerfile.base image running as non-root user "bench" (UID 1000) with built-in Unix/search tools, python 3.14 + uv, node 22, go 1.24+, and mise
When a Cloud Build shard runs a Python, Go, or Rust benchmark task
Then "claude --dangerously-skip-permissions" executes without root UID rejection, "rg"/"fd"/"jq"/"lsof"/"make" succeed inside WorktreeSandbox, and pre-agent hydration caches toolchains/dependencies into GCS without post-agent writes
When an operator runs "swe-ai-bench cloud prebake --cloud-project P --harness all --target-dockerfile ./bench.Dockerfile --image-tag java21"
Then harness-{claude,codex,agy}:java21 are built and selected uniformly via "swe-ai-bench run --backend cloud-build --cloud-image-tag java21"
```

#### Scenario 5.2: Local LiteLLM sidecar in `claude` container alongside `agy` `auth-bundle`
```gherkin
Given benchmarks/leaderboard-matrix.json pairs agy (auth-bundle) and claude (via litellm) across gemini-4-neon-medium, gemini-4-neon-high, and opus-5.5-high
When a claude shard with litellm mode starts inside Cloud Build
Then docker/entrypoint.sh materializes Secret Manager provider env vars into tmpfs and invokes cloud_worker
And cloud_worker resolves ShardManifest.litellm_config_rel from GCS (falling back to /etc/swe-ai-bench/litellm-models.yaml), starts LiteLLM bound exclusively to 127.0.0.1:4000, polls http://127.0.0.1:4000/health/liveliness, exports ANTHROPIC_BASE_URL=http://127.0.0.1:4000 plus ANTHROPIC_AUTH_TOKEN=litellm-loopback when ANTHROPIC_API_KEY is unset, and terminates the LiteLLM subprocess in try/finally
And the agy shard uses Secret Manager secret swe-ai-bench-auth-agy in auth-bundle mode across the same three models
```

#### Scenario 5.3: Async CLI/model-change benchmark kickoff & Finalizer GitHub dispatch
```gherkin
Given prebake-images.yml promotes a release image or upgrades "claude" / "agy" CLI version, or a push to main modifies benchmarks/leaderboard-matrix.json or benchmarks/litellm-models.yaml
When leaderboard-bench.yml runs with zero default spend cap via "swe-ai-bench cloud leaderboard-run"
Then GitHub Actions packages each pinned suite (Python and Go) into inputs/suites/<language>/ under one sweep_id, submits 6 parallel E2_HIGHCPU_8 worker shards, writes their worker_build_ids into inputs/finalizer.json, submits 1 E2_MEDIUM Finalizer job, and exits without idling a GitHub runner
When all worker_build_ids reach terminal Cloud Build status (polled via builds.get and GCS status/<shard_id>.json)
Then the Finalizer merges deduplicated shard results across Python and Go suites, writes gs://<bucket>/leaderboard/snapshots/<sweep_id>.json, and posts repository_dispatch (event_type="leaderboard-ready", client_payload={"sweep_id": "<sweep_id>"}) using secret "swe-ai-bench-gh-dispatch" bound ONLY to the Finalizer
```

#### Scenario 5.4: Static GitHub Pages build & XSS-safe minimal presentation
```gherkin
Given pages.yml receives repository_dispatch "leaderboard-ready" with a valid sweep_id
When the workflow verifies sweep_id regex, fetches gs://<bucket>/leaderboard/snapshots/<sweep_id>.json, updates the snapshot history index, and runs "swe-ai-bench site build"
Then actions/deploy-pages@v4 publishes a static light/dark site with Leaderboard (6 concise columns + Python/Go/harness filter + row detail dialog + Cost vs Pass@1 scatter), CLI-Version Trends SVG, and Quickstart tabs
And all rendered dynamic snapshot values use DOM text nodes (zero innerHTML interpolation of snapshot strings) with strict Content-Security-Policy meta headers
```

---

## 3. Architecture & Interface Contracts

### 3.1 System Architecture Diagram (Mermaid)

```mermaid
flowchart TB
    subgraph Local ["Operator Workstation"]
        CLI["swe-ai-bench CLI (cli.py / cloud.py / site.py)"]
        Pack["Anti-Contamination Bundler (git bundle up to base_commit)"]
        Reports["Offline Report Generator (report.md / report.html)"]
        Hybrid["Optional Hybrid Local Runner (--cloud-hybrid-local)"]
    end

    subgraph GitHub ["GitHub Actions & Pages"]
        RP["release-please v4 (1.7.0 -> v1.8.0+)"]
        RelWF["release.yml (verify-release -> zip/whl/SBOM/SLSA -> notes -> smoke)"]
        NightlyWF["prebake-images.yml (Nightly Cron + Release + Overlay)"]
        VerChk["scripts/check_harness_versions.py (npm + agy installer)"]
        BenchWF["leaderboard-bench.yml (CLI/Model/Release -> Async Kickoff)"]
        PagesWF["pages.yml (leaderboard-ready -> site build -> deploy-pages)"]
        GHPages["GitHub Pages (Static Leaderboard, Trends, Quickstart)"]
    end

    subgraph GCP ["Google Cloud Platform (WIF / gcloud / GCE Metadata ADC)"]
        AR["Artifact Registry (base, claude+litellm, codex, agy)"]
        SM["Secret Manager (auth-{harness} + Finalizer gh-dispatch)"]
        GCS["Cloud Storage (sweeps, dep caches, leaderboard snapshots)"]
        CB["Cloud Build Shards (E2_HIGHCPU_8 + LiteLLM 127.0.0.1:4000)"]
        Fin["Cloud Build Finalizer (E2_MEDIUM, no untrusted code)"]
    end

    CLI -->|"cloud auth set/check"| SM
    Pack -->|"upload repo.bundle & tasks once"| GCS
    CLI -->|"resolve :latest or :tag digest"| AR
    CLI -->|"submit shard + Finalizer YAML"| CB
    CB -->|"pull prebaked image"| AR
    CB -->|"bind 1 harness secret"| SM
    CB -->|"stdlib GCS ADC: bundle/caches/results"| GCS
    Fin -->|"read shard results & write snapshot"| GCS
    Fin -->|"bind gh-dispatch secret only"| SM
    Fin -->|"repository_dispatch leaderboard-ready"| PagesWF
    CLI -->|"cloud status / merge"| GCS
    CLI --> Reports
    Hybrid --> Reports

    RP --> RelWF
    RelWF -->|"workflow_call on tag"| NightlyWF
    VerChk --> NightlyWF
    NightlyWF -->|"build & smoke before :latest promotion"| AR
    NightlyWF -->|"when claude/agy CLI changes"| BenchWF
    BenchWF -->|"--cloud-no-wait"| CLI
    PagesWF --> GCS
    PagesWF --> GHPages
```

### 3.2 Sequence Diagram for Complex Flows (Mermaid)

```mermaid
sequenceDiagram
    autonumber
    actor Operator as Operator / CI
    participant CLI as swe-ai-bench Controller
    participant SM as Secret Manager
    participant AR as Artifact Registry
    participant GCS as Cloud Storage
    participant CB as Cloud Build Shard (claude)

    Operator->>CLI: run --backend cloud-build --cloud-project P --cloud-bucket B
    CLI->>SM: Pre-flight check secret and IAM binding per shard
    alt Missing secret or IAM role
        SM-->>CLI: NotFound or PermissionDenied
        CLI-->>Operator: Exit 2 with remediation command
    else All credentials ready
        CLI->>AR: Resolve default floating latest tag to sha256 digest
        AR-->>CLI: Pinned image@sha256 and harness_version
        CLI->>CLI: Build truncated git bundle (base_commits ancestry only)
        CLI->>GCS: Upload repo.bundle, tasks.tar.gz, shard matrices once
        CLI->>CB: gcloud builds submit --no-source --async (bind ONLY shard secret)
        CLI-->>Operator: Print sweep_id and cloud status command
        CB->>AR: Pull harness image@sha256
        CB->>SM: Inject availableSecrets into tmpfs via entrypoint.sh
        CB->>GCS: Restore lockfile dep cache and inputs
        loop For each task in shard
            CB->>CB: Run BenchmarkOrchestrator in WorktreeSandbox
            CB->>GCS: Atomic upload updated status.json and results.jsonl
        end
        CB->>CB: EXIT trap wipes ephemeral tmpfs creds and auth files
        Operator->>CLI: cloud merge --sweep-id {id} --cloud-bucket B
        CLI->>GCS: Download shard results.jsonl and optional artifacts
        CLI-->>Operator: Render report.md and report.html locally
    end
```

```mermaid
sequenceDiagram
    autonumber
    participant Main as GitHub main branch
    participant RP as release-please v4
    participant CI as release.yml (verify and publish)
    participant GH as GitHub Release and Smoke Runners
    participant Prebake as prebake-images.yml / AR

    Main->>RP: Push conventional commits (seeded at 1.7.0)
    RP->>CI: Create tag v1.8.0 and merge release PR
    CI->>CI: Run verify-release checkout v1.8.0 and make verify + make eval
    alt Verification fails
        CI-->>GH: Fail closed and abort publish
    else Verification passes
        CI->>CI: Build sdist, wheel, zip, SHA-256 checksums, Syft SPDX SBOM
        CI->>GH: Attest SLSA provenance and upload v1.8.0 assets and release_notes.py
        par Cross-OS smoke check
            GH->>GH: Verify zip checksum and assert swe-ai-bench --version == v1.8.0
        and Optional image refresh
            CI->>Prebake: workflow_call prebake-images.yml (build, smoke, promote latest)
        end
    end
```

```mermaid
sequenceDiagram
    autonumber
    participant Prebake as prebake-images.yml / main push
    participant BenchWF as leaderboard-bench.yml
    participant CB as Cloud Build Shards (agy and claude+LiteLLM)
    participant Fin as Cloud Build Finalizer (E2_MEDIUM)
    participant GCS as Cloud Storage
    participant PagesWF as pages.yml / GitHub Pages

    Prebake->>BenchWF: Dispatch on claude/agy CLI bump or benchmarks config change
    BenchWF->>GCS: Upload pinned Python and Go suites and repo bundles
    BenchWF->>CB: Submit 6 config shards and Fin via --cloud-no-wait
    BenchWF-->>Prebake: Exit immediately while Cloud Build runs async
    par Worker shards execute pinned suites
        CB->>CB: Start LiteLLM on 127.0.0.1:4000 for claude or auth-bundle for agy
        CB->>GCS: Upload shard results.jsonl per task
    end
    Fin->>GCS: Download shard results and write immutable snapshot JSON
    Fin->>PagesWF: POST repository_dispatch leaderboard-ready (sweep_id)
    PagesWF->>GCS: Fetch snapshot by validated sweep_id and update history index
    PagesWF->>PagesWF: Run swe-ai-bench site build and actions/deploy-pages@v4
```

### 3.3 Data Models & Schemas

#### A. Additive Backward-Compatible Fields on Existing Dataclasses (`src/swe_ai_bench/models.py`)
0. Canonical harness alias normalization (applied consistently across default image resolution, default secret names, and `--cloud-hybrid-local`): `antigravity | agy -> agy`, `claude-code | claude -> claude`, `codex | codex-cli -> codex`. Any `MatrixEntry.tool` outside this canonical set (custom `argv` or `command_template` tools) is treated as `custom`: pre-flight MUST require an explicit `MatrixEntry.image` or `--cloud-base-image` (otherwise exiting with code `2`), while `cloud_secret` is optional (`None` allowed when no Secret Manager secret is needed; if `cloud_secret` is set, pre-flight validates Secret Manager + IAM and binds it via `SWE_AI_BENCH_CREDENTIAL_ENVELOPE_JSON`).
1. `MatrixEntry` (all new fields optional default `None`; permitted in `_ALLOWED_MATRIX_KEYS` in `cli.py`):
   - `image: str | None = None` — Explicit Artifact Registry image URI override (`1..256` chars); default `None` resolves `<cloud-registry>/harness-<harness>:latest` -> immutable `@sha256:...` digest for canonical harnesses (`claude`, `codex`, `agy`).
   - `machine_type: str | None = None` — Optional Cloud Build machine class override (validated against allowlist `{"E2_HIGHCPU_8", "E2_HIGHCPU_32", "N1_HIGHCPU_8", "N1_HIGHCPU_32", "E2_MEDIUM"}`), overriding CLI `--cloud-machine-type`.
   - `cloud_secret: str | None = None` — Optional Secret Manager secret name (`^[A-Za-z0-9_-]{1,255}$`), overriding `swe-ai-bench-auth-<harness>`.
   - Sandbox auth allowlist alignment (`src/swe_ai_bench/sandbox.py`): add `.gemini/antigravity-cli/settings.json` to `_AGY_ALLOWLISTED_AUTH_FILES` so `IsolatedGlobalAgentEnv` preserves it when `isolate_global_config=True` in local and Cloud Build `agy` `api-key` runs.
2. `RunMeta` (additive optional defaults preserving legacy `results.jsonl` decoding; `HARNESS_SCHEMA_VERSION` `"2026-12-12.v1.6"` in `src/swe_ai_bench/runner.py` remains unchanged for local runs to preserve local resume cache compatibility):
   - `execution_backend: str = "local"` (`"local" | "cloud-build"`)
   - `cloud_build_id: str | None = None`
   - `cloud_machine_type: str | None = None`
   - `harness_image: str | None = None` (immutable resolved `image@sha256:...` digest)
   - `harness_version: str | None = None` (reported CLI version string, e.g. `"claude <cli_ver>"`)

#### B. JSON Schemas (`additionalProperties: false` on new v1.8.0 payloads)

`CredentialEnvelope` (stored in Secret Manager under `swe-ai-bench-auth-<harness>` and bound into the Cloud Build shard via `availableSecrets.secretManager` as env var `SWE_AI_BENCH_CREDENTIAL_ENVELOPE_JSON`):
```json
{
  "$schema": "http://json-schema.org/draft-07/schema#",
  "title": "CredentialEnvelope",
  "type": "object",
  "properties": {
    "schema_version": { "type": "string", "const": "1" },
    "harness": { "type": "string", "enum": ["claude", "codex", "agy", "custom"] },
    "mode": { "type": "string", "enum": ["api-key", "oauth-token", "auth-bundle", "vertex-adc", "litellm"] },
    "env_vars": {
      "type": "object",
      "additionalProperties": { "type": "string", "minLength": 1, "maxLength": 16384 }
    },
    "files": {
      "type": "array",
      "maxItems": 8,
      "items": {
        "type": "object",
        "properties": {
          "rel_path": { "type": "string", "minLength": 1, "maxLength": 128 },
          "content_b64": { "type": "string", "minLength": 0, "maxLength": 65536 },
          "mode_octal": { "type": "string", "const": "0600" }
        },
        "required": ["rel_path", "content_b64", "mode_octal"],
        "additionalProperties": false
      }
    }
  },
  "required": ["schema_version", "harness", "mode"],
  "additionalProperties": false
}
```
Validation bounds: `rel_path` in `CredentialEnvelope.files` MUST match an exact allowlist (zero `..`, zero leading `/`, only `.codex/auth.json`, `.gemini/google_accounts.json`, `.gemini/jetski-standalone-oauth-token`, `.gemini/antigravity-unified-session`, `.gemini/installation_id`, `.gemini/antigravity-cli/installation_id`, `.gemini/antigravity-cli/jetski_state.pbtxt`, `.gemini/antigravity-cli/settings.json`). Container startup writes files under `HOME=/dev/shm/swe-ai-bench-creds/<rel_path>` with `0700` dirs / `0600` files, sets `CODEX_HOME=/dev/shm/swe-ai-bench-creds/.codex`, unsets `SWE_AI_BENCH_CREDENTIAL_ENVELOPE_JSON`, and removes `/dev/shm/swe-ai-bench-creds` on `EXIT`.

`ShardStatus` (uploaded atomically to `gs://<bucket>/sweeps/<sweep_id>/status/<shard_id>.json`):
```json
{
  "$schema": "http://json-schema.org/draft-07/schema#",
  "title": "ShardStatus",
  "type": "object",
  "properties": {
    "sweep_id": { "type": "string", "pattern": "^[a-z0-9_-]{8,64}$" },
    "shard_id": { "type": "string", "pattern": "^[A-Za-z0-9._:-]{1,128}$" },
    "config_id": { "type": "string", "minLength": 1, "maxLength": 128 },
    "harness": { "type": "string", "minLength": 1, "maxLength": 64 },
    "cloud_build_id": { "type": ["string", "null"], "maxLength": 128 },
    "state": { "type": "string", "enum": ["QUEUED", "RUNNING", "COMPLETE", "FAILED", "TIMEOUT"] },
    "tasks_total": { "type": "integer", "minimum": 1 },
    "tasks_completed": { "type": "integer", "minimum": 0 },
    "tasks_passed": { "type": "integer", "minimum": 0 },
    "harness_image": { "type": ["string", "null"], "maxLength": 256 },
    "harness_version": { "type": ["string", "null"], "maxLength": 128 },
    "updated_at": { "type": "string", "format": "date-time" },
    "error": { "type": ["string", "null"], "maxLength": 512 }
  },
  "required": ["sweep_id", "shard_id", "config_id", "harness", "state", "tasks_total", "tasks_completed", "tasks_passed", "updated_at"],
  "additionalProperties": false
}
```

`HarnessVersionMatrix` (emitted by `scripts/check_harness_versions.py`):
```json
{
  "$schema": "http://json-schema.org/draft-07/schema#",
  "title": "HarnessVersionMatrix",
  "type": "object",
  "properties": {
    "rebuild_harnesses": { "type": "array", "items": { "type": "string", "enum": ["claude", "codex", "agy"] } },
    "versions": {
      "type": "object",
      "additionalProperties": { "type": "string", "minLength": 1, "maxLength": 64 }
    },
    "check_errors": {
      "type": "object",
      "additionalProperties": { "type": "string", "maxLength": 256 }
    }
  },
  "required": ["rebuild_harnesses", "versions", "check_errors"],
  "additionalProperties": false
}
```

`ShardManifest` (uploaded once per shard to `gs://<bucket>/sweeps/<sweep_id>/inputs/shards/<shard_id>.json`):
```json
{
  "$schema": "http://json-schema.org/draft-07/schema#",
  "title": "ShardManifest",
  "type": "object",
  "properties": {
    "schema_version": { "type": "string", "const": "1" },
    "sweep_id": { "type": "string", "pattern": "^[a-z0-9_-]{8,64}$" },
    "shard_id": { "type": "string", "pattern": "^[A-Za-z0-9._:-]{1,128}$" },
    "config_id": { "type": "string", "minLength": 1, "maxLength": 128 },
    "harness": { "type": "string", "minLength": 1, "maxLength": 64 },
    "matrix_entry": { "type": "object" },
    "task_ids": { "type": "array", "minItems": 1, "items": { "type": "string", "minLength": 1, "maxLength": 128 } },
    "gcs_bucket": { "type": "string", "pattern": "^[a-z0-9._-]{3,63}$" },
    "gcs_prefix": { "type": "string", "minLength": 1, "maxLength": 256 },
    "cloud_machine_type": { "type": "string", "enum": ["E2_MEDIUM", "E2_HIGHCPU_8", "E2_HIGHCPU_32", "N1_HIGHCPU_8", "N1_HIGHCPU_32"] },
    "harness_image": { "type": "string", "minLength": 1, "maxLength": 256 },
    "artifacts_mode": { "type": "string", "enum": ["full", "minimal"] },
    "repeats": { "type": "integer", "minimum": 1, "maximum": 100 },
    "timeout_s": { "type": "integer", "minimum": 1 },
    "verify_timeout_s": { "type": "integer", "minimum": 1 },
    "cloud_image_tag": { "type": ["string", "null"], "pattern": "^[A-Za-z0-9._-]{1,128}$" },
    "litellm_config_rel": { "type": ["string", "null"], "minLength": 1, "maxLength": 128 },
    "language": { "type": ["string", "null"], "enum": ["python", "go", null] },
    "suite_id": { "type": ["string", "null"], "minLength": 1, "maxLength": 64 },
    "repo_bundle_rel": { "type": "string", "minLength": 1, "maxLength": 256 },
    "tasks_archive_rel": { "type": "string", "minLength": 1, "maxLength": 256 }
  },
  "required": [
    "schema_version", "sweep_id", "shard_id", "config_id", "harness",
    "matrix_entry", "task_ids", "gcs_bucket", "gcs_prefix",
    "repo_bundle_rel", "tasks_archive_rel",
    "cloud_machine_type", "harness_image", "artifacts_mode",
    "repeats", "timeout_s", "verify_timeout_s"
  ],
  "additionalProperties": false
}
```

`FinalizerManifest` (uploaded once per finalized sweep to `gs://<bucket>/sweeps/<sweep_id>/inputs/finalizer.json` after all worker shards are submitted):
```json
{
  "$schema": "http://json-schema.org/draft-07/schema#",
  "title": "FinalizerManifest",
  "type": "object",
  "properties": {
    "schema_version": { "type": "string", "const": "1" },
    "sweep_id": { "type": "string", "pattern": "^[a-z0-9_-]{8,64}$" },
    "cloud_project": { "type": "string", "minLength": 1, "maxLength": 128 },
    "cloud_region": { "type": "string", "minLength": 1, "maxLength": 64 },
    "gcs_bucket": { "type": "string", "pattern": "^[a-z0-9._-]{3,63}$" },
    "gcs_prefix": { "type": "string", "minLength": 1, "maxLength": 256 },
    "worker_build_ids": { "type": "array", "minItems": 1, "items": { "type": "string", "minLength": 1, "maxLength": 128 } },
    "shard_ids": { "type": "array", "minItems": 1, "items": { "type": "string", "pattern": "^[A-Za-z0-9._:-]{1,128}$" } },
    "suites": {
      "type": "array",
      "minItems": 1,
      "items": {
        "type": "object",
        "properties": {
          "language": { "type": "string", "enum": ["python", "go"] },
          "repo_slug": { "type": "string", "minLength": 1, "maxLength": 128 },
          "task_count": { "type": "integer", "minimum": 1 },
          "suite_hash": { "type": "string", "pattern": "^[a-f0-9]{16,64}$" }
        },
        "required": ["language", "repo_slug", "task_count", "suite_hash"],
        "additionalProperties": false
      }
    },
    "trigger_reason": { "type": "string", "enum": ["cli_upgrade", "model_config_change", "release", "manual"] },
    "swe_ai_bench_version": { "type": "string", "minLength": 1, "maxLength": 64 },
    "dispatch_repo": { "type": "string", "pattern": "^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$" },
    "poll_interval_s": { "type": "integer", "minimum": 5, "maximum": 300 },
    "poll_timeout_s": { "type": "integer", "minimum": 60, "maximum": 43200 }
  },
  "required": [
    "schema_version", "sweep_id", "cloud_project", "cloud_region", "gcs_bucket", "gcs_prefix",
    "worker_build_ids", "shard_ids", "suites", "trigger_reason", "swe_ai_bench_version",
    "dispatch_repo", "poll_interval_s", "poll_timeout_s"
  ],
  "additionalProperties": false
}
```

`LeaderboardSnapshot` (written by Cloud Build Finalizer to `gs://<bucket>/leaderboard/snapshots/<sweep_id>.json` and consumed by `swe-ai-bench site build`):
```json
{
  "$schema": "http://json-schema.org/draft-07/schema#",
  "title": "LeaderboardSnapshot",
  "type": "object",
  "properties": {
    "schema_version": { "type": "string", "const": "1" },
    "sweep_id": { "type": "string", "pattern": "^[a-z0-9_-]{8,64}$" },
    "created_at": { "type": "string", "format": "date-time" },
    "trigger_reason": { "type": "string", "enum": ["cli_upgrade", "model_config_change", "release", "manual"] },
    "swe_ai_bench_version": { "type": "string", "minLength": 1, "maxLength": 64 },
    "harness_versions": {
      "type": "object",
      "additionalProperties": { "type": "string", "minLength": 1, "maxLength": 64 }
    },
    "suites": {
      "type": "array",
      "minItems": 1,
      "items": {
        "type": "object",
        "properties": {
          "language": { "type": "string", "enum": ["python", "go"] },
          "repo_slug": { "type": "string", "minLength": 1, "maxLength": 128 },
          "task_count": { "type": "integer", "minimum": 1 },
          "suite_hash": { "type": "string", "pattern": "^[a-f0-9]{16,64}$" }
        },
        "required": ["language", "repo_slug", "task_count", "suite_hash"],
        "additionalProperties": false
      }
    },
    "entries": {
      "type": "array",
      "minItems": 1,
      "items": {
        "type": "object",
        "properties": {
          "language": { "type": "string", "enum": ["python", "go"] },
          "harness": { "type": "string", "enum": ["claude", "codex", "agy", "custom"] },
          "harness_transport": { "type": "string", "enum": ["native", "litellm"] },
          "model": { "type": "string", "minLength": 1, "maxLength": 128 },
          "config_id": { "type": "string", "minLength": 1, "maxLength": 128 },
          "harness_version": { "type": "string", "minLength": 1, "maxLength": 64 },
          "harness_image": { "type": "string", "minLength": 1, "maxLength": 256, "description": "Scrubbed to public format harness-<harness>@sha256:<digest>; never exposes GCP project ID or Artifact Registry URI" },
          "tasks_passed": { "type": "integer", "minimum": 0 },
          "tasks_total": { "type": "integer", "minimum": 1 },
          "pass_at_1": { "type": "number", "minimum": 0, "maximum": 100 },
          "avg_cost_usd": { "type": "number", "minimum": 0 },
          "cprt_usd": { "type": ["number", "null"], "minimum": 0 },
          "avg_turns": { "type": "number", "minimum": 0 },
          "median_latency_s": { "type": "number", "minimum": 0 },
          "failure_counts": {
            "type": "object",
            "additionalProperties": { "type": "integer", "minimum": 0 }
          }
        },
        "required": [
          "language", "harness", "harness_transport", "model", "config_id",
          "harness_version", "harness_image", "tasks_passed", "tasks_total",
          "pass_at_1", "avg_cost_usd", "cprt_usd", "avg_turns", "median_latency_s",
          "failure_counts"
        ],
        "additionalProperties": false
      }
    }
  },
  "required": [
    "schema_version", "sweep_id", "created_at", "trigger_reason",
    "swe_ai_bench_version", "harness_versions", "suites", "entries"
  ],
  "additionalProperties": false
}
```

#### C. Leaderboard Configs (`benchmarks/litellm-models.yaml`, `benchmarks/leaderboard-matrix.json`, `benchmarks/suites/`)
- `benchmarks/litellm-models.yaml`: maps Anthropic-compatible model aliases (`gemini-4-neon-medium`, `gemini-4-neon-high`, `opus-5.5-high`) cleanly to upstream Vertex/Gemini/Anthropic targets using `os.environ/...` references ONLY (zero hardcoded keys/tokens; validated strictly before container startup).
- `benchmarks/leaderboard-matrix.json`: 6 entries benchmarking `agy` (native `auth-bundle`) vs. `claude` (`claude-code` via loopback LiteLLM `http://127.0.0.1:4000`) across `gemini-4-neon-medium`, `gemini-4-neon-high`, and `opus-5.5-high`.
- `benchmarks/suites/{python,go}/`: pinned public OSS fair-scoped benchmark tasks (zero private repo URLs or paths) plus repo manifest specifying pinned `repo_url` and `base_commits` for clean pre-flight clone & `git bundle` creation in CI.

### 3.4 Interface Contracts (CLI, Workflows, Containers & GCS Layout)

#### A. CLI Additions & Flag Surface (`src/swe_ai_bench/cli.py`, `src/swe_ai_bench/cloud.py`)
1. **Top-level `--version` flag**:
   - `swe-ai-bench --version` prints `swe-ai-bench v<__version__>` to stdout and exits `0`.
   - `src/swe_ai_bench/__init__.py` `__version__` carries `# x-release-please-version` (seeded at `"1.7.0"` alongside `pyproject.toml`) so `release-please-config.json` keeps both files synchronized; a unit test verifies `pyproject.toml` `[project].version` equals `swe_ai_bench.__version__`.
2. **Extensions to `swe-ai-bench run`** (defaults keep local mode unchanged):
   - `--backend local|cloud-build` (default `local`)
   - `--cloud-project <PROJECT_ID>` (required when `--backend cloud-build`)
   - `--cloud-region <REGION>` (default `us-central1`)
   - `--cloud-bucket <BUCKET>` (required when `--backend cloud-build`; supports `gs://bucket` or bare `bucket`)
   - `--cloud-registry <REGISTRY>` (default `<cloud-region>-docker.pkg.dev/<cloud-project>/swe-ai-bench`)
   - `--cloud-service-account <SA>` (optional; defaults to `<project_number>@cloudbuild.gserviceaccount.com` resolved via `gcloud projects describe <cloud-project> --format="value(projectNumber)"`)
   - `--cloud-machine-type <TYPE>` (default `E2_HIGHCPU_8`; allowed: `E2_MEDIUM`, `E2_HIGHCPU_8`, `E2_HIGHCPU_32`, `N1_HIGHCPU_8`, `N1_HIGHCPU_32`)
   - `--cloud-max-parallel <N>` (default `10`, range `1..50`) — shards matrix entries (and splits large task suites evenly across workers) up to `<N>` builds
   - `--cloud-secret-prefix <PREFIX>` (default `swe-ai-bench-auth-`)
   - `--cloud-base-image <IMAGE>` (optional full Artifact Registry image URI bypassing per-harness default floating `:latest`; required for `custom` tools without `MatrixEntry.image`)
   - `--cloud-image-tag <TAG>` (optional Artifact Registry tag across all canonical harnesses, resolving `<cloud-registry>/harness-<harness>:<tag>` -> `@sha256:...` for target-overlay sweeps such as `java21`)
   - `--cloud-finalize-dispatch <OWNER/REPO>` (optional GitHub repository slug; when passed with `--backend cloud-build`, queues a dependent `E2_MEDIUM` Finalizer job that writes `gs://<bucket>/leaderboard/snapshots/<sweep_id>.json` and sends `repository_dispatch` `leaderboard-ready` using Finalizer-only Secret Manager secret `swe-ai-bench-gh-dispatch`)
   - `--cloud-hybrid-local <TOOL>` (repeatable; normalizes aliases via §3.3.A.0, e.g., `--cloud-hybrid-local antigravity` runs matching configs locally and submits remaining entries to Cloud Build)
   - `--cloud-artifacts full|minimal` (default `full` — `full` uploads per-run `agent.patch`, `stdout.log`, `stderr.log`, `verify.log`, `transcript.jsonl` to GCS alongside `results.jsonl` and `status.json`; `minimal` uploads only `results.jsonl` and `status.json`, omitting per-run `artifacts/<shard_id>/<safe_run_id>/` uploads)
   - `--cloud-dry-run` (validates inputs, resolves image digests, builds truncated bundle locally, prints Cloud Build submission plan including `gcloud builds submit --no-source` flags without uploading or submitting)
   - `--cloud-wait` / `--cloud-no-wait` (default `--cloud-no-wait`: prints `--sweep-id` immediately; `--cloud-wait` polls `cloud status --follow` and auto-runs `cloud merge`)
3. **New `swe-ai-bench cloud` & `swe-ai-bench site` subcommand families**:
   - `swe-ai-bench cloud auth set <harness> --mode <api-key|oauth-token|auth-bundle|vertex-adc|litellm> [--from-env <VAR> | --from-file <PATH> (repeatable) | --from-home | --stdin] [--vertex-region <REGION>] --cloud-project <P> [--cloud-service-account <SA>] [--secret-name <NAME>]`
     - Default env var per `(harness, mode)` when reading from env or writing `env_vars`: `claude:api-key -> ANTHROPIC_API_KEY`, `claude:oauth-token -> CLAUDE_CODE_OAUTH_TOKEN`, `codex:api-key -> OPENAI_API_KEY`, `agy:api-key -> GEMINI_API_KEY` (automatically adding `.gemini/antigravity-cli/settings.json` containing `{"modelProvider": "gemini"}` to `files[]`).
     - `litellm` mode (`claude` only; exit `2` for others): stores provider API/Vertex env vars referenced by `benchmarks/litellm-models.yaml` (e.g., `GEMINI_API_KEY` / `VERTEXAI_PROJECT` / `ANTHROPIC_API_KEY`) in Secret Manager so `cloud_worker` starts LiteLLM strictly on `127.0.0.1:4000`, exports `ANTHROPIC_BASE_URL=http://127.0.0.1:4000`, and sets non-routable `ANTHROPIC_AUTH_TOKEN=litellm-loopback` when `ANTHROPIC_API_KEY` is unset.
     - `vertex-adc` is supported for `claude` and `agy` (exit `2` for `codex`/`custom` or if secret source flags `--from-env`/`--from-file`/`--from-home`/`--stdin` are passed): stores `env_vars: {"CLAUDE_CODE_USE_VERTEX": "1", "ANTHROPIC_VERTEX_PROJECT_ID": "<P>", "CLOUD_ML_REGION": "<vertex-region|global>"}` for `claude`, or `env_vars: {"AGY_ADC_AUTH": "1", "GOOGLE_CLOUD_PROJECT": "<P>", "GOOGLE_CLOUD_LOCATION": "<vertex-region|global>"}` plus `files: [{"rel_path": ".gemini/antigravity-cli/settings.json", ...}]` containing `{"gcp": {"project": "<P>", "location": "<vertex-region|global>"}}` for `agy` — zero static API keys.
     - `auth-bundle` is supported for `codex`/`agy` only (exit `2` for `claude`): accepts repeatable `--from-file <PATH>` or `--from-home` (collecting existing allowlisted non-symlink files from `$HOME` / `$CODEX_HOME`).
     - Prompts interactively via `getpass` only when TTY is attached and no source flag is specified for non-`vertex-adc` modes; fails exit `2` in non-TTY with no source. Validates paths are regular non-symlink files before base64 encoding. Never echoes secret material.
   - `swe-ai-bench cloud auth check [--harness claude|codex|agy|all] --cloud-project <P> [--cloud-service-account <SA>] [--secret-prefix <PREFIX>]` — resolves Cloud Build SA (`--cloud-service-account` or `<project_number>@cloudbuild.gserviceaccount.com`), verifies Secret Manager secret existence, latest enabled version, `roles/secretmanager.secretAccessor` IAM binding, and `roles/aiplatform.user` IAM binding when stored mode is `vertex-adc`; exit `0` when all pass, exit `1` on missing secret/IAM, exit `2` on invalid args.
   - `swe-ai-bench cloud auth revoke <harness> --cloud-project <P> [--secret-name <NAME>]` — destroys/disables secret versions cleanly.
   - `swe-ai-bench cloud prebake --cloud-project <P> [--cloud-region R] [--cloud-registry REG] [--harness claude|codex|agy|all] [--target-dockerfile <PATH>] [--image-tag <TAG>] [--promote-latest/--no-promote-latest]` — triggers Cloud Build (`gcloud builds submit`) in `--cloud-project` using `docker/` definitions (or layering `--target-dockerfile` `FROM ${BASE_IMAGE}` per harness tagged `:<TAG>`) + container smoke checks to populate a private Artifact Registry.
   - `swe-ai-bench cloud status --sweep-id <ID> --cloud-bucket <B> [--shard <ID>] [--cloud-project <P>] [--follow] [--poll-seconds 10]` — renders live `ShardStatus` table and optionally streams single-worker Cloud Build logs (`--shard <ID>`, requiring `--cloud-project <P>`). Exit `0` cleanly, `1` if GCS fetch fails or sweep missing.
   - `swe-ai-bench cloud merge --sweep-id <ID> --cloud-bucket <B> --output-dir <DIR> [--tasks-dir <DIR>] [--include-artifacts]` — downloads shard `results.jsonl` (and optional artifacts into `<out>/runs/`), merges with any local hybrid `results.jsonl` deduplicated by `(task, config_id, trial_index)`, and regenerates `report.md` and `report.html`.
   - `swe-ai-bench cloud leaderboard-run --suite-manifest <PATH> --matrix <PATH> --cloud-project <P> --cloud-bucket <B> [--cloud-region R] [--cloud-registry REG] [--cloud-image-tag TAG] [--cloud-machine-type TYPE] [--cloud-max-parallel N] [--trigger-reason cli_upgrade|model_config_change|release|manual] [--cloud-finalize-dispatch <OWNER/REPO>]` — packages each suite listed in `benchmarks/suites.json` into `inputs/suites/<language>/{repo.bundle,tasks.tar.gz}` plus `inputs/litellm-models.yaml` under a single `sweep_id`, uploads per-(suite × config) `ShardManifest` JSONs (`repo_bundle_rel`, `tasks_archive_rel`, `language`, `suite_id`), submits all worker shards, records returned `worker_build_ids` in `inputs/finalizer.json` (`FinalizerManifest`), and submits the dependent `E2_MEDIUM` Finalizer job (`python3 -m swe_ai_bench.cloud_finalizer`) asynchronously (`--cloud-no-wait`).
   - `swe-ai-bench site build --snapshots-dir <DIR> --output-dir <DIR> [--title <STR>]` — validates stored `LeaderboardSnapshot` files and emits static `index.html`, `assets/site.js`, `assets/site.css`, and `data/index.json` + `data/snapshots/*.json` ready for GitHub Pages (`actions/deploy-pages@v4`), featuring Leaderboard (Language `All|Python|Go`, Harness filter, Table | Cost-vs-Pass@1 scatter toggle, 6 concise columns, row detail `<dialog>`), CLI-Version Trend SVG (`Pass@1`/`CPRT` toggle), and Quickstart tabs using Modern Web Guidance light/dark tokens and zero `innerHTML` snapshot interpolation.
4. **Cloud Worker (`swe_ai_bench.cloud_worker`), Finalizer (`swe_ai_bench.cloud_finalizer`) & Stdlib GCS ADC**:
   - Submitted via `gcloud builds submit --no-source --async` (inputs staged in GCS) with `availableSecrets.secretManager` injecting strictly that shard's secret as `SWE_AI_BENCH_CREDENTIAL_ENVELOPE_JSON`.
   - `docker/entrypoint.sh` executes with `set +x` around credential processing, creates `/dev/shm/swe-ai-bench-creds` (`0700` owned by non-root `bench`), exports `HOME=/dev/shm/swe-ai-bench-creds` and `CODEX_HOME=/dev/shm/swe-ai-bench-creds/.codex`, materializes allowlisted `files[]` as `0600` files (preserving `.gemini/antigravity-cli/settings.json` alongside `_AGY_ALLOWLISTED_AUTH_FILES` in `src/swe_ai_bench/sandbox.py`), exports `env_vars` (unsetting `ANTHROPIC_API_KEY` when `claude` runs in `oauth-token` mode), runs `unset SWE_AI_BENCH_CREDENTIAL_ENVELOPE_JSON`, registers `trap 'rm -rf /dev/shm/swe-ai-bench-creds' EXIT`, and invokes `cloud_worker`.
   - When `mode == "litellm"` (`claude` container), `cloud_worker.py` downloads `ShardManifest.litellm_config_rel` from GCS (falling back to baked `/etc/swe-ai-bench/litellm-models.yaml`), starts `/opt/litellm-venv/bin/litellm --host 127.0.0.1 --port 4000 --config <resolved_path>` in a supervised `try/finally` subprocess (terminated on exit), polls `http://127.0.0.1:4000/health/liveliness` (30s timeout), and exports `ANTHROPIC_BASE_URL=http://127.0.0.1:4000` (plus `ANTHROPIC_AUTH_TOKEN=litellm-loopback` if `ANTHROPIC_API_KEY` is unset so `claude -p` bypasses interactive `/login`).
   - **Stdlib GCS Transport in `cloud_worker.py` & `cloud_finalizer.py`**: Workers and Finalizer read bearer tokens from GCE Metadata Server (`http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token`, header `Metadata-Flavor: Google`) and access GCS (`https://storage.googleapis.com`) and Cloud Build builds API (`https://cloudbuild.googleapis.com`) using pure Python 3.14 stdlib (`urllib`), keeping `google-cloud-cli` (~400 MB) out of worker containers.
   - **Finalizer Entrypoint (`python3 -m swe_ai_bench.cloud_finalizer`)**: Runs on `E2_MEDIUM` with Finalizer-only secret `swe-ai-bench-gh-dispatch`; downloads `FinalizerManifest`, polls Cloud Build `builds.get` for all `worker_build_ids` + GCS `status/<shard_id>.json` every `poll_interval_s` (up to `poll_timeout_s`, default `7200s`) until all workers reach terminal state (`SUCCESS`, `FAILURE`, `INTERNAL_ERROR`, `TIMEOUT`, `CANCELLED`, `EXPIRED`); merges all available `results/<shard_id>.jsonl`, scrubs registry/project prefixes in `harness_image` to `harness-<harness>@sha256:<digest>` so public snapshots never disclose private GCP project IDs or bucket paths, writes `gs://<bucket>/leaderboard/snapshots/<sweep_id>.json` when `>= 1` shard produced valid results, and posts `repository_dispatch` (`event_type="leaderboard-ready"`, `client_payload={"sweep_id": "<sweep_id>"}`) to `dispatch_repo`.
   - Controller builds `repo.bundle` cleanly without mutating user branches by creating ephemeral refs `refs/swe-ai-bench/base/<task_id>` at each unique `base_commit` (removed in `try/finally`), including strictly those `refs/tags/<t>` passing `git merge-base --is-ancestor <tag_commit> <any_base_commit>`, running `git bundle create repo.bundle` over those refs only, and verifying `git bundle verify`.
   - Worker downloads `repo_bundle_rel` (`git bundle verify`), `tasks_archive_rel`, and its `ShardManifest` once. During clean **pre-agent** hydration on unmodified `base_commit` before any agent runs, worker restores or builds/uploads lockfile-hashed dependency and `mise` toolchain caches (`gs://<bucket>/caches/deps/<stack>-<arch>-<lock_sha256>.tar.gz` via stdlib `tarfile` with `filter="data"`) for `python-uv` (`uv.lock` -> `.venv`), `node-npm` (`package-lock.json` -> `node_modules`), `go` (`go.sum` -> `$GOMODCACHE`), `rust-cargo` (`Cargo.lock` -> `target` + `~/.cargo`), plus `mise install` (`~/.local/share/mise`); caches are **never updated post-agent** to prevent cache poisoning. Worker executes `BenchmarkOrchestrator` per task (`sandbox_isolation="hooks"`, `isolate_global_config=True`), uploads `results.jsonl`, `status.json`, and (when `artifacts_mode == "full"`) forensic `runs/<safe_run_id>/` files after every task, and exits `0` when all tasks finish (`1` only on infra/bundle/GCS failures).
5. **Release, Polyglot Prebake, Benchmark & GitHub Pages Automation Contracts**:
   - `release-please-config.json`: `"release-type": "python"`, `"package-name": "swe-ai-bench"`, `"include-v-in-tag": true`, `"draft": true`, `"extra-files": ["src/swe_ai_bench/__init__.py"]`; `.release-please-manifest.json` seeded at `{"." : "1.7.0"}`. `version` updates automatically to `1.8.0` on the first feat release PR.
   - `.github/workflows/release.yml`:
     - `release-please`: `googleapis/release-please-action@v4` with GitHub App token (`vars.RELEASE_PLEASE_APP_ID` + `secrets.RELEASE_PLEASE_APP_PRIVATE_KEY`) fallback `secrets.RELEASE_PLEASE_TOKEN`, creating a draft release (`"draft": true`).
     - `verify-release`: checks out `needs.release-please.outputs.tag_name` (`fetch-depth: 0`), Python `3.14` + `uv sync --dev`, runs `make verify && make eval`.
     - `publish`: uses `astral-sh/setup-uv@v7` (`uv build --sdist --wheel`), creates `dist/swe-ai-bench-${TAG}.zip` (source tarball contents + built wheel + `README.md` + `LICENSE`), generates `dist/checksums.txt` (`sha256sum`), runs Syft SPDX SBOM (`dist/swe-ai-bench-${TAG}.spdx.json`), attests build provenance (`actions/attest-build-provenance@v4` on `dist/*`), uploads assets to the draft Release via `gh release upload --clobber`, runs `python3 scripts/release_notes.py --tag "$TAG" --repo "$REPO" --publish`, and promotes the release public via `gh release edit "$TAG" --draft=false`.
     - `smoke-test`: matrix `[ubuntu-latest, macos-latest]`, downloads `swe-ai-bench-${TAG}.zip` & `checksums.txt`, checks `sha256sum`, installs wheel cleanly in ephemeral venv, asserts `[ "$(swe-ai-bench --version)" = "swe-ai-bench ${TAG}" ]`.
     - `trigger-prebaked-images`: evaluates secret presence inside an `env:`-backed step in `publish` (emitting output `gcp_configured=true|false` without echoing values, since GitHub Actions forbids `secrets.*` directly in job-level `if:`), then calls `./.github/workflows/prebake-images.yml` only when `needs.publish.outputs.gcp_configured == 'true'` with `secrets: inherit`.
   - `scripts/release_notes.py`: stdlib Python `3.14` adapted from `kais` (`DEFAULT_MODEL = "gemini-4-hydrogen"`, Interactions API, component tags `Miner`, `Slicer`, `Runner`, `Sandbox`, `Telemetry`, `Report`, `CLI`, `Cloud`, `Release`, `Docs`, `CI`, strict anti-secret/anti-path output validator, deterministic fallback).
   - `scripts/check_harness_versions.py`, `docker/Dockerfile.*`, & `.github/workflows/prebake-images.yml`:
     - `Dockerfile.base`: `python:3.14-slim-bookworm` creating and ending with non-root `USER bench` (`UID 1000`, required by `claude --dangerously-skip-permissions`), bundling `git`, `patch`, `diffutils`, `make`, `build-essential`, `pkg-config`, `procps`, `lsof`, `tini`, `ripgrep` (`rg`), `fd-find` (`fd` symlinked on `PATH`), `findutils`, `grep`, `bash`, `coreutils`, `sed`, `gawk`, `jq`, `file`, `tree`, `less`, `bc`, `xxd`, `tar`, `gzip`, `unzip`, `xz-utils`, `ca-certificates`, `curl`, `openssh-client`, `uv`, `node 22 LTS` + `npm`/`pnpm`, `go 1.24+` (`GOTOOLCHAIN=auto`), `mise` (user-space toolchain manager), `swe-ai-bench` wheel, and `docker/entrypoint.sh`.
     - `Dockerfile.{claude,codex,agy}` switch temporarily to `USER root` for global package installation and restore `USER bench` before `ENTRYPOINT`: `Dockerfile.claude` installs `@anthropic-ai/claude-code` via npm, isolated `/opt/litellm-venv` (`litellm[proxy]`), and fallback `/etc/swe-ai-bench/litellm-models.yaml`; `Dockerfile.codex` installs `@openai/codex` via npm; `Dockerfile.agy` installs the Linux CLI binary from `https://antigravity.google/cli/install.sh` (non-interactive headless auth via `auth-bundle` Secret Manager files, primary `api-key` `GEMINI_API_KEY` + `.gemini/antigravity-cli/settings.json` `{"modelProvider": "gemini"}`, or `--cloud-hybrid-local antigravity`).
     - `scripts/check_harness_versions.py` queries `https://registry.npmjs.org/@anthropic-ai/claude-code/latest`, `https://registry.npmjs.org/@openai/codex/latest`, and `https://antigravity.google/cli/install.sh` (or configurable `AGY_VERSION_URL` constrained to `https://antigravity.google/...`; parse/network errors isolate into `check_errors["agy"] = "check_failed"` without aborting `claude`/`codex`), and compares against Artifact Registry OCI label `org.opencontainers.image.version` inspected via `gcloud artifacts docker images describe <image>:latest --format=json` (images also stamp `swe_ai_bench.harness`, `swe_ai_bench.harness_version`, and `swe_ai_bench.package_version`).
     - `prebake-images.yml` reads ALL GCP coordinates strictly from GitHub `secrets.*` (`secrets.GCP_WIF_PROVIDER`, `secrets.GCP_SERVICE_ACCOUNT`, `secrets.GCP_ARTIFACT_REGISTRY`, `secrets.GCP_PROJECT_ID` — never plaintext `vars.*`) so GitHub masks them in public workflow logs; authenticates via `google-github-actions/auth@v2` WIF (zero static JSON keys), builds `base` -> changed `harness-*` images in Artifact Registry via `gcloud builds submit`, runs in-container smoke script (`swe-ai-bench --version`, CLI `--version`, non-interactive print/exec flag check, non-root `bench` check, dummy `CredentialEnvelope` materialization + `EXIT` wipe verification), promotes `:latest` only on `smoke == PASS`, and triggers `leaderboard-bench.yml` ONLY when `claude`/`agy` CLI version upgraded OR on release prebake promotion (preventing any race with `release: published`).
   - `.github/workflows/leaderboard-bench.yml` & `.github/workflows/pages.yml`:
     - `leaderboard-bench.yml` triggers from `prebake-images.yml` (`claude`/`agy` changed OR post-release image promotion), push to `main` touching `benchmarks/leaderboard-matrix.json` or `benchmarks/litellm-models.yaml`, or `workflow_dispatch` (no spend cap; does NOT race `release: published`), reading `secrets.GCP_WIF_PROVIDER`, `secrets.GCP_SERVICE_ACCOUNT`, `secrets.GCP_PROJECT_ID`, `secrets.GCP_BUCKET`, and `secrets.GCP_ARTIFACT_REGISTRY`. Invokes `swe-ai-bench cloud leaderboard-run` (submitting Cloud Build shards + `E2_MEDIUM` Finalizer async) and exits fast.
     - `pages.yml` triggers on `repository_dispatch: types: [leaderboard-ready]` (and `workflow_dispatch`), validates `sweep_id` regex strictly (`^[a-z0-9_-]{8,64}$`), authenticates via `secrets.GCP_WIF_PROVIDER`/`secrets.GCP_SERVICE_ACCOUNT` to fetch `gs://$GCP_BUCKET/leaderboard/snapshots/<sweep_id>.json` (`secrets.GCP_BUCKET`) + snapshot history, builds static site via `swe-ai-bench site build`, and deploys with `actions/deploy-pages@v4`.

#### B. GCS Sweep Directory Layout
```text
gs://<bucket>/sweeps/<sweep_id>/
  inputs/
    repo.bundle                          # single-repo run
    tasks.tar.gz                         # single-repo run
    suites/<language>/repo.bundle        # multi-suite leaderboard-run
    suites/<language>/tasks.tar.gz       # multi-suite leaderboard-run
    litellm-models.yaml                  # optional loopback LiteLLM model map
    shards/<shard_id>.json               # ShardManifest per shard
    finalizer.json                       # FinalizerManifest (worker_build_ids + suites)
  status/<shard_id>.json
  results/<shard_id>.jsonl
  artifacts/<shard_id>/<safe_run_id>/{agent.patch,verify.log,stdout.log,stderr.log,transcript.jsonl}
```
Input path validation: `--sweep-id`, `shard_id`, `cloud_project`, `cloud_bucket`, and image tags MUST match strict regex allowlists before subprocess invocation (`gcloud` executed strictly with `shell=False` list args).

---

## 4. Alternatives Considered & Trade-Offs

1. **Declined Execution Backend — Cloud Run Jobs or GKE Autopilot Workers**:
   - *Rejected by author*: Introduces extra GCP control-plane APIs, VPC/service-quota setup, image-pull cold-start variance, and manual container teardown complexity, whereas Cloud Build executes isolated ephemeral builds per shard natively with built-in Secret Manager `availableSecrets` binding, machine-type selection, GCS logging, and zero persistent cluster management.
2. **Declined Release Distribution — Publishing to PyPI Trusted Publishing & `cc4i/homebrew-tap`**:
   - *Rejected by author*: Adds PyPI account maintenance and a second cross-repo Homebrew tap token/workflow that are unnecessary for `swe-ai-bench` operators; verified GitHub Releases hosting the `.zip` archive, `.whl`/`sdist`, SHA-256 checksums, SPDX SBOM, and SLSA attestation satisfies source/binary distribution with simpler governance.
3. **Declined Image Strategy — Single Monolithic Image Containing All Harnesses OR On-Demand Container Builds per Benchmark**:
   - *Rejected by author*: Bundling `claude`, `codex`, and `agy` into one image prevents independent nightly upgrades when one CLI breaks, inflates pull sizes, and weakens credential compartmentalization; building containers from scratch on every run adds 3–5 minutes of build latency per sweep. Layered per-harness images (`Dockerfile.base` + `Dockerfile.<harness>`) triggered on release + nightly upstream checks keep benchmark latency zero and isolate blast radius.
4. **Declined Credential Handling — Shared Multi-Harness Secret OR Raw Host Config Mounts**:
   - *Rejected by author*: Binding all harnesses' API keys into every worker violates least privilege during untrusted agent execution (`--dangerously-skip-permissions`), and uploading local `~/.gemini`/`~/.codex`/`~/.claude` trees leaks host settings and hooks. Predictable per-harness `CredentialEnvelope` secrets in Secret Manager + `entrypoint.sh` `EXIT` cleanup bind strictly one credential per shard with zero host leaks.

---

## 5. Risks, Failure Modes & Mitigations

| Risk / Failure Mode | Impact | Mitigation |
| :--- | :--- | :--- |
| Upstream harness CLI release introduces breaking `--output-format` or auth flag change | Nightly prebaked image could break Cloud Build sweeps | Promote floating `:latest` only after candidate image passes CLI non-interactive contract & `entrypoint.sh` smoke tests; record resolved `@sha256:...` digest in `RunMeta` for rollback. |
| `agy` headless Linux packaging/auth requires interactive browser SSO (`jetski` Keychain unavailable on Linux containers) | Remote `agy` shards fail auth in headless Cloud Build | `cloud auth check` detects missing/expired creds pre-flight; primary `api-key` headless mode sets `GEMINI_API_KEY` + `.gemini/antigravity-cli/settings.json` (`{"modelProvider": "gemini"}`) verified by `Dockerfile.agy` smoke test; `--cloud-hybrid-local antigravity` runs `agy` locally while dispatching `claude`/`codex` remotely. |
| Long-lived `CLAUDE_CODE_OAUTH_TOKEN` or `agy` token expires mid-sweep | Remote shard fails auth or stalls | `cloud auth check` inspects token presence/IAM before dispatch; containers enforce bounded auth timeout and fail fast (`FAILED` shard status, zero 600s hang). |
| Untrusted agent code reads its own credential files or environment variables | In-container credential exfiltration to agent output/logs | Each shard mounts strictly one harness secret (`SWE_AI_BENCH_CREDENTIAL_ENVELOPE_JSON`), `entrypoint.sh` unsets transport secrets, sets `HOME`/`CODEX_HOME` in `0700`/`0600` `/dev/shm/swe-ai-bench-creds` (and prefers `vertex-adc` / API key isolation), and `TRAP EXIT` wipes `/dev/shm/swe-ai-bench-creds`; zero secrets uploaded to GCS. |
| Cloud Build regional concurrent build quota exhausted by large sweep | Shards rejected with `RESOURCE_EXHAUSTED` | Cap concurrent Cloud Build jobs via `--cloud-max-parallel` (default `10`, max `50`) and batch tasks evenly across uniform machine classes rather than spawning `tasks x configs` unthrottled builds. |
| Truncated `git bundle` omits lightweight tags or annotated base refs needed by `go test` / setuptools-scm | Build fails inside `WorktreeSandbox` due to missing git metadata | Create ephemeral `refs/swe-ai-bench/base/<task_id>` refs (cleaned up in `try/finally`) plus ancestor-verified `refs/tags/<t>` (`git merge-base --is-ancestor`), verify via `git bundle verify`, and assert future commit SHAs are absent in tests. |
| Gemini Interactions API unreachable during tag release notes generation | GitHub Release missing changelog notes | `scripts/release_notes.py` falls back deterministically to categorized conventional commits (`HTTP_TIMEOUT_S=60`, `2` retries) so releases never fail on LLM availability. |
| Untrusted `claude` agent probes local LiteLLM proxy or `Finalizer` GitHub dispatch PAT exposed to workers | Sidecar misuse or unauthorized `repository_dispatch` trigger | Bind LiteLLM strictly to loopback `127.0.0.1:4000` (health-checked pre-run, stopped on `EXIT`); bind `swe-ai-bench-gh-dispatch` strictly to the `E2_MEDIUM` Finalizer job (never attached to agent shards). |
| Spoofed `repository_dispatch` payload or XSS in rendered GitHub Pages site | Arbitrary GCS reads or DOM injection on public site | `pages.yml` validates `sweep_id` against `^[a-z0-9_-]{8,64}$` and constructs GCS paths strictly from configured `secrets.GCP_BUCKET` + validated `sweep_id`; `site.py` renders snapshot strings exclusively via DOM `textContent`/`createElement` (zero `innerHTML`) with strict Content-Security-Policy meta headers. |

---

## 6. Policy, Security & Quality Constraints

Explicit evaluation against `.agents/skills/secure-api-design/checklist.md` (and repository policies):

- **SEC-01**: `pass` — No HTTP server/public endpoints added; GitHub workflows and GCP calls require OIDC WIF, scoped GitHub App token / PAT, or `gcloud` IAM authentication; LiteLLM sidecar binds strictly to `127.0.0.1:4000` inside ephemeral worker containers.
- **SEC-02**: `pass` — Cloud Build and GCS operations check caller project/bucket IAM scope explicitly in pre-flight, bind strictly one `CredentialEnvelope` per agent shard, and isolate `swe-ai-bench-gh-dispatch` solely to the `E2_MEDIUM` Finalizer.
- **SEC-03**: `pass` — New JSON schemas (`CredentialEnvelope`, `ShardStatus`, `HarnessVersionMatrix`, `ShardManifest`, `FinalizerManifest`, `LeaderboardSnapshot`) use `additionalProperties: false`; `MatrixEntry` additions validate against `_ALLOWED_MATRIX_KEYS`.
- **SEC-04**: `pass` — Release publishing and `:latest` image promotion require explicit pre-flight verification (`make verify && make eval` and candidate container smoke tests) and fail closed by default.
- **SEC-05**: `N/A` (CLI tool & CI workflow with zero multi-tenant database queries; sweep IDs scope GCS prefixes `gs://<bucket>/sweeps/<sweep_id>/`).
- **SEC-06**: `pass` — Credentials are stored in Secret Manager or minted via OIDC/GitHub App tokens, never passed in URLs; pre-flight validates OAuth/secret availability.
- **SEC-07**: `pass` — Strict JSON schema + regex allowlist validation on CLI `--sweep-id`, `--cloud-project`, `--cloud-bucket`, `--cloud-machine-type`, `--cloud-registry`, `--cloud-image-tag`, and dispatch `sweep_id` inputs.
- **SEC-08**: `pass` — Bounded inputs on `CredentialEnvelope.files` (`maxItems: 8`, `content_b64 <= 65536`), `ShardStatus`, `LeaderboardSnapshot`, `--cloud-max-parallel` (`1..50`), and HTTP release-note fetches.
- **SEC-09**: `pass` — All `gcloud`, `git`, and container entrypoint invocations use `shell=False` argv arrays (`subprocess.run([...])`); `release-notes.yml` validates `$TAG` and `pages.yml` validates `sweep_id` with regex before execution.
- **SEC-10**: `pass` — `CredentialEnvelope.files[].rel_path` enforces strict relative path normalization & exact allowlist (no `..`, no `/`, no symlinks); GCS artifact downloads confine paths inside `<output_dir>/runs/` using `.resolve().relative_to(...)`.
- **SEC-11**: `pass` — Scripts only call allowlisted HTTPS endpoints (`https://generativelanguage.googleapis.com`, `https://registry.npmjs.org`, `https://antigravity.google`, `https://storage.googleapis.com`, `https://cloudbuild.googleapis.com`, `https://api.github.com`, `https://github.com`) plus container-local GCE Metadata ADC (`http://metadata.google.internal`) and loopback LiteLLM (`http://127.0.0.1:4000`); arbitrary user URLs are rejected.
- **SEC-12**: `pass` — Standard-library `json.loads` / `tarfile` path-safety extraction only (`filter="data"` in Python 3.14); static site JS renders strictly via DOM text nodes (`createElement`/`textContent`, zero `innerHTML`) with strict Content-Security-Policy meta headers.
- **SEC-13**: `N/A` (No HTTP server endpoints; outbound API calls and Cloud Build submissions are client-bounded by `--cloud-max-parallel` and `HTTP_RETRIES=2`).
- **SEC-14**: `pass` — Outbound `urllib` calls (`release_notes.py`, `check_harness_versions.py`, `cloud_worker.py` GCS ADC) enforce `timeout=60s` and bounded `<= 2` retries; `gcloud`, LiteLLM health-check, and container smoke checks enforce explicit timeouts.
- **SEC-15**: `N/A` (No interactive consumer signup/login/checkout flows; GitHub Actions workflows enforce branch-scoped `concurrency` groups).
- **SEC-16**: `pass` — Zero hardcoded secrets, tokens, GCP project IDs/buckets/registries/SA emails, or workstation paths (`/Users/...`) in tracked files or public workflow logs; all GCP coordinates reside in GitHub `secrets.GCP_*`, Secret Manager, or GCP OIDC WIF, and `cloud_finalizer.py` scrubs registry prefixes to `harness-<harness>@sha256:<digest>` before publishing `LeaderboardSnapshot`.
- **SEC-17**: `pass` — `cloud auth set` suppresses secret echo, `entrypoint.sh` disables command tracing (`set +x`) around credential writes and wipes `/dev/shm` + LiteLLM PID on `EXIT`, `release_notes.py` strips paths/secrets before output, and live drills supply GCP project/bucket strictly via runtime CLI flags or untracked shell env vars.
- **SEC-18**: `N/A` (No user PII stored; benchmark telemetry stores repo SHAs, tool/model names, and pass/cost metrics only).
- **SEC-19**: `pass` — All GCS, Artifact Registry, Secret Manager, GitHub API, and Gemini API transports enforce TLS `>= 1.2` (`https://` / `gs://`); only container-internal loopback (`127.0.0.1`) and GCE metadata link-local use HTTP; Secret Manager encrypts secrets at rest with GCP KMS.
- **SEC-20**: `N/A` (No browser session cookies or CORS endpoints introduced).
- **SEC-21**: `pass` — CLI uses unified deterministic exit codes (`0` success, `1` runtime failure, `2` config/auth validation error) without leaking secret material in error text.
- **SEC-22**: `pass` — Every remote run records `cloud_build_id`, `execution_backend`, `cloud_machine_type`, `harness_image@sha256`, and `harness_version` in `results.jsonl` and `LeaderboardSnapshot`; release artifacts emit SPDX SBOM and SLSA provenance attestations.
- **SEC-23**: `N/A` (No versioned REST/gRPC API routes; `CredentialEnvelope.schema_version` `"1"`, `ShardManifest.schema_version` `"1"`, `FinalizerManifest.schema_version` `"1"`, `LeaderboardSnapshot.schema_version` `"1"`, unchanged local `HARNESS_SCHEMA_VERSION` `"2026-12-12.v1.6"`, and CLI `--version` are explicitly documented in §3.3–§3.4).
- **SEC-24**: `pass` — Core Python package retains zero third-party runtime dependencies (`dependencies = []` on Python `3.14`); third-party GitHub Actions, Docker base images, LiteLLM container venv, and Syft/attestation steps validate responses and verify SHA-256 checksums before use.

Quality Checkboxes:
- [x] **Authentication, Secret Isolation & Zero Leaks (`SEC-01..24`)**: Evaluated completely above (`pass` / `N/A` with rationale); zero hardcoded secrets or workstation paths.
- [x] **Anti-Contamination & Fairness**: Truncated `git bundle` contains zero future commits; remote shards run one harness per uniform VM class with resolved `@sha256` digest provenance.
- [x] **Release & Promotion Safety**: Releases fail closed on `make verify && make eval`; `:latest` container tags promote only after smoke tests pass.
- [x] **Backward Compatibility**: Local `--backend local`, existing `matrix.json`, and legacy `results.jsonl` decoding remain unchanged.

---

## 7. Adversarial Review & Sign-Off (Two-Phase Delivery Plan)

- **Planned Stage 2b Implementation Split** (authorized once this spec is approved):
  - **Phase 1 (`2026-12-13-cloud-build-remote-runner-and-prebaked-harnesses-phase-1-plan.md`)**: Automated `v1.8.0` release pipeline, polyglot non-root `Dockerfile.base` + `mise` + Unix/agent tools + `Dockerfile.{claude,codex,agy}` (LiteLLM sidecar in `claude`), `--target-dockerfile` + `--cloud-image-tag`, Secret Manager CLI, stdlib GCS ADC transport, Cloud Build remote runner + `E2_MEDIUM` Finalizer.
  - **Phase 2 (`2026-12-13-cloud-build-remote-runner-and-prebaked-harnesses-phase-2-plan.md`)**: Pinned public OSS Python & Go suites (`benchmarks/suites/{python,go}/`), `benchmarks/litellm-models.yaml`, 6-config `benchmarks/leaderboard-matrix.json`, async `leaderboard-bench.yml` trigger, `swe-ai-bench site build`, and `pages.yml` (`actions/deploy-pages@v4`).
- **Spec Gate Verdict**: [x] PASSED by `adversarial-review` (Expanded Pass 1 -> 5 fixes -> Pass 2 PASS)
- **Sign-off**: [x] Approved by @cc4i on 2026-12-13 (mirrors front matter)
- **Ready for Stage 2b (Plan)**: `docs/plans/2026-12-13-cloud-build-remote-runner-and-prebaked-harnesses-phase-1-plan.md` & `-phase-2-plan.md` (approved — ready for Stage 2b Plan)
