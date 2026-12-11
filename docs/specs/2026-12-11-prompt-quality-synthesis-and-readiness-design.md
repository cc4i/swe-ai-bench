---
slug: prompt-quality-synthesis-and-readiness
kind: spec
status: approved
approved_by: "@cc4i"
approved_on: 2026-12-11
---

# Spec: Prompt Quality Synthesis and Readiness

**Linked Intent**: [`2026-12-11-prompt-quality-synthesis-and-readiness-intent.md`](../intent/2026-12-11-prompt-quality-synthesis-and-readiness-intent.md)  
**Author**: Architect (with @cc4i)  
**Date**: 2026-12-11  

---

## 1. Overview & Scope
*Functional and technical specification derived from the accepted intent artifact.*

- **Summary**: Implement a pure-stdlib **Hybrid 3-Layer Prompt Quality Pipeline** across `swe-ai-bench` that improves deterministic task-mining contract extraction (`src/swe_ai_bench/miner.py`), adds readiness tiering and pre-run guards (`src/swe_ai_bench/models.py`, `src/swe_ai_bench/miner.py`, `src/swe_ai_bench/runner.py`, `src/swe_ai_bench/cli.py`), and provides an opt-in, filesystem-isolated issue-style prompt synthesizer with automated anti-leakage and contract-coverage verification (`src/swe_ai_bench/refiner.py`, `src/swe_ai_bench/cli.py`).
- **Target Users**:
  - Benchmark curators mining repeatable SWE suites from local git repositories (`mine-tasks --require-ready`) and auditing synthesized prompts (`prompt.raw.md` vs. `prompt.md`).
  - Evaluation engineers running multi-model / cross-tool matrices who want early visibility into underspecified prompts (`run` warning) or strict budget protection (`run --strict-tasks`).
  - Technical leaders relying on leaderboard pass rates that measure coding skill rather than hidden-contract guesswork.
- **In Scope**:
  - **Layer 1 (Offline Deterministic Contract Extraction in `src/swe_ai_bench/miner.py`)**:
    - Enclosing merge/PR body harvest via git DAG earliest-enclosing-merge lookup (`rev-list --ancestry-path --merges` intersected with `--first-parent --merges`, verifying `<sha>` is not an ancestor of `M^1`, then reading `M`'s body) when a non-merge commit's stripped body is empty, filtering trailers, verification stats, and boilerplate merge headers.
    - Expanded `_extract_expected_interfaces_with_docs()` (and backward-compatible `_extract_expected_interfaces()`) covering exported Python constants/enums/annotated class fields (both new and existing classes) and exported Go/TypeScript/JavaScript/Rust/Java/Kotlin/C# constants, enums, types, and struct/interface fields, plus single-paragraph leading doc-comments (max 140 chars, zero function bodies), with graceful `src_diff`-only fallback when `_git_show_file()` returns `None`.
    - Parameter-aware non-Python suppression (`_non_py_signature_fully_mentioned()`) fixing bare-name suppression in `miner.py:839`.
    - Deterministic extraction of test-referenced CLI flags (`_extract_test_cli_flags()`) surfaced under `## Expected CLI Flags` when absent from commit text, and deterministic extraction of high-signal behavioral literals (`_extract_test_contract_literals()`) for readiness assessment.
  - **Layer 2 (Opt-In Issue-Style Prompt Refinement in `src/swe_ai_bench/refiner.py` & `src/swe_ai_bench/cli.py`)**:
    - Standalone `swe-ai-bench refine-tasks` CLI subcommand reusing `create_adapter()` (`AntigravityAdapter`, `ClaudeCodeAdapter`, `CodexAdapter`, `CommandTemplateAdapter`) with zero new third-party dependencies.
    - Strict isolation inside a fresh empty `tempfile.TemporaryDirectory()` (zero `.git`, zero repo files, zero `ground_truth.diff` on disk; `stream_progress=False`, `concurrent_mode=False`).
    - Zero-ground-truth-body prompt assembly using only commit subject/body, target scope directories, `test_patch.diff`, and deterministically extracted public signatures and doc-comments.
    - Deterministic Markdown extraction across single-JSON, JSONL stream, Antigravity transcript fallback, and plain-text stdout formats.
    - Automated Post-Synthesis Verification Gate (`verify_synthesized_prompt()`): Anti-Leakage check (test filenames, test functions, newly added private/unexported symbols, `>= 6`-token normalized implementation-body code-shingle overlap, workstation home-directory/git path leakage), 6-Section Structure check, and Public Contract Coverage check.
    - Bounded retries (`--max-retries`, default `1`, range `0..3`), atomic backup preserving original `prompt.raw.md` across re-refinements, `prompt.rejected.md` forensic write on final failure, and `meta.json` metadata stamping.
  - **Layer 3 (Prompt Readiness Tiering & Pre-Run Guard across `models.py`, `miner.py`, `runner.py`, `cli.py`)**:
    - Additive `meta.json` fields (`prompt_quality`, `prompt_gaps`, `prompt_source`, `prompt_synthesizer`) and additive `TaskSpec` fields (`prompt_quality="unknown"`, `prompt_gaps=[]`) with 100% backward compatibility for legacy task folders.
    - `mine-tasks --require-ready` filter (`MineConfig.require_ready`, `"prompt_not_ready"` in `REJECTION_REASON_KEYS`) and `Quality` column in `_format_mining_summary()`.
    - `run` pre-flight readiness check (`assess_suite_readiness()` / `format_readiness_warning()`): loud `[Warning]` to `stderr` by default (proceeding for backward compatibility) and `--strict-tasks` fail-fast exit code `2` before instantiating any worktree, adapter, or API call.
    - Unit and integration tests plus updates to `README.md` and `docs/FEATURE-MAP.md`.
- **Out of Scope**:
  - Phase 2 telemetry collectors and any changes to `BenchmarkRunRecord` or `results.jsonl` schemas.
  - External GitHub/GitLab API calls or network scraping during `mine-tasks`.
  - Silent or chained LLM calls inside `mine-tasks` or `run`.
  - Verbatim dumping of internal repository `docs/plans/` checklists or full design docs into `prompt.md`.
  - Changes to `WorktreeSandbox`, test-patch verification execution semantics, or `report.py` scoring formulas.

### Author-Decides Resolutions (Zero Open Decisions)

All five open questions from Intent §5 are resolved explicitly below:

1. **Single-Release Delivery of All 3 Layers**: Deliver Layer 1 (offline deterministic extraction), Layer 3 (readiness tiering and run guards), and Layer 2 (decoupled `swe-ai-bench refine-tasks`) together in `v1.5.0`. Layer 1 and Layer 3 require zero model calls; Layer 2 builds directly on Layer 1's extractors and Layer 3's `meta.json` fields.
2. **Standalone `refine-tasks` Subcommand (No Chained LLM Flag in `mine-tasks`)**: Prompt synthesis is invoked strictly through `swe-ai-bench refine-tasks`. `mine-tasks` stays 100% deterministic and offline, enforcing clean separation between commit mining and human-auditable prompt synthesis.
3. **Bounded Retry Policy & Exact CLI Exit-Code Contract**:
   - `--max-retries` defaults to `1` with valid integer bounds `0..3` (`total_attempts = 1 + max_retries`, max 4 attempts per task).
   - Each retry appends deterministic validation feedback naming the previous attempt's violation codes and missing public contracts (never pasting `ground_truth.diff` code).
   - On final failure after all attempts: preserve existing `prompt.md` untouched (and do not create or overwrite `prompt.raw.md`), atomically write the rejected draft and violation list to `<task_dir>/prompt.rejected.md`, preserve `meta.json` completely unchanged if prior `prompt_quality == "ready"` (otherwise ensure `prompt_quality: "needs_review"` without stamping `prompt_source: "synthesized"`), and continue processing remaining targeted tasks.
   - **Exact `refine-tasks` CLI exit codes**:
     - `2`: Configuration/validation error (missing `--tasks-dir`, empty `--model` when not `--dry-run`, mutually exclusive `--command-template` and `--argv`, invalid `--max-retries` outside `0..3`, invalid `--timeout` outside `1..86400`, unsafe/traversal or non-existent `--task-id`, unsupported `--tool`).
     - `0`: `--dry-run`, OR zero tasks targeted/needed (e.g., all tasks skipped by `--only-needs-review`), OR all attempted tasks succeeded, OR partial success (`refined_count >= 1`) when `--fail-on-error` is not set.
     - `1`: `--fail-on-error` is set and `failed_count >= 1`, OR all attempted tasks failed (`attempted_count > 0 and refined_count == 0`).
4. **Default `run` Pre-Flight Warning vs. `--strict-tasks` Fail-Fast**:
   - Default `swe-ai-bench run` evaluates loaded tasks via `assess_suite_readiness(tasks)`. Tasks with `prompt_quality == "needs_review"` trigger a prominent `[Warning]` written to `sys.stderr` listing every affected task ID, its `prompt_gaps`, and the remediation command (`swe-ai-bench refine-tasks --tasks-dir <dir> --only-needs-review`), then execution proceeds normally.
   - Passing `--strict-tasks` to `swe-ai-bench run` (or `strict_tasks=True` to `BenchmarkOrchestrator`) fails fast before creating any `WorktreeSandbox` or calling any adapter, writing `Error: ...` to `sys.stderr` and exiting `2` (`ValueError` in Python API).
   - Legacy task folders missing `meta.json` or missing `prompt_quality` load as `prompt_quality = "unknown"` and `prompt_gaps = []`, which neither warns nor blocks `--strict-tasks`.
5. **Deterministic High-Signal Literal vs. Fixture Heuristic (`_extract_test_contract_literals()`)**:
   - Inspect only added lines (`+`, excluding `+++`) of `test_code_diff`.
   - Exclude comment lines (`#`, `//`, `/*`, `*`), import/package lines, test-case declaration/title lines (`def test_`, `func Test`, `t.Run(`, `it(`, `test(`, `describe(`), and test failure diagnostic lines (`t.Fatal`, `t.Fatalf`, `t.Error`, `t.Errorf`, `pytest.fail`, `self.fail`, `assert.Fail`, `fail(`).
   - Extract two deterministic literal classes (deduplicated, first-seen order, capped at 15):
     1. **Version literals**: quoted strings matching `\bv\d+\.\d+(?:\.\d+)?(?:-[A-Za-z0-9._-]+)?\b` on assertion/comparison lines.
     2. **Multi-word behavioral phrases**: quoted strings (`"..."` or `'...'`, length `6..80` chars) appearing on assertion/comparison lines (`assert`, `Equal`, `Contains`, `Match`, `expect(`, `toBe`, `toEqual`, `toContain`, `Error()`, `strings.Contains`, `strings.EqualFold`, `==`, `!=`, ` in `) that contain at least 2 space-separated alphabetic words (with at least 1 word of length `>= 3`), excluding strings with format specifiers (`%s`, `%v`, `%d`, `%w`, `%q`, `%+v`, `{}`, `{0}`), URLs (`http://`, `https://`), or filesystem paths (`/` with extensions or `./`).
   - CLI flags (`_extract_test_cli_flags()`) are extracted separately across non-comment, non-diagnostic added lines of `test_code_diff` via `(?<![A-Za-z0-9_-])--[a-z][a-z0-9-]*[a-z0-9](?:=(?:true|false))?(?![A-Za-z0-9_-])` (min flag name length 2 after `--`, no trailing hyphen, capped at 10).
   - **Deterministic `prompt_gaps` and `prompt_quality` computation**:
     - Start with `gaps = []`.
     - If `"sparse_commit_message"` in `warnings`, append `"sparse_commit_message: commit and enclosing merge have no descriptive body"`.
     - For each flag in `test_cli_flags` absent from `prompt_text` (exact token boundary check), append `f"missing_cli_flag: {flag}"`.
     - For each literal in `test_contract_literals` absent from `prompt_text` (case-insensitive substring match for multi-word phrases, exact match for version strings), append `f"missing_test_literal: {literal}"`.
     - Cap `prompt_gaps` at 10 entries. Set `prompt_quality = "ready"` if `len(prompt_gaps) == 0`, else `"needs_review"`.

### Preserved Invariants vs. Intentional Contract Updates

- **Strictly Preserved Invariants**:
  - `BenchmarkRunRecord` and `results.jsonl` remain 100% unchanged. Because `BenchmarkOrchestrator._compute_run_content_hash()` hashes `build_agent_prompt(task.prompt, effective_timeout)`, refining `prompt.md` automatically invalidates stale cached runs without changing `HARNESS_SCHEMA_VERSION`.
  - `GitTaskMiner.mine_tasks()` and `mine_tasks_with_summary()` default behavior stays 100% offline with zero LLM subprocesses.
  - Python `_py_signature_fully_mentioned()` continues suppressing Python signatures when both symbol name and every parameter name appear in `commit_text`.
  - `_truncate_signature_header()` continues stripping RHS expressions after top-level `=`, `{`, or `;` so no implementation formulas or secret values leak during Layer 1 extraction.
  - `load_task_catalog()` in `report.py` continues loading both legacy 10-key and v1.5.0 14-key `meta.json` files cleanly.
- **Intentional Additive Contract Updates (v1.5.0)**:
  - `meta.json` emitted by `_build_mined_meta()` expands from 10 keys to 14 keys by adding `prompt_quality`, `prompt_gaps`, `prompt_source`, and `prompt_synthesizer`. The two legacy exact-key-set assertions in `tests/test_miner_representative.py` (`test_category_and_difficulty_grading_in_meta_json`) and `tests/test_sandbox_and_miner.py` (`test_git_task_miner_writes_meta_json_with_truncation_and_first_paragraph`) must be updated to expect the 14-key v1.5.0 schema.
  - `REJECTION_REASON_KEYS` in `miner.py` adds `"prompt_not_ready"`.
  - `_format_mining_summary()` in `cli.py` adds a `Quality` column (`ready` / `needs_review`).

---

## 2. User Stories & Acceptance Criteria (Gherkin Scenarios)

### Story 1: Offline Deterministic Contract Extraction (Layer 1)
**As a** benchmark curator mining tasks from a local git repository  
**I want to** harvest enclosing merge/PR descriptions and extract exported constants, enums, struct fields, doc-comments, parameter-checked non-Python signatures, and test-referenced CLI flags offline  
**So that** raw mined prompts capture public contracts across Python, Go, TypeScript, Rust, and Java without leaking function bodies or requiring network access.

#### Scenario 1.1: Enclosing merge/PR body fills empty single-commit body
```gherkin
Given a git repository with a feature commit whose own body is empty, merged via a non-fast-forward merge commit whose body describes the behavioral change plus a "Signed-off-by:" trailer and "42 passed" stat line
When GitTaskMiner.mine_tasks_with_summary runs on that range
Then stripped_body contains the cleaned enclosing merge PR body with trailers and verification stats removed
And "sparse_commit_message" is NOT present in warnings
And meta.json records prompt_source = "mined_with_merge_pr" and prompt.md includes "## Problem Context"
```

#### Scenario 1.2: Expanded non-Python contracts and bare-name suppression fix without body leakage
```gherkin
Given a Go commit whose subject mentions bare symbol names "DefaultBottomUp" and "SupportsRef" without parameters, adds exported function signatures with single-line leading doc-comments, adds an exported const inside a const (...) block, adds an exported struct field with a JSON tag, and adds a test referencing "--check=false" and "--yes"
When GitTaskMiner.mine_tasks_with_summary runs
Then prompt.md includes "## Expected Interface" containing the full signatures of DefaultBottomUp and SupportsRef with their leading single-sentence doc-comments, the exported constant header (with RHS stripped), and the exported struct field with its tag
And prompt.md includes "## Expected CLI Flags" listing "--check=false" and "--yes"
And prompt.md contains zero function body statements and zero unexported helper names
```

#### Scenario 1.3: Python exported constants, enums, and annotated dataclass fields extracted safely
```gherkin
Given a Python commit adding a public Enum member, an annotated public dataclass field, and a top-level UPPER_CASE constant referenced in tests without appearing in the commit message
When GitTaskMiner.mine_tasks_with_summary runs
Then "## Expected Interface" includes the class field annotation, Enum member name, and constant declaration without leaking constant RHS secret values or method bodies
```

### Story 2: Opt-In Isolated Prompt Refinement & Verification Gate (Layer 2)
**As a** benchmark curator preparing a task suite for multi-model evaluation  
**I want to** run `swe-ai-bench refine-tasks` using an already-configured coding-agent CLI inside an empty temporary directory with automated anti-leakage and contract-coverage checks  
**So that** underspecified tasks become clear, fair 6-section GitHub-issue prompts while preserving `prompt.raw.md` and guaranteeing zero leakage of test names or ground-truth implementation code.

#### Scenario 2.1: Happy-path synthesis, empty tmpdir isolation, backup, and metadata stamping
```gherkin
Given a task directory containing prompt.md, meta.json (prompt_quality="needs_review"), test_patch.diff (asserting "--check=false" and "configured (not probed)"), and ground_truth.diff (adding exported ListConfiguredModels and private helper resolveDefaultEndpoint)
When "swe-ai-bench refine-tasks --tasks-dir <dir> --tool antigravity --model gemini-4-neon-medium" executes
Then the configured adapter runs with worktree_path pointing to a newly created empty TemporaryDirectory containing zero files, zero ".git", and zero ground_truth.diff
And the input prompt passed to the adapter contains the commit context, target directories, test_patch.diff, and extracted public signatures, and contains ZERO ground_truth.diff function bodies
And when the adapter returns valid JSON wrapping a leak-free 6-section Markdown prompt covering ListConfiguredModels, "--check=false", and "configured (not probed)"
Then prompt.raw.md is written atomically with the original mined prompt.md content
And prompt.md is replaced atomically with the verified 6-section prompt
And meta.json is updated atomically with prompt_quality="ready", prompt_gaps=[], prompt_source="synthesized", and prompt_synthesizer="antigravity:gemini-4-neon-medium"
And the CLI exits 0
```

#### Scenario 2.2: Anti-leakage rejection triggers bounded retry and succeeds on clean retry
```gherkin
Given a task whose ground_truth.diff introduces private helper "resolveDefaultEndpoint" and whose test_patch.diff defines "TestModelsCLI" in "cli_test.go"
When attempt 1 of refine-tasks returns a draft mentioning "cli_test.go" or "resolveDefaultEndpoint" or a 6-token code shingle copied from a ground_truth.diff function body
Then verify_synthesized_prompt rejects attempt 1 with explicit leakage_violations
And refine-tasks invokes attempt 2 (within --max-retries 1) with deterministic validation feedback naming the violation categories without exposing ground_truth.diff code
And when attempt 2 returns a clean 6-section draft covering all public contracts
Then prompt.md and meta.json are updated cleanly and no prompt.rejected.md remains on disk
```

#### Scenario 2.3: Exhausted retries preserve original prompt and write prompt.rejected.md
```gherkin
Given a task with prompt_quality="needs_review" and "--max-retries 1"
When both attempt 1 and attempt 2 fail the verification gate (or return empty/malformed output or time out)
Then original prompt.md remains byte-for-byte unchanged and prompt.raw.md is NOT created
And prompt.rejected.md is written atomically with the structured rejection reasons and last draft text
And meta.json preserves prior prompt_quality="ready" if already ready (or keeps "needs_review" otherwise) and does NOT set prompt_source="synthesized"
And if this was the only targeted task (or --fail-on-error is set), the CLI exits 1; if another targeted task succeeded and --fail-on-error is unset, the CLI exits 0
```

#### Scenario 2.4: Re-refinement preserves original prompt.raw.md and filters (--only-needs-review, --dry-run)
```gherkin
Given a tasks directory with TASK-001 (prompt_quality="ready", already having prompt.raw.md and synthesized prompt.md) and TASK-002 (prompt_quality="needs_review")
When "swe-ai-bench refine-tasks --tasks-dir <dir> --only-needs-review --model m" runs
Then TASK-001 is skipped without invoking the adapter and TASK-002 is refined
When "swe-ai-bench refine-tasks --tasks-dir <dir> --task-id TASK-001 --model m" re-refines TASK-001
Then the synthesizer reads TASK-001's prompt.raw.md as baseline input and NEVER overwrites prompt.raw.md
When "swe-ai-bench refine-tasks --tasks-dir <dir> --dry-run" runs
Then zero adapter calls occur, zero files are modified, a preview table is printed, and CLI exits 0
```

#### Scenario 2.5: Malformed adapter output, timeouts, and invalid CLI options fail deterministically
```gherkin
Given invalid CLI arguments (--max-retries 5, --timeout 0, both --command-template and --argv, missing --model without --dry-run, or --task-id "../escape")
When "swe-ai-bench refine-tasks" runs
Then the CLI prints an "Error:" message to stderr and exits 2 with zero adapter invocations
Given a configured adapter that returns non-JSON garbage missing required headings, exits 127, or exceeds --timeout
Then extract_synthesized_markdown and verify_synthesized_prompt handle it without uncaught exceptions, record the failure reason in prompt.rejected.md, and follow the bounded retry and exit-code contract
```

### Story 3: Prompt Readiness Tiering & Pre-Run Guard (Layer 3)
**As an** evaluation engineer running benchmark matrices  
**I want to** filter unready tasks during mining (`--require-ready`) and receive pre-run warnings or strict fail-fast gating in `swe-ai-bench run` (`--strict-tasks`)  
**So that** I never unknowingly waste model tokens on underspecified prompts while staying 100% compatible with legacy task suites.

#### Scenario 3.1: mine-tasks --require-ready excludes needs_review commits
```gherkin
Given a repository containing Commit A (rich body, 0 missing test literals -> prompt_quality="ready") and Commit B (empty body with asserted literal "configured (not probed)" -> prompt_quality="needs_review")
When "swe-ai-bench mine-tasks --repo <repo> --output <out> --require-ready" runs
Then Commit A is mined with prompt_quality="ready" and prompt_gaps=[]
And Commit B is excluded and rejection_counts["prompt_not_ready"] equals 1
```

#### Scenario 3.2: run emits loud warning by default and fails fast under --strict-tasks
```gherkin
Given a tasks directory containing TASK-001 (prompt_quality="ready") and TASK-002 (prompt_quality="needs_review", prompt_gaps=["sparse_commit_message: ..."])
When "swe-ai-bench run --repo <repo> --tasks-dir <dir> --strict-tasks" executes
Then stderr prints an "Error:" message naming TASK-002, its prompt_gaps, and the "swe-ai-bench refine-tasks" remediation command
And the CLI exits 2 with zero WorktreeSandbox creations and zero adapter invocations
When "swe-ai-bench run --repo <repo> --tasks-dir <dir>" executes without --strict-tasks
Then stderr prints a "[Warning]" message naming TASK-002 and execution proceeds normally
```

#### Scenario 3.3: Legacy task folders without v1.5.0 meta.json keys stay 100% compatible
```gherkin
Given a legacy task directory containing prompt.md, base_commit.txt, test_patch.diff, and either no meta.json or a legacy 10-key meta.json lacking prompt_quality
When TaskLoader.load_tasks loads the directory and "swe-ai-bench run --strict-tasks" executes
Then TaskSpec.prompt_quality equals "unknown" and TaskSpec.prompt_gaps equals []
And no readiness warning is emitted and --strict-tasks does NOT block execution
```

---

## 3. Architecture & Interface Contracts

### 3.1 System Architecture Diagram (Mermaid)

```mermaid
flowchart LR
    subgraph LocalRepo["Trust Boundary 1: Local Git Repo (Offline Read-Only)"]
        GitHist[("Git History & Diffs")]
        Miner["Layer 1: GitTaskMiner (miner.py)\nMerge/PR Harvest + Public Contracts\n+ Readiness Scorer (--require-ready)"]
        GitHist -->|"git log / diff / show"| Miner
    end

    subgraph TaskStore["Task Bundle Store (--tasks-dir)"]
        Bundle[("TASK-NNN/\nprompt.md, prompt.raw.md,\nprompt.rejected.md, meta.json,\ntest_patch.diff, ground_truth.diff")]
    end

    subgraph IsolatedRefiner["Trust Boundary 2: Isolated Opt-In Refiner (refiner.py)"]
        PromptBuilder["Zero-GT-Body Prompt Builder\n(Context + Public Sigs + test_patch)"]
        EmptyTmp["Empty TemporaryDirectory\n(0 .git, 0 repo, 0 ground_truth)"]
        Adapter["Existing CLI Adapter\n(create_adapter: agy/claude/codex/template)"]
        VerifyGate["Post-Synthesis Gate\nAnti-Leakage + 6-Section Structure\n+ Contract Coverage (max_retries 0..3)"]
        PromptBuilder -->|"synthesis prompt"| Adapter
        EmptyTmp -.->|"cwd (isolated)"| Adapter
        Adapter -->|"stdout / JSON / transcript"| VerifyGate
    end

    subgraph RunnerBoundary["Trust Boundary 3: Benchmark Execution (runner.py & cli.py)"]
        ReadyGuard["Layer 3: Readiness Guard\n(Warn default / Exit 2 --strict-tasks)"]
        Orch["BenchmarkOrchestrator\n(WorktreeSandbox + Matrix Execution)"]
        ReadyGuard -->|"ready / unknown / non-strict"| Orch
    end

    Miner -->|"atomic write prompt.md + meta.json"| Bundle
    Bundle -->|"read raw prompt, meta, test_patch, public sigs"| PromptBuilder
    VerifyGate -->|"PASS: backup prompt.raw.md + write prompt.md + stamp ready"| Bundle
    VerifyGate -->|"FAIL: write prompt.rejected.md (keep prompt.md)"| Bundle
    Bundle -->|"TaskLoader.load_tasks()"| ReadyGuard
```

### 3.2 Sequence Diagram for Complex Flows (Mermaid)

```mermaid
sequenceDiagram
    autonumber
    actor User as "Benchmark Curator"
    participant CLI as "cli.py (refine-tasks)"
    participant Refiner as "refiner.py (TaskPromptRefiner)"
    participant FS as "Task Bundle Dir"
    participant Tmp as "Empty TemporaryDirectory"
    participant Adapter as "BaseToolAdapter (create_adapter)"
    participant Gate as "verify_synthesized_prompt()"

    User->>CLI: swe-ai-bench refine-tasks --tasks-dir D --tool T --model M --max-retries 1
    CLI->>CLI: Validate flags, bounds (0..3 retries, 1..86400s), task IDs
    alt Validation error
        CLI-->>User: stderr "Error: ..." (exit 2)
    else Valid config
        CLI->>Refiner: refine_tasks(tasks_dir, config)
        loop For each targeted task_dir
            Refiner->>FS: Read prompt.raw.md (if exists) else prompt.md, meta.json, test_patch.diff, ground_truth.diff
            alt --only-needs-review and prompt_quality != "needs_review"
                Refiner->>Refiner: Record status="skipped"
            else --dry-run
                Refiner->>Refiner: Extract public contracts & record status="dry_run"
            else Synthesize with bounded retries (1 .. 1 + max_retries)
                Refiner->>Refiner: Extract public-only sigs/docs, test flags/literals, private deny-list, GT body shingles
                loop attempt = 1 .. (1 + max_retries)
                    Refiner->>Tmp: Create fresh empty TemporaryDirectory()
                    Refiner->>Adapter: execute(worktree_path=Tmp, prompt=synth_prompt, model=config.model, timeout_seconds=config.timeout_seconds, extra_env=config.env, stream_progress=False, concurrent_mode=False)
                    Adapter-->>Refiner: stdout, stderr, tool_exit_code, timed_out, transcript_path
                    Refiner->>Tmp: Destroy TemporaryDirectory()
                    alt timed_out or tool_exit_code != 0
                        Refiner->>Refiner: Fail attempt closed (do not parse partial stdout) and record error
                    else exit 0
                        Refiner->>Refiner: extract_synthesized_markdown(stdout, transcript_path)
                        Refiner->>Gate: Check Anti-Leakage + 6-Section Structure + Contract Coverage
                    end
                    alt Gate PASSED
                        Gate-->>Refiner: GateResult(passed=True)
                        Refiner->>FS: Backup prompt.md to prompt.raw.md ONLY if prompt.raw.md absent
                        Refiner->>FS: Atomic write prompt.md and remove prompt.rejected.md if present
                        Refiner->>FS: Atomic stamp meta.json (ready, gaps=[], synthesized, tool:model)
                        Note over Refiner: Break retry loop (status="refined")
                    else Gate FAILED or adapter error/timeout
                        Gate-->>Refiner: GateResult(passed=False, violations)
                        Refiner->>Refiner: Append violation feedback for next attempt (zero GT code)
                    end
                end
                opt All attempts failed
                    Refiner->>FS: Atomic write prompt.rejected.md (reasons + draft), keep prompt.md untouched
                    Refiner->>FS: Preserve meta.json if already ready, else ensure prompt_quality="needs_review"
                end
            end
        end
        Refiner-->>CLI: RefineSummary
        CLI-->>User: Summary table + exit 0 or 1 per exit-code contract
    end
```

### 3.3 Data Models & Schemas

#### Additive `meta.json` v1.5.0 Schema (14 keys)
```json
{
  "$schema": "http://json-schema.org/draft-07/schema#",
  "title": "MinedTaskMetaV15",
  "type": "object",
  "properties": {
    "short_id": { "type": "string" },
    "title": { "type": "string", "maxLength": 120 },
    "difficulty": { "type": "string", "enum": ["Easy", "Medium", "Hard"] },
    "summary": { "type": "string", "maxLength": 240 },
    "criteria": { "type": "string" },
    "files": { "type": "string" },
    "category": { "type": "string", "enum": ["bugfix", "feature", "refactor", "other"] },
    "commit_sha": { "type": "string" },
    "verified": { "type": "boolean" },
    "warnings": { "type": "array", "items": { "type": "string" } },
    "prompt_quality": { "type": "string", "enum": ["ready", "needs_review"] },
    "prompt_gaps": { "type": "array", "items": { "type": "string" }, "maxItems": 10 },
    "prompt_source": { "type": "string", "enum": ["mined", "mined_with_merge_pr", "synthesized"] },
    "prompt_synthesizer": { "type": ["string", "null"] }
  },
  "required": [
    "short_id", "title", "difficulty", "summary", "criteria", "files",
    "category", "commit_sha", "verified", "warnings",
    "prompt_quality", "prompt_gaps", "prompt_source", "prompt_synthesizer"
  ],
  "additionalProperties": true
}
```

#### Python Dataclass Contracts (Pure Stdlib)
- `src/swe_ai_bench/models.py`:
  - `TaskSpec` adds two trailing defaulted fields:
    - `prompt_quality: str = "unknown"` (values loaded by `TaskLoader`: `"ready"`, `"needs_review"`, or `"unknown"` for legacy tasks)
    - `prompt_gaps: list[str] = field(default_factory=list)`
- `src/swe_ai_bench/miner.py`:
  - `MineConfig` adds `require_ready: bool = False`.
  - `MinedCandidateSummary` adds trailing defaulted fields `prompt_quality: str = "ready"` and `prompt_gaps: tuple[str, ...] = ()`.
  - `REJECTION_REASON_KEYS` appends `"prompt_not_ready"`.
- `src/swe_ai_bench/refiner.py` (new module):
  - `REQUIRED_PROMPT_SECTIONS: tuple[str, ...] = ("## Problem Context", "## Requirements", "## Public API & CLI Contracts", "## Edge Cases", "## Acceptance Criteria", "## Target Scope")`
  - `RefineConfig` (frozen dataclass): `tool: str = "antigravity"`, `model: str = ""`, `command_template: str | None = None`, `argv: tuple[str, ...] | None = None`, `only_needs_review: bool = False`, `task_ids: tuple[str, ...] = ()`, `timeout_seconds: int = 180`, `max_retries: int = 1`, `dry_run: bool = False`, `fail_on_error: bool = False`, `env: dict[str, str] = field(default_factory=dict)`
  - `GateResult` (frozen dataclass): `passed: bool`, `leakage_violations: tuple[str, ...]`, `structure_violations: tuple[str, ...]`, `coverage_violations: tuple[str, ...]` (property `all_violations -> tuple[str, ...]`)
  - `TaskRefineResult` (frozen dataclass): `task_id: str`, `status: str` (`"refined" | "skipped" | "failed" | "dry_run"`), `attempts: int`, `prompt_quality: str`, `violations: tuple[str, ...]`, `error: str | None = None`
  - `RefineSummary` (dataclass): `tasks_dir: Path`, `tool: str`, `model: str`, `results: list[TaskRefineResult]` (properties `refined_count`, `skipped_count`, `failed_count`, `attempted_count`)

### 3.4 CLI & Module API Contracts

#### 1. Layer 1 Extraction & Readiness Helpers (`src/swe_ai_bench/miner.py`, `src/swe_ai_bench/runner.py`)
- `_harvest_enclosing_merge_body(repo_path: Path, commit_sha: str, git_env: dict[str, str], tip_ref: str = "HEAD") -> str`:
  - Derives `tip_ref` from `config.rev_range` upper ref when provided (`rev_range.rsplit("..", 1)[1].strip()` if `".."` in `rev_range` else `rev_range.strip()`), defaulting to `"HEAD"`.
  - Computes the intersection of `git -c core.quotepath=false rev-list --ancestry-path --merges <commit_sha>..<tip_ref>` and `git -c core.quotepath=false rev-list --first-parent --merges <commit_sha>..<tip_ref>` (preserving newest-to-oldest order), and selects the **oldest** (last line) merge commit `M`.
  - Verifies `<commit_sha>` was merged via a non-first-parent branch rather than committed directly to main: runs `git merge-base --is-ancestor <commit_sha> <M>^1` and returns `""` if exit code is `0` (direct-to-main commit).
  - Reads `M`'s body via `git -c core.quotepath=false log -1 --format=%b <M>` (`check=False`), strips git trailers (`_strip_git_trailers`), verification stats (`_strip_verification_stat_lines`), and default merge headers (`Merge pull request #...`, `Merge branch '...' into ...`, `See merge request ...`). Returns cleaned text or `""`.
- `_non_py_signature_fully_mentioned(sig: str, name: str, commit_text: str, mentioned_idents: set[str], enclosing_type: str | None = None) -> bool`:
  - Returns `False` if `name not in mentioned_idents`.
  - For callables (`func`, `function`, `fn`, public methods): strips optional Go receiver `(r *T)` using balanced-parenthesis scanning, then extracts the callable's parameter list using balanced-parenthesis scanning (handling nested function-typed parameters such as `fn func(T) U`) and collects non-primitive, non-modifier parameter identifiers (excluding primitives plus `self`, `cls`, `mut`, `this`, `readonly`, `public`, `private`, `protected`, `in`, `out`, `ref`, `const`). If `>= 1` parameter identifiers exist, returns `True` iff every parameter identifier is in `mentioned_idents`. If `0` parameter identifiers exist, returns `True` iff `f"{name}("` appears in `commit_text`.
  - For struct/interface fields (`enclosing_type` set): returns `True` iff both `enclosing_type` and `name` are in `mentioned_idents`.
  - For top-level constants/enums/types: returns `True` iff `name in mentioned_idents`.
- `_extract_expected_interfaces_with_docs(...) -> list[tuple[str, str]]` and `_extract_expected_interfaces(...) -> list[str]`:
  - Cap raised from `15` to `25`. `_extract_expected_interfaces_with_docs()` returns `(signature, concise_doc)` tuples (`concise_doc == ""` when no leading doc-comment exists); `_extract_expected_interfaces()` stays a backward-compatible wrapper returning `[sig for sig, _ in _extract_expected_interfaces_with_docs(...)]`.
  - `_build_prompt_text()` accepts `expected_interfaces: list[str] | list[tuple[str, str]]`: renders `` - `<sig>` `` when `concise_doc == ""` and `` - `<sig>`: <concise_doc> `` when `concise_doc != ""` (zero ambiguous colon splitting).
  - Python AST (`_collect_py_public_symbols` + `_extract_expected_interfaces_with_docs`): extracts public annotated class fields (`ast.AnnAssign`, formatted `class Cls: field: Type`) and public `Enum`/`IntEnum`/`StrEnum`/`Flag` members (`ast.Assign`, formatted `class Cls: MEMBER`) for **both newly added classes (`cls_name not in old_top`) and modified existing classes (`cls_name in old_top`)** when referenced in `test_idents`, plus top-level public `ALL_CAPS` constants (`NAME: Type` or `NAME`, zero RHS values) and optional single-sentence docstring (`<= 140` chars).
  - Non-Python (Go, TS/JS, Rust, Java/Kotlin/C#): extracts exported `type`/`const`/`var`/`enum` declarations and exported struct/interface fields with single-sentence leading doc-comments (`<= 140` chars, skipping linter/build directives and task-tracking comment markers), always stripping RHS bodies via `_truncate_signature_header()`:
    - Go grouped `const (` / `var (` entries: `const <Name> <Type>` or `const <Name>` (using `_git_show_file()` for enclosing block context).
    - Go exported struct fields: `type <StructName> struct: <Field> <Type>` plus `` `<tag>` `` when a struct tag is present.
    - TS/JS exported `interface`/`type` properties: `interface <Name>: <prop>: <Type>` (preserving `readonly` / `?`, trailing `;` stripped).
    - Rust `pub struct` fields: `pub struct <Name>: pub <field>: <Type>`.
    - Java/Kotlin/C# constants: `public static final <Type> <NAME>`.
    - When `_git_show_file()` returns `None` (missing blob or diff-only tests), falls back gracefully to `src_diff`-only top-level declaration parsing without raising exceptions.
- `_extract_test_cli_flags(test_code_diff: str) -> list[str]`: extracts deduplicated long `--flag` / `--flag=true|false` tokens (cap 10, regex `(?<![A-Za-z0-9_-])--[a-z][a-z0-9-]*[a-z0-9](?:=(?:true|false))?(?![A-Za-z0-9_-])`) from added non-comment, non-diagnostic lines of `test_code_diff`.
- `_extract_test_contract_literals(test_code_diff: str) -> list[str]`: extracts deduplicated version literals and multi-word behavioral assertion phrases (cap 15) per Author-Decides §5.
- `_assess_prompt_readiness(prompt_text: str, warnings: list[str], test_cli_flags: list[str], test_contract_literals: list[str]) -> tuple[str, list[str]]`: returns `("ready" | "needs_review", prompt_gaps[:10])`.
- `GitTaskMiner.mine_tasks_with_summary()`: populates `prompt_quality=rec.prompt_quality` and `prompt_gaps=list(rec.prompt_gaps)` on every returned `TaskSpec` object so `run --strict-tasks` auto-mining (`cli.py:665-667`) honors readiness immediately.
- `assess_suite_readiness(tasks: list[TaskSpec]) -> list[tuple[str, list[str]]]` and `format_readiness_warning(needs_review: list[tuple[str, list[str]]], tasks_dir: Path | None = None) -> str`: shared readiness helpers imported by both `cli.py` and `runner.py`.
- `BenchmarkOrchestrator.__init__(..., strict_tasks: bool = False)` (`src/swe_ai_bench/runner.py`):
  - When `strict_tasks=True`, calls `assess_suite_readiness(tasks)` inside `__init__` and raises `ValueError(format_readiness_warning(needs_review, tasks_dir))` immediately before any worktree or adapter runs.
  - `BenchmarkOrchestrator` does NOT print non-strict `[Warning]` messages; `cli.py` is the single `[Warning]` emission point to `sys.stderr` (zero duplicate warnings), and `cli.py` catches `ValueError` from both pre-flight validation and `BenchmarkOrchestrator(...)` construction to exit `2`.

#### 2. Layer 2 Refiner Module (`src/swe_ai_bench/refiner.py`)
- `validate_refine_config(config: RefineConfig, tasks_dir: Path) -> list[Path]`:
  - Validates `tasks_dir` exists and is a directory; validates `timeout_seconds` in `1..86400`; validates `max_retries` in `0..3`; rejects mutually exclusive `command_template` and `argv`; validates non-empty `model` (`1..128` chars) when `not config.dry_run`; ALWAYS validates adapter construction via `create_adapter(MatrixEntry(tool=config.tool, model=config.model or "dry-run", command_template=config.command_template, argv=config.argv, env=dict(config.env)))` (even under `--dry-run`, so unsupported `--tool` or malformed `--command-template`/`--argv` always exits `2`); validates every requested `task_id` has no `/`, `\`, `..`, or `\x00`, resolves strictly inside `tasks_dir.resolve()`, and exists with `prompt.md`. Returns sorted target task directories.
  - Optional/legacy bundle handling inside `TaskPromptRefiner`: test diff resolves `test_patch.diff` with `eval_patch.diff` fallback (default `""` if neither exists); `ground_truth.diff` defaults to `""` when absent; missing `meta.json` loads as `{}` (skipped under `--only-needs-review`; writes minimal 4-key `meta.json` on refinement pass); corrupt/non-object `meta.json` records `TaskRefineResult(status="failed", error="Invalid meta.json: ...")` cleanly without modifying `prompt.md` or crashing the batch.
- `extract_public_contracts_from_diff(gt_diff: str, test_diff: str) -> tuple[list[str], list[str]]`:
  - Returns `(exported_sigs_with_docs, exported_symbol_names)` extracted strictly from `gt_diff` headers/declarations (zero function bodies, zero private symbols) cross-referenced with `test_diff` identifiers (filtering `test_diff` hunks to `classify_changed_path(path) == "test_code"` before extracting `required_flags` and `required_literals` so `test_support` fixtures do not pollute coverage checks).
- `extract_private_symbols_from_diff(gt_diff: str, baseline_prompt: str, test_diff: str) -> set[str]`:
  - Returns newly added private/unexported symbol names from `gt_diff` (Python leading `_` excluding dunder methods; Go lowercase declarations and TS/JS/Rust/Java non-exported/private declarations of length `>= 5` with `camelCase` or `snake_case` shape, excluding `main`/`init`) minus any identifier already present in `baseline_prompt` or `test_diff`.
- `extract_gt_body_shingles(gt_diff: str, test_diff: str, baseline_prompt: str = "", shingle_size: int = 6) -> set[tuple[str, ...]]`:
  - Extracts normalized `shingle_size`-token shingles from added function-body lines of `gt_diff` (excluding declaration headers, comments, imports, and shingles appearing in `test_diff` or `baseline_prompt`).
- `extract_synthesized_markdown(stdout: str, transcript_path: str | Path | None = None) -> str`:
  - Deterministic 4-step extraction: (1) single compact/pretty JSON object (`result`/`response`/`content`/`text`/`output`/`message`, handling nested `message.content` text blocks; if empty and `conversation_id` is present, resolve transcript via `_is_safe_conversation_id()` + `resolve_brain_dirs()` + `_resolve_transcript_file()`); (2) JSONL stream selecting the **last** non-reasoning assistant/agent message payload (`item.text`/`item.content` skipping `item.type == "reasoning"`, e.g. preferring `item.type == "agent_message"`, or non-reasoning top-level `result`/`response`/`content`/`text`); (3) fallback to the final `PLANNER_RESPONSE` `content` in the resolved `conversation_id` transcript or `transcript_path`; (4) plain-text `stdout.strip()` when stdout is not JSON/JSONL. Unwraps a single outer Markdown fence if present and normalizes trailing newline.
- `verify_synthesized_prompt(draft: str, *, test_diff: str, gt_diff: str, baseline_prompt: str, required_symbols: list[str], required_flags: list[str], required_literals: list[str]) -> GateResult`:
  - Runs Anti-Leakage, 6-Section Structure (`200..24000` chars, all 6 required headings non-empty `>= 10` chars), and Contract Coverage checks deterministically.
- `TaskPromptRefiner.refine_tasks(tasks_dir: Path, config: RefineConfig) -> RefineSummary`:
  - Orchestrates dry-run preview, `--only-needs-review` skipping, isolated `TemporaryDirectory()` execution (`stream_progress=False, concurrent_mode=False`, passing `model=config.model`, `timeout_seconds=config.timeout_seconds`, `extra_env=config.env`), fail-closed handling on `timed_out=True` or `tool_exit_code != 0` (never accepting partial stdout), bounded retry loop, atomic `prompt.raw.md` backup (never overwriting an existing `prompt.raw.md`), atomic `prompt.md` / `prompt.rejected.md` / `meta.json` writes (preserving `meta.json` unchanged if prior `prompt_quality == "ready"` and all attempts fail).

#### 3. CLI Surface Updates (`src/swe_ai_bench/cli.py`, version v1.5.0)
- `swe-ai-bench mine-tasks`: adds `--require-ready` (`action="store_true"`, default `False`).
- `swe-ai-bench run`: adds `--strict-tasks` (`action="store_true"`, default `False`).
- `swe-ai-bench refine-tasks`: new subcommand with flags:
  - `--tasks-dir PATH` (default `.evals/tasks`)
  - `--tool STR` (default `antigravity`)
  - `--model STR` (default `""`; required unless `--dry-run`)
  - `--command-template STR` (default `None`)
  - `--argv STR` (repeatable `action="append"`, default `None`)
  - `--only-needs-review` (`action="store_true"`, default `False`)
  - `--task-id STR` (repeatable `action="append"`, default `[]`)
  - `--timeout INT` (default `180`, range `1..86400`)
  - `--max-retries INT` (default `1`, range `0..3`)
  - `--dry-run` (`action="store_true"`, default `False`)
  - `--fail-on-error` (`action="store_true"`, default `False`)

---

## 4. Alternatives Considered & Trade-Offs

1. **Deterministic Extraction Only (No LLM Synthesizer)**: Rely solely on Layer 1 git/AST/regex heuristics and skip Layer 2 `refine-tasks`.
   - Rejected by author: Empirical audit of real-world Go and Python commits showed that some commits have zero commit body, zero PR description, and zero in-commit docs, with critical behavioral expectations (such as exact CLI status phrases or nil-argument pass-through rules) encoded solely in `test_patch.diff`. Deterministic regexes cannot safely synthesize natural-language behavioral prose from test assertions without leaking test code; an isolated, verified opt-in synthesizer is required to close the final 20% contract gap cleanly.
2. **Direct LLM SDK Calls Inside `mine-tasks` (Implicit Synthesis via PyPI SDKs)**: Add `anthropic` / `openai` / `google-genai` SDK dependencies and run synthesis automatically during `mine-tasks`.
   - Rejected by author: Violates the repository's pure Python 3.14+ stdlib invariant (`dependencies = []`), breaks offline determinism of `mine-tasks`, introduces hidden API costs and credential management complexity, and prevents human inspection of raw mined tasks before spending synthesis tokens. Reusing existing `adapters.py` CLI wrappers inside a standalone `refine-tasks` command adds zero dependencies and zero hidden network calls.
3. **Dump Commit-Local `docs/plans/` and Design Specs Verbatim Into `prompt.md`**: Classify `docs/plans/*.md` as prompt context and paste commit-local plan checklists into `prompt.md`.
   - Rejected by author: Commit-local plans routinely contain exact file line numbers, private helper names, step-by-step implementation recipes, and test filenames/commands, creating severe benchmark contamination and leakage. Keeping `docs/` excluded from raw mining while relying on public-only contract extraction + isolated anti-leakage-gated synthesis yields leak-free, issue-style prompts across repositories regardless of whether they maintain in-repo plans.

---

## 5. Risks, Failure Modes & Mitigations

| Risk / Failure Mode | Impact | Mitigation |
| :--- | :--- | :--- |
| **Synthesizer leaks test filenames, test functions, private helpers, or ground-truth snippets into `prompt.md`** | Invalidates benchmark fairness via solution/test leakage | Pass zero `ground_truth.diff` function bodies into the prompt, run the adapter in an empty `TemporaryDirectory`, and enforce automated `verify_synthesized_prompt()` blocking test names, private symbols, and `>= 6`-token body shingles before overwriting `prompt.md`. |
| **False-positive leakage rejection on legitimate domain words** | Valid synthesized prompts rejected unnecessarily | Scope private-symbol deny-list to newly added identifiers (length `>= 5`, `camelCase`/`snake_case` or leading `_`) excluding any identifier already present in `prompt.raw.md` or `test_patch.diff`; exclude `test_patch.diff` and `baseline_prompt` tokens from ground-truth shingle overlap. |
| **False-positive `needs_review` flags from test fixture strings** | Noisy warnings in `run` or over-rejection in `--require-ready` | Restrict `_extract_test_contract_literals()` to assertion/comparison lines only, explicitly exclude `t.Fatal*`/`t.Error*`/test-name lines, format strings, paths, URLs, and single-token fixture IDs. |
| **Re-refining a task overwrites original deterministically mined `prompt.raw.md`** | Loss of human audit baseline and drift across repeated refinements | Always read `prompt.raw.md` (when present) as synthesis baseline input and create `prompt.raw.md` ONLY when absent; never overwrite an existing `prompt.raw.md`. |
| **Adapter CLI missing (`exit 127`), hung subprocess, or malformed stdout** | Crashed refinement batch or corrupted `prompt.md` | Enforce `--timeout` with process-group termination (`_terminate_process_group`), catch malformed/empty extraction cleanly, write diagnostics to `prompt.rejected.md`, leave `prompt.md` untouched, and continue remaining tasks per exit-code contract. |
| **Legacy task suites break under `--strict-tasks` or new `meta.json` fields** | Regression for existing users and manual task folders | `TaskLoader` defaults missing `prompt_quality` to `"unknown"` (never treated as `needs_review`); `meta.json` additions are strictly additive and ignored by legacy readers like `load_task_catalog()`. |
| **Path traversal via untrusted `--task-id` or symlinked task path** | Unintended read/write outside `--tasks-dir` | Reject `/`, `\`, `..`, and `\x00` in `--task-id` and verify `resolved_task_dir.relative_to(tasks_dir.resolve())` in `validate_refine_config()`. |

---

## 6. Policy, Security & Quality Constraints

Security checklist audit (per `secure-api-design` `checklist.md`):

- [x] **SEC-01**: N/A (local CLI harness; no HTTP/gRPC server endpoints).
- [x] **SEC-02**: N/A (local CLI harness; no multi-user object authorization boundary).
- [x] **SEC-03**: pass (`meta.json` writes only documented additive keys; synthesized prompts are filtered through `verify_synthesized_prompt()` before writing `prompt.md`).
- [x] **SEC-04**: N/A (single-user local CLI; no server-side RBAC roles).
- [x] **SEC-05**: N/A (no multi-tenant database queries).
- [x] **SEC-06**: N/A (no JWT/session token handling; delegates model auth to local CLI environment).
- [x] **SEC-07**: pass (`validate_refine_config()`, `validate_mine_config()`, and `cli.py` validate all flags, integer bounds, mutually exclusive options, and task IDs, returning exit code `2` on invalid input).
- [x] **SEC-08**: pass (hard maximums enforced: `<= 25` signatures, `<= 10` CLI flags, `<= 15` literals, `<= 140`-char doc-comments, `<= 10` `prompt_gaps`, `200..24000`-char synthesized prompts, `0..3` retries, `1..86400s` timeout).
- [x] **SEC-09**: pass (zero `shell=True`, zero `eval`; all `git` and adapter invocations use parameterized argv lists).
- [x] **SEC-10**: pass (`--task-id` rejects traversal tokens and resolves strictly within `tasks_dir.resolve()`; `refine-tasks` executes inside a fresh empty `tempfile.TemporaryDirectory()`).
- [x] **SEC-11**: N/A (`swe-ai-bench` does not fetch user-supplied URLs directly; optional synthesis uses locally installed CLI binaries).
- [x] **SEC-12**: pass (JSON parsed exclusively via stdlib `json.loads`; zero `pickle`/`yaml.load`/`eval`).
- [x] **SEC-13**: N/A (single-user local CLI; no HTTP rate-limiting surface).
- [x] **SEC-14**: pass (every adapter subprocess enforces explicit `--timeout`, process-group termination, and bounded `--max-retries` `0..3`).
- [x] **SEC-15**: N/A (no web signup, checkout, or password reset flows).
- [x] **SEC-16**: pass (zero hardcoded secrets or API keys; Layer 1 strips constant RHS values via `_truncate_signature_header()`).
- [x] **SEC-17**: pass (anti-leakage gate blocks workstation home-directory paths, `.git/` paths, test names, and private helpers; CLI errors emit concise diagnostics without raw stack traces or environment dumps).
- [x] **SEC-18**: N/A (no PII stored; task bundles store repository commit metadata and benchmark prompts only).
- [x] **SEC-19**: N/A (local files and local CLI binaries; no custom network transport layer).
- [x] **SEC-20**: N/A (no browser HTTP server, CORS, or cookies).
- [x] **SEC-21**: pass (consistent `Error:` / `[Warning]` envelopes, `prompt.rejected.md` diagnostics, and deterministic exit codes `0` / `1` / `2`).
- [x] **SEC-22**: pass (`meta.json` stamps `prompt_source`, `prompt_synthesizer`, `prompt_quality`, and `prompt_gaps`, retaining `prompt.raw.md` and `prompt.rejected.md` for auditability).
- [x] **SEC-23**: pass (all new and updated CLI subcommands, flags, and `meta.json` v1.5.0 fields documented in §3.3 and §3.4).
- [x] **SEC-24**: pass (zero new PyPI dependencies; pure Python 3.14+ stdlib; all adapter stdout/JSON outputs validated by `verify_synthesized_prompt()` prior to disk writes).

---

## 7. Adversarial Review & Sign-Off

- **Spec Gate Verdict**: [x] PASSED by `adversarial-review` (stateless Goldfish review; Pass 1 -> Pass 2, 0 findings)
- **Sign-off**: [x] Approved by @cc4i on 2026-12-11 (mirrors front matter)
- **Ready for Stage 2b (Plan)**: `docs/plans/2026-12-11-prompt-quality-synthesis-and-readiness-plan.md`

---

## 8. Amendment A1 (Live Calibration & Default Synthesizer Model)

Derived from live multi-commit Go calibration runs against real git history, this amendment tightens two Layer 1 / Layer 2 calibration heuristics and sets ergonomics-first defaults for `swe-ai-bench refine-tasks`.

### A1-1 Ground-Truth-Backed Test Contract Literals
- Update `_extract_test_contract_literals(test_code_diff: str, src_diff: str | None = None) -> list[str]` in `src/swe_ai_bench/miner.py`.
- When `src_diff` is a non-empty string: construct `src_body` from all non-header added and context lines of `src_diff` (lines starting with `+` excluding `+++`, or starting with ` `, stripping the 1-character unified diff prefix). Retain a candidate literal from `test_code_diff` ONLY if it appears in `src_body` (exact match when `_VERSION_LITERAL_RE.fullmatch(lit)` is true; case-insensitive substring match for multi-word behavioral phrases). This eliminates test-only fixtures (arbitrary sample version strings, dummy entity paths, sample query inputs) while preserving true production contracts present in the implementation diff.
- When `src_diff` is `None` or empty `""` (direct unit calls or legacy task bundles lacking `ground_truth.diff`), preserve the existing fallback behavior returning all extracted assertion literals.
- Callers: `GitTaskMiner._evaluate_commit_static()` passes `src_diff`; `TaskPromptRefiner.refine_tasks()` passes `gt_diff or None`.

### A1-2 Duplicate Enclosing Merge Body Suppression
- Update `_harvest_enclosing_merge_body(repo_path: Path, commit_sha: str, git_env: dict[str, str], tip_ref: str = "HEAD", commit_subject: str = "") -> str` in `src/swe_ai_bench/miner.py`.
- Normalize both the cleaned merge body and `commit_subject` via `_normalize_commit_headline(text: str) -> str` (collapse whitespace runs to a single space, strip, lowercase, remove trailing PR number suffix `(#123)`, and strip trailing punctuation `.,:;!?`).
- If `commit_subject` is non-empty and the normalized merge body equals the normalized `commit_subject` (or is empty), return `""`. This prevents 1-line PR merges that repeat the commit title from duplicating `# Task:` under `## Problem Context` or falsely clearing `sparse_commit_message` (`prompt_source` remains `"mined"`).
- Caller: `GitTaskMiner._evaluate_commit_static()` passes `commit_subject=subject`.

### A1-3 Default `refine-tasks` Synthesizer Tool & Model
- Define `DEFAULT_REFINE_TOOL: str = "antigravity"` and `DEFAULT_REFINE_MODEL: str = "gemini-4-neon-high"` in `src/swe_ai_bench/refiner.py`.
- Set `RefineConfig.tool = DEFAULT_REFINE_TOOL` and `RefineConfig.model = DEFAULT_REFINE_MODEL`.
- In `src/swe_ai_bench/cli.py`, set `refine-tasks` defaults `--tool` = `DEFAULT_REFINE_TOOL` (`"antigravity"`) and `--model` = `DEFAULT_REFINE_MODEL` (`"gemini-4-neon-high"`), making both flags optional on the command line. Explicit empty/whitespace `--model ""` (when not `--dry-run`) or unsupported `--tool` (even under `--dry-run`) continues to fail fast with exit code `2`.

### Amendment A1 Acceptance Criteria (Gherkin Scenarios)

#### Scenario A1.1: Ground-truth-backed literal filtering drops test-only fixtures and preserves real contracts
```gherkin
Given a commit whose test_code_diff asserts production string "configured (not probed)", production version "v0.2.0-dev", and test-only fixtures "v0.3.0" and "Explain issues for pods/sample/app-1", while src_diff contains only "configured (not probed)" and "v0.2.0-dev"
When _extract_test_contract_literals(test_code_diff, src_diff) runs during mine-tasks and refine-tasks
Then it returns ["configured (not probed)", "v0.2.0-dev"] and excludes "v0.3.0" and "Explain issues for pods/sample/app-1"
And when _extract_test_contract_literals(test_code_diff, None) runs with src_diff=None
Then it preserves fallback behavior and returns all four extracted assertion literals
```

#### Scenario A1.2: Enclosing merge body duplicating commit subject is suppressed
```gherkin
Given a branch commit with an empty body and subject "feat(cli): add batch export", merged by a merge commit whose body is "feat(cli): add batch export (#42)."
When _harvest_enclosing_merge_body(..., commit_subject="feat(cli): add batch export") runs
Then it returns ""
And GitTaskMiner keeps "sparse_commit_message" in warnings, omits "## Problem Context", and stamps prompt_source = "mined"
```

#### Scenario A1.3: refine-tasks defaults to antigravity / gemini-4-neon-high while rejecting explicit blank model
```gherkin
Given a valid tasks directory
When "swe-ai-bench refine-tasks --tasks-dir <dir> --dry-run" runs without --tool or --model
Then argparse resolves tool="antigravity" and model="gemini-4-neon-high", RefineConfig defaults match, and the command exits 0
When "swe-ai-bench refine-tasks --tasks-dir <dir> --model ''" runs without --dry-run
Then validation fails with "Error:" on stderr and exit code 2
```
