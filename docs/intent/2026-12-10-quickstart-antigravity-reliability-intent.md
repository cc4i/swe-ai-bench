---
slug: quickstart-antigravity-reliability
kind: intent
status: accepted
---

# Intent: Quickstart & Antigravity Reliability

**Author**: @cc4i  
**Date**: 2026-12-10  
**Target Milestone**: v1.1.0  
**Defect Classification**: Contract-changing (updates CLI error behavior, adapter invocation/defaults, mined task artifacts, pricing aliases, and report output; requires Stage 2a `spec-architect` after acceptance)

---

## 1. Problem Statement
*End-to-end validation of the `README.md` Quickstart against a real external polyglot Git repository (`Python` + `TypeScript` monorepo with a repository-local `.venv`) using the `antigravity` (`agy`) adapter exposed functional blockers, broken telemetry/monitoring, inverted cost reporting, and onboarding friction.*

- **Current State (Verified Reproductions — Observed vs. Expected)**:
  1. **Invalid default/example `agy` model slugs**:
     - *Command*: `agy -p "<prompt>" --model claude-opus-5-5 --dangerously-skip-permissions` (as configured in `examples/matrix.example.json` and `DEFAULT_MATRIX`).
     - *Observed*: Exits `1` (`error: invalid model selection: model claude-opus-5-5 is not recognized`). `gemini-4-neon` silently maps to `gemini-4-neon-medium` without documenting effort tiers.
     - *Expected*: Documented example and default `agy` model slugs are valid against `agy models` (e.g. `opus-5.5-high`, `gemini-4-neon-high`) or clearly distinguish harness-specific slugs (`agy` vs. `claude-code`).
  2. **Worktree `.venv` removed before verification `test_cmd` runs**:
     - *Command*: `swe-ai-bench run --repo <target-repo> ... --test-cmd "pytest -q"` or `--test-cmd ".venv/bin/pytest ..."` on a repo whose `pytest` lives in `<target-repo>/.venv/bin/`.
     - *Observed*: The sandbox symlinks `<worktree>/.venv -> <repo>/.venv` on entry, then deletes the symlink during diff capture before applying `test_patch.diff` and running `test_cmd`. Both `pytest -q` and `.venv/bin/pytest` fail with `[Errno 2] No such file or directory`.
     - *Expected*: Repository-local `.venv` tooling remains usable during verification without leaking `.venv` into diff/churn metrics, and Quickstart explains how to run verification tests when `pytest` is installed in a target repo virtualenv.
  3. **Silent fallback on nonexistent `--matrix` path**:
     - *Command*: `swe-ai-bench run ... --matrix missing-file.json`.
     - *Observed*: Silently ignores the missing path and executes `DEFAULT_MATRIX`.
     - *Expected*: Passing an explicit `--matrix` path that does not exist fails fast with a clear error message.
  4. **Plain-text `agy` invocation and lost telemetry on timeout**:
     - *Command*: `swe-ai-bench run ... --matrix <agy-matrix.json>` (`opus-5.5-high` vs. `gemini-4-neon-high`).
     - *Observed*: The `antigravity` adapter invokes `agy` in default `text` mode rather than structured JSON output, and timed-out runs killed at `--timeout` emit no final stdout summary. Recorded telemetry collapsed to floor heuristics (`250/80` tokens, `turns = files_edited`), while actual session transcripts showed `166,873/27,543` tokens (`17` steps) and `128,250/21,355` tokens (`15` steps).
     - *Expected*: `agy` runs capture real token usage, turn counts, and conversation IDs from structured output and fall back to the active session transcript when a run times out before printing final stdout.
  5. **Wrong default brain directory for `agy` CLI live streaming and `monitor`**:
     - *Command*: `swe-ai-bench run ...` and `swe-ai-bench monitor --no-follow` without setting `ANTIGRAVITY_BRAIN_DIR`.
     - *Observed*: Live progress and `monitor` inspect `~/.gemini/antigravity/brain` (and list non-conversation folders such as `tempmediaStorage`), while `agy` writes transcripts to `~/.gemini/antigravity-cli/brain`. Live streaming stayed at `Agent running... (steps=0)` and `LIVE_STATUS.md` stayed at `0 steps` for the full run; transcript-based telemetry lookup also missed the session.
     - *Expected*: Default brain discovery locates active `agy` CLI sessions cleanly (ignoring non-conversation directories), and `ANTIGRAVITY_BRAIN_DIR` override behavior is clearly documented where `run` and `monitor` are introduced.
  6. **Pricing key mismatch inverts Opus vs. Gemini cost**:
     - *Command*: Benchmark run with `opus-5.5-high` vs. `gemini-4-neon-high`.
     - *Observed*: `opus-5.5-high` fails to match `claude-opus-5.5` (`$4/$20` per 1M) and falls back to `default` (`$2.50/$10.00`), whereas `gemini-4-neon-high` matches `gemini-4-neon` (`$3.00/$15.00`). On identical token counts (`250/80`), `opus-5.5-high` was priced lower (`$0.0014`) than `gemini-4-neon-high` (`$0.0019`), misallocating the Lowest-CPRT badge.
     - *Expected*: Standard `agy` short model slugs (such as `opus-5.5-*`) resolve to their intended pricing tier instead of silently falling back to `default`.
  7. **Transcript tool-call inspection misses `Path` key**:
     - *Command*: Inspecting `agy` session transcripts for file-navigation telemetry.
     - *Observed*: `agy` records file paths under `"Path"` (capital `P`) for file read/edit/write tool calls, which is omitted from transcript parsing, causing read-only file inspections to be dropped and `file_relevance_precision` to inflate to `1.00`.
     - *Expected*: File-navigation metrics accurately count files opened via `agy` tool calls.
  8. **Quickstart installation and `.gitignore` friction**:
     - *Command*: Following `README.md` Installation (`pip install -e .`) and Quickstart (`--output bench-tasks`, `--output-dir bench-results`).
     - *Observed*: Environments with `python3` + `uv` and no global `pip` fail the first install command; writing to `bench-tasks/` and `bench-results/` leaves untracked dirty files in git because `.gitignore` only ignores `.eval/` and `.evals/`.
     - *Expected*: Installation guidance covers virtualenv/`uv`/direct-module execution cleanly, and Quickstart default output paths do not dirty a clean clone of `swe-ai-bench`.
  9. **`mine-tasks` missing `meta.json` and unclear monorepo workflow**:
     - *Command*: Quickstart Step 2 (`mine-tasks`) followed by Step 4 (`report --tasks-dir ...`).
     - *Observed*: Step 4 advertises regenerating reports "with task metadata", but `mine-tasks` never writes `meta.json`, so reports render placeholder titles/files (`Task 003 ...`, `Target repository source files`). On polyglot monorepos, `mine-tasks` mixes backend and frontend commits with no `test_cmd.txt` or guidance on filtering/curating single-line commit prompts.
     - *Expected*: `mine-tasks` populates meaningful task metadata (`meta.json`) from commit context so Step 4 immediately renders descriptive reports, and Quickstart documents monorepo `test_cmd.txt` and prompt curation expectations clearly.
  10. **Reports conceal timed-out runs and hardcode zero-regression copy**:
      - *Command*: `swe-ai-bench report` on runs where `timed_out: true` (and `pass_at_1: true` via timeout-pass) or where regressions occur.
      - *Observed*: `report.md` and `report.html` show no timeout indicator on leaderboard or per-task rows; the HTML Angle 2 hero callout hardcodes `0 regressions` regardless of actual `total_regressions`.
      - *Expected*: Timed-out runs are clearly surfaced in Markdown and HTML reports, and HTML Angle 2 copy reflects the winner's actual regression count.

- **User Pain / Friction**: A new user following `README.md` Quickstart against an external repository hits immediate errors on model names and test commands, receives broken/misleading token, turn, precision, and cost numbers for `agy` runs, sees zero live progress, and gets placeholder task metadata and untracked directories.
- **Impact & Urgency**: High — `README.md` Quickstart and `AntigravityAdapter` (`agy`) are the primary advertised onboarding path for v1.0.0.

---

## 2. Proposed Outcome
*What does success look like when this is completed?*

- **Working End-to-End Quickstart**: Following `README.md` from a fresh checkout against an external repository (including Python repos using a local `.venv`) works without silent failures, broken example model slugs, or dirtying the `swe-ai-bench` working tree.
- **Accurate `agy` Telemetry, Live Progress & Pricing**: `antigravity` / `agy` runs stream live steps in stdout/`LIVE_STATUS.md`, appear in `swe-ai-bench monitor`, record real token usage, turn counts, and file-inspection precision (including on timed-out runs), and map `agy` model slugs accurately in `MODEL_PRICING_PER_1M`.
- **Fail-Fast CLI & Reliable Verification Sandbox**: Missing explicit `--matrix` files error immediately, and target-repository `.venv` environments remain usable when running `test_cmd` without polluting diff stats.
- **Truthful, Informative Reports**: `mine-tasks` emits task metadata (`meta.json`) consumed by `report --tasks-dir`, reports visibly flag timed-out runs, and HTML Angle 2 summary text renders actual regression counts dynamically.

---

## 3. Affected Users & Systems
*Who interacts with this change and which systems are touched?*

- **Target Personas / Users**: Developers, benchmark operators, and evaluators running `swe-ai-bench` locally or in CI with `agy`, `claude`, or custom CLI harnesses across arbitrary Git repositories.
- **Affected Systems / Services**:
  - Core CLI, runner, sandbox, adapter, miner, telemetry, and report modules (`src/swe_ai_bench/`)
  - Automated unit and integration test suite (`tests/`)
  - Public onboarding docs, examples, and ignore rules (`README.md`, `examples/matrix.example.json`, `.gitignore`)
- **Third-Party Dependencies**: None added (remains pure Python 3.10+ standard library).

---

## 4. Constraints & Boundaries
*What must NOT change? What constraints must be respected?*

- **Security & Privacy**: Zero private repository names, local workstation paths, internal codenames, or credentials in tracked code, docs, tests, or examples.
- **Anti-Gaming Isolation**: Preserve `Snapshot-Patch-Verify` guarantees — diff/churn stats must still be measured strictly before applying `test_patch.diff`, and `.venv` must never be counted in `lines_added`/`lines_deleted`/`edited_files`.
- **Zero External Dependencies**: No runtime PyPI dependencies added to `pyproject.toml`; `make verify` remains fully offline and fast.
- **Backward Compatibility**: Existing `results.jsonl` records (v1.0.0 schema), `claude-code`/`claude` adapter behavior, `CommandTemplateAdapter` placeholders, and `ANTIGRAVITY_BRAIN_DIR` override support must continue working.
- **Out of Scope**:
  - Automatic LLM-based rewriting/enrichment of mined commit prompts (users curate sparse commit prompts manually when needed).
  - Automatic multi-language test-runner synthesis (e.g., auto-generating `vitest` + `pytest` composite commands in `mine-tasks`); only clear documentation and optional guidance are in scope unless explicitly expanded.
  - Parallel/concurrent execution of matrix cells or changing the Dual-Angle scoring weights.

---

## 5. Open Questions & Assumptions
*Resolved by @cc4i on 2026-12-10 prior to Stage 2a Spec:*

1. **Brain Directory Default vs. Auto-Discovery (Resolved)**: Scan **both** `~/.gemini/antigravity-cli/brain` and `~/.gemini/antigravity/brain` when `ANTIGRAVITY_BRAIN_DIR` is unset.
2. **Timeout-Pass Semantics (Resolved)**: Keep existing `pass_at_1` timeout-pass semantics and add a visible timeout badge in Markdown and HTML reports.
3. **Quickstart Output Paths (Resolved)**: Keep `bench-tasks` and `bench-results` in `README.md` Quickstart and add `bench-tasks/` and `bench-results/` to `.gitignore`.
4. **Assumption**: `agy` CLI continues to support `--output-format json` and writes JSONL step transcripts under `<brain-dir>/<conversation_id>/.system_generated/logs/transcript.jsonl`.

---

## 6. Approval & Handover
- **Product Owner Review**: [x] Accepted by @cc4i on 2026-12-10
- **Ready for Stage 2a (Spec)**: `docs/specs/2026-12-10-quickstart-antigravity-reliability-design.md`
